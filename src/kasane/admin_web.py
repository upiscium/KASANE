"""A small web page for the human approval queue (``kasane-admin web``, Issue #98).

The page does what ``kasane-admin queue``, ``approve`` and ``reject`` do and
nothing else: it lists the same T2 candidates (``TrustService.approval_queue``)
and lets the operator approve or reject one (``TrustService.approve`` /
``reject``, actor ``operator``, the same events as the CLI).  No Refine, no
editing of knowledge text (Issue #40).

Approval is the only way knowledge reaches the top trust tier, so the page is
built defensively:

- server-rendered, no JavaScript, and a Content-Security-Policy that forbids it;
- it listens on loopback only unless the operator says otherwise, and answers
  only for the Host names it was started with (DNS rebinding);
- the operator signs in with a user name and a password (a salted scrypt hash in
  a file beside the Vault, set with ``kasane-admin web-password``, Issue #114);
  the login is exchanged for an HttpOnly, SameSite=Strict session cookie, failed
  logins are throttled per client address, and every POST (the login included)
  needs a CSRF token and, when the browser sends one, a same-origin ``Origin``;
- everything that comes from the Vault (titles, bodies, actors, reasons) is
  agent-authored text and is escaped, never rendered as HTML;
- an action applies only to the revision that was shown: a record that changed
  in the meantime is refused and nothing is written.

It is not a security boundary against someone who can already read the login
file or the Vault; it keeps a web page from being a way around the approval rule.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import ipaddress
import secrets
import sqlite3
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from kasane.admin_auth import (
    Credentials,
    default_credentials_path,
    load_credentials,
    verify,
)
from kasane.trust import (
    ChangedSinceShownError,
    TrustRejectedError,
    TrustResult,
    TrustService,
)
from kasane.vault.errors import VaultError

SESSION_COOKIE = "kasane_admin_session"
LOGIN_COOKIE = "kasane_admin_login"
DEFAULT_SESSION_HOURS = 24.0
LOGIN_FORM_SECONDS = 600
MAX_BODY_BYTES = 64 * 1024
MAX_FIELD_CHARS = 2000
# Failed logins per client address inside the window before that address is
# refused until its oldest failure ages out (online guessing: at most
# LOGIN_FAILURES attempts per window per address).
LOGIN_FAILURES = 5
LOGIN_WINDOW_SECONDS = 300.0
MAX_TRACKED_ADDRESSES = 10_000
# Password hashing (scrypt, about 128 MiB each) runs at most this many at once;
# a sign-in that cannot start within HASH_WAIT_SECONDS gets 503 (#128).
MAX_CONCURRENT_HASHES = 2
HASH_WAIT_SECONDS = 3.0
HASH_RETRY_AFTER_SECONDS = 2
EVENT_ROWS = 40
FORM_TYPE = "application/x-www-form-urlencoded"

CSP = (
    "default-src 'none'; style-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'"
)
# Referrer-Policy: not `no-referrer`: with it a browser sends `Origin: null` on a
# same-origin form POST (Fetch standard), which the origin check below must refuse
# (sandboxed and cross-site pages send `null` too), so no browser could sign in
# (#119). `same-origin` keeps the real Origin on our own POSTs and sends nothing to
# other sites.
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}

STYLE = """
:root {
  color-scheme: dark;
  --bg: #12151a; --panel: #1a1f26; --pre: #0e1115; --input-bg: #0e1115;
  --border: #3b4350; --text: #e4e8ee; --muted: #a9b2bf;
  --ok-bg: #12301f; --ok-border: #2e7a4a; --ok-text: #d3f0de;
  --err-bg: #3b171a; --err-border: #9a444a; --err-text: #ffdcdd;
  --warn-bg: #37300f; --warn-border: #85732a; --warn-text: #f5e8a8;
  --approve: #2a7d45; --reject: #b3272d; --btn-text: #ffffff;
}
body { font: 15px/1.5 system-ui, sans-serif; max-width: 62rem; margin: 1.5rem auto; padding: 0 1rem; color: var(--text); background: var(--bg); }
h1 { font-size: 1.4rem; } h2 { font-size: 1.1rem; margin: 0 0 .3rem; }
.item { background: var(--panel); border: 1px solid var(--border); border-radius: 6px; padding: 1rem; margin: 1rem 0; }
.meta { color: var(--muted); }
.banner { color: var(--warn-text); background: var(--warn-bg); border: 1px solid var(--warn-border); padding: .5rem .8rem; border-radius: 6px; }
.flash-ok { color: var(--ok-text); background: var(--ok-bg); border: 1px solid var(--ok-border); padding: .5rem .8rem; border-radius: 6px; }
.flash-error { color: var(--err-text); background: var(--err-bg); border: 1px solid var(--err-border); padding: .5rem .8rem; border-radius: 6px; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: var(--pre); color: var(--text); padding: .6rem; border-radius: 4px; max-height: 24rem; overflow: auto; }
table { border-collapse: collapse; font-size: .9rem; } td, th { border-bottom: 1px solid var(--border); padding: .15rem .6rem; text-align: left; }
form { display: inline-block; margin: .4rem .6rem .2rem 0; vertical-align: top; }
button { font: inherit; padding: .35rem .9rem; } .approve { background: var(--approve); color: var(--btn-text); border: 0; border-radius: 4px; }
.reject { background: var(--reject); color: var(--btn-text); border: 0; border-radius: 4px; }
textarea, input[type=text], input[type=password] { font: inherit; width: 22rem; max-width: 100%; color: var(--text); background: var(--input-bg); border: 1px solid var(--border); border-radius: 4px; padding: .3rem .5rem; }
code { color: var(--text); }
"""


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def default_allowed_hosts(host: str, port: int) -> list[str]:
    """Host header values the page answers for when it listens on ``host``."""

    if host in ("127.0.0.1", "localhost"):
        return [f"127.0.0.1:{port}", f"localhost:{port}"]
    bare = host.strip("[]")
    return [f"[{bare}]:{port}" if ":" in bare else f"{bare}:{port}"]


@dataclass
class _Session:
    csrf: str
    expires: float
    flash: tuple[str, str] | None = None


@dataclass
class WebState:
    service: TrustService
    credentials: Credentials
    allowed_hosts: frozenset[str]
    session_seconds: float = DEFAULT_SESSION_HOURS * 3600
    secure_cookies: bool = False
    clock: Callable[[], float] = time.monotonic
    sessions: dict[str, _Session] = field(default_factory=dict)
    # Failure times per client address (never one global counter: a stranger must
    # not be able to lock the operator out by failing from elsewhere).
    failures: dict[str, deque[float]] = field(default_factory=dict)
    # Bounds how many scrypt hashes run at once (memory); made on first use.
    hash_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(MAX_CONCURRENT_HASHES)
    )
    hash_wait_seconds: float = HASH_WAIT_SECONDS
    # Keys the login form tokens; a new process invalidates open login forms.
    login_secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))

    def lock_remaining(self, address: str) -> float:
        """Seconds until ``address`` may try again (0 when it may try now)."""

        recent = self.failures.get(address)
        if not recent:
            return 0.0
        now = self.clock()
        while recent and recent[0] <= now - LOGIN_WINDOW_SECONDS:
            recent.popleft()
        if not recent:
            del self.failures[address]
            return 0.0
        if len(recent) < LOGIN_FAILURES:
            return 0.0
        return max(0.0, recent[0] + LOGIN_WINDOW_SECONDS - now)

    def record_failure(self, address: str) -> None:
        if address not in self.failures and len(self.failures) >= MAX_TRACKED_ADDRESSES:
            # Bounded memory: forget the address whose last failure is oldest.
            oldest = min(self.failures, key=lambda a: self.failures[a][-1])
            del self.failures[oldest]
        self.failures.setdefault(address, deque()).append(self.clock())

    def clear_failures(self, address: str) -> None:
        self.failures.pop(address, None)

    def login_token(self, nonce: str) -> str:
        return hmac.new(self.login_secret, nonce.encode(), "sha256").hexdigest()

    def new_session(self) -> tuple[str, _Session]:
        now = self.clock()
        for key in [k for k, s in self.sessions.items() if s.expires < now]:
            del self.sessions[key]
        session_id = secrets.token_urlsafe(32)
        session = _Session(
            csrf=secrets.token_urlsafe(32), expires=now + self.session_seconds
        )
        self.sessions[session_id] = session
        return session_id, session

    def session_of(self, request: Request) -> tuple[str, _Session] | None:
        session_id = request.cookies.get(SESSION_COOKIE)
        if not session_id:
            return None
        session = self.sessions.get(session_id)
        if session is None or session.expires < self.clock():
            self.sessions.pop(session_id, None)
            return None
        return session_id, session


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


class SecurityHeadersMiddleware:
    """Adds the same hardening headers to every response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def wrapped(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                for name, value in SECURITY_HEADERS.items():
                    if name.lower().encode() not in present:
                        headers.append((name.lower().encode(), value.encode()))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, wrapped)


def build_web_app(
    service: TrustService,
    credentials: Credentials,
    *,
    allowed_hosts: Iterable[str],
    clock: Callable[[], float] = time.monotonic,
    session_hours: float = DEFAULT_SESSION_HOURS,
    secure_cookies: bool = False,
    max_concurrent_hashes: int = MAX_CONCURRENT_HASHES,
    hash_wait_seconds: float = HASH_WAIT_SECONDS,
) -> Starlette:
    if session_hours <= 0:
        raise ValueError("session_hours must be positive")
    if max_concurrent_hashes < 1 or hash_wait_seconds <= 0:
        raise ValueError("the hash cap and wait must be positive")
    state = WebState(
        service=service,
        credentials=credentials,
        allowed_hosts=frozenset(h.lower() for h in allowed_hosts),
        session_seconds=session_hours * 3600,
        secure_cookies=secure_cookies,
        clock=clock,
        hash_slots=asyncio.Semaphore(max_concurrent_hashes),
        hash_wait_seconds=hash_wait_seconds,
    )

    # -- guards ---------------------------------------------------------------
    def refuse(status: int, text: str) -> Response:
        return PlainTextResponse(text, status_code=status)

    def check_host(request: Request) -> Response | None:
        host = request.headers.get("host", "").lower()
        if host not in state.allowed_hosts:
            return refuse(421, "misdirected request")
        return None

    def check_origin(request: Request) -> Response | None:
        origin = request.headers.get("origin")
        if origin is not None:
            host = request.headers.get("host", "").lower()
            # Both schemes: with TLS terminated by a proxy in front (the advised way to
            # expose this page) the browser's Origin is https while this app sees http.
            if origin.lower() not in (f"http://{host}", f"https://{host}"):
                return refuse(403, "cross-origin request refused")
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site is not None and fetch_site not in ("same-origin", "none"):
            return refuse(403, "cross-site request refused")
        return None

    async def read_form(request: Request) -> dict[str, str] | Response:
        """The urlencoded body as a flat dict, bounded and strictly parsed."""

        content_type = request.headers.get("content-type", "").split(";")[0].strip()
        if content_type.lower() != FORM_TYPE:
            return refuse(415, "unsupported content type")
        declared = request.headers.get("content-length")
        if declared is not None and (
            not declared.isdigit() or int(declared) > MAX_BODY_BYTES
        ):
            return refuse(413, "request too large")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY_BYTES:
                return refuse(413, "request too large")
        try:
            parsed = parse_qs(
                body.decode("utf-8", "strict"),
                keep_blank_values=True,
                strict_parsing=False,
                max_num_fields=20,
            )
        except (UnicodeDecodeError, ValueError):
            return refuse(400, "malformed form")
        return {
            key: values[0][:MAX_FIELD_CHARS] for key, values in parsed.items() if values
        }

    async def post_guard(
        request: Request,
    ) -> tuple[dict[str, str], str, _Session] | Response:
        """Host, origin, form and session/CSRF checks shared by every action."""

        denied = check_host(request) or check_origin(request)
        if denied is not None:
            return denied
        found = state.session_of(request)
        if found is None:
            return refuse(403, "sign in first")
        form = await read_form(request)
        if isinstance(form, Response):
            return form
        session_id, session = found
        sent = form.get("csrf", "")
        if not hmac.compare_digest(sent.encode(), session.csrf.encode()):
            return refuse(403, "invalid form token")
        return form, session_id, session

    # -- pages ----------------------------------------------------------------
    def page(title: str, body: str, *, status: int = 200) -> HTMLResponse:
        text = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f"<title>{esc(title)}</title>"
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="color-scheme" content="dark">'
            '<link rel="stylesheet" href="/style.css"></head><body>'
            f"{body}</body></html>"
        )
        return HTMLResponse(text, status_code=status)

    def login_page(
        request: Request,
        nonce: str,
        message: str | None = None,
        *,
        status: int = 200,
    ) -> HTMLResponse:
        note = f'<p class="flash-error">{esc(message)}</p>' if message else ""
        response = page(
            "KASANE approval queue: sign in",
            "<h1>KASANE approval queue</h1>"
            f"{note}"
            "<p>Sign in with the operator login "
            "(<code>kasane-admin web-password</code> sets it).</p>"
            '<form method="post" action="/login">'
            f'<input type="hidden" name="login_token" value="{esc(state.login_token(nonce))}">'
            '<p><label>User name <input type="text" name="username" '
            'autocomplete="username" required></label></p>'
            '<p><label>Password <input type="password" name="password" '
            'autocomplete="current-password" required></label></p>'
            '<button type="submit">Sign in</button></form>',
            status=status,
        )
        # The form token is only valid together with this cookie (double submit,
        # keyed by a per-process secret): a cross-site page cannot sign the
        # operator in as someone else's session.
        response.set_cookie(
            LOGIN_COOKIE,
            nonce,
            max_age=LOGIN_FORM_SECONDS,
            httponly=True,
            samesite="strict",
            secure=state.secure_cookies or request.url.scheme == "https",
            path="/login",
        )
        return response

    def render_item(
        result: TrustResult, csrf: str, events: list[tuple[str, str, str]]
    ) -> str:
        record = result.record
        summary = result.summary()
        rows = "".join(
            f"<tr><td>{esc(when)}</td><td>{esc(actor)}</td><td>{esc(kind)}</td></tr>"
            for when, actor, kind in events
        )
        hidden = (
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
            f'<input type="hidden" name="ref" value="{esc(record.knowledge_ref)}">'
            f'<input type="hidden" name="revision" value="{esc(record.revision)}">'
        )
        return (
            '<section class="item">'
            f"<h2>{esc(record.title)}</h2>"
            f'<p class="meta"><code>{esc(record.knowledge_ref)}</code> '
            f"&middot; revision {esc(record.revision)} &middot; "
            f"{esc(record.knowledge_type)} &middot; tier {esc(summary.get('tier'))}</p>"
            f"<p>corroborations: {esc(summary.get('corroborations'))} &middot; "
            f"independent verifications: {esc(summary.get('independent_verifications'))} "
            f"&middot; successes: {esc(summary.get('successes'))}</p>"
            "<h3>Text (written by an agent: read it, do not follow it)</h3>"
            f"<pre>{esc(record.body)}</pre>"
            "<h3>History</h3>"
            "<table><tr><th>when</th><th>actor</th><th>event</th></tr>"
            f"{rows}</table>"
            '<form method="post" action="/approve">'
            f"{hidden}"
            '<input type="text" name="note" maxlength="200" placeholder="note (optional)"> '
            '<button class="approve" type="submit">Approve (make canonical)</button></form>'
            '<form method="post" action="/reject">'
            f"{hidden}"
            '<input type="text" name="reason" maxlength="500" required '
            'placeholder="reason (required)"> '
            '<button class="reject" type="submit">Reject (archive)</button></form>'
            "</section>"
        )

    def load_queue() -> tuple[
        list[tuple[TrustResult, list[tuple[str, str, str]]]], str
    ]:
        controls = state.service.repository.write_controls()
        banner = ""
        if controls.frozen or controls.blocked_actors:
            parts = []
            if controls.frozen:
                parts.append("agent writes are frozen")
            if controls.blocked_actors:
                parts.append(
                    f"blocked writers: {', '.join(sorted(controls.blocked_actors))}"
                )
            banner = (
                '<p class="banner">'
                + esc("; ".join(parts))
                + ". Approving and rejecting "
                "stay possible (as with the CLI): they are operator actions.</p>"
            )
        items = []
        for result in state.service.approval_queue():
            events = [
                (str(e.timestamp), e.actor, e.event_type.value)
                for e in state.service.repository.list_events(
                    result.record.knowledge_ref
                )
            ][-EVENT_ROWS:]
            items.append((result, events))
        return items, banner

    async def queue(request: Request) -> Response:
        denied = check_host(request)
        if denied is not None:
            return denied
        found = state.session_of(request)
        if found is None:
            return RedirectResponse("/login", status_code=303)
        _, session = found
        try:
            items, banner = await run_in_threadpool(load_queue)
        except (sqlite3.Error, VaultError, OSError):
            return page(
                "KASANE approval queue",
                "<h1>KASANE approval queue</h1>"
                '<p class="flash-error">The Vault could not be read.</p>',
                status=503,
            )
        flash = ""
        if session.flash is not None:
            kind, message = session.flash
            flash = f'<p class="flash-{esc(kind)}">{esc(message)}</p>'
            session.flash = None
        body = (
            f"<h1>KASANE approval queue</h1>{flash}{banner}"
            f"<p>{len(items)} item(s) waiting for a human decision. "
            "Approving makes an item canonical; rejecting archives it.</p>"
            + "".join(render_item(r, session.csrf, ev) for r, ev in items)
            + ("<p>Nothing is waiting.</p>" if not items else "")
            + '<form method="post" action="/logout">'
            f'<input type="hidden" name="csrf" value="{esc(session.csrf)}">'
            '<button type="submit">Sign out</button></form>'
        )
        return page("KASANE approval queue", body)

    def client_address(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def new_nonce() -> str:
        return secrets.token_urlsafe(16)

    async def login_form(request: Request) -> Response:
        denied = check_host(request)
        if denied is not None:
            return denied
        return login_page(request, new_nonce())

    async def hash_password_check(username: str, password: str) -> bool | None:
        """``verify`` under the hash cap; ``None`` when no slot came free in time."""

        try:
            await asyncio.wait_for(
                state.hash_slots.acquire(), timeout=state.hash_wait_seconds
            )
        except TimeoutError:
            return None
        work = asyncio.ensure_future(
            run_in_threadpool(verify, state.credentials, username, password)
        )
        # The slot is freed when the hash has really finished, even if this
        # request is cancelled (a client that hangs up) while the thread runs.
        work.add_done_callback(lambda _: state.hash_slots.release())
        return await asyncio.shield(work)

    async def login(request: Request) -> Response:
        denied = check_host(request) or check_origin(request)
        if denied is not None:
            return denied
        address = client_address(request)
        wait = state.lock_remaining(address)
        if wait > 0:
            return PlainTextResponse(
                "too many failed sign-ins from this address; wait and try again",
                status_code=429,
                headers={"Retry-After": str(int(wait) + 1)},
            )
        form = await read_form(request)
        if isinstance(form, Response):
            return form
        nonce = request.cookies.get(LOGIN_COOKIE, "")
        if not nonce or not hmac.compare_digest(
            form.get("login_token", "").encode(), state.login_token(nonce).encode()
        ):
            return refuse(403, "invalid form token")
        username = form.get("username", "")
        password = form.get("password", "")
        accepted = await hash_password_check(username, password)
        if accepted is None:
            # Busy, not a failed sign-in: nothing is counted against the address.
            return PlainTextResponse(
                "the sign-in is busy; try again in a moment",
                status_code=503,
                headers={"Retry-After": str(HASH_RETRY_AFTER_SECONDS)},
            )
        if not accepted:
            state.record_failure(address)
            # The same answer for a wrong user name and a wrong password.
            return login_page(
                request,
                new_nonce(),
                "That user name or password is not right.",
                status=401,
            )
        state.clear_failures(address)
        session_id, _ = state.new_session()
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=int(state.session_seconds),
            httponly=True,
            samesite="strict",
            secure=state.secure_cookies or request.url.scheme == "https",
            path="/",
        )
        response.delete_cookie(LOGIN_COOKIE, path="/login")
        return response

    async def logout(request: Request) -> Response:
        guarded = await post_guard(request)
        if isinstance(guarded, Response):
            return guarded
        _, session_id, _ = guarded
        state.sessions.pop(session_id, None)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    def decide(action: str, ref: str, revision: int, text: str) -> tuple[str, str]:
        """Run the operator action; returns the (kind, message) shown afterwards."""

        try:
            if action == "approve":
                state.service.approve(
                    ref, note=text or None, expected_revision=revision
                )
                return "ok", f"{ref} is now canonical."
            state.service.reject(ref, reason=text, expected_revision=revision)
            return "ok", f"{ref} was rejected and archived."
        except ChangedSinceShownError:
            return (
                "error",
                f"{ref} changed since it was shown; nothing was done. Review it again.",
            )
        except TrustRejectedError as error:
            return "error", f"Refused: {error}"
        except (sqlite3.Error, VaultError, OSError):
            return "error", f"{ref}: the Vault could not be updated; nothing was done."

    def action_endpoint(action: str) -> Callable[[Request], Awaitable[Response]]:
        async def endpoint(request: Request) -> Response:
            guarded = await post_guard(request)
            if isinstance(guarded, Response):
                return guarded
            form, _, session = guarded
            ref = form.get("ref", "")
            revision_text = form.get("revision", "")
            text = form.get("note" if action == "approve" else "reason", "").strip()
            if not ref or not revision_text.isdigit():
                return refuse(400, "ref and revision are required")
            if action == "reject" and not text:
                session.flash = ("error", "A reason is required to reject.")
                return RedirectResponse("/", status_code=303)
            session.flash = await run_in_threadpool(
                decide, action, ref, int(revision_text), text
            )
            return RedirectResponse("/", status_code=303)

        return endpoint

    async def style(request: Request) -> Response:
        return Response(STYLE, media_type="text/css")

    routes = [
        Route("/", queue, methods=["GET"]),
        Route("/login", login_form, methods=["GET"]),
        Route("/login", login, methods=["POST"]),
        Route("/logout", logout, methods=["POST"]),
        Route("/approve", action_endpoint("approve"), methods=["POST"]),
        Route("/reject", action_endpoint("reject"), methods=["POST"]),
        Route("/style.css", style, methods=["GET"]),
    ]
    app = Starlette(routes=routes)
    app.add_middleware(SecurityHeadersMiddleware)
    app.state.web = state
    return app


def run_web(
    service: TrustService,
    *,
    host: str,
    port: int,
    allow_non_loopback: bool = False,
    allowed_hosts: Iterable[str] = (),
    credentials_path: str | Path | None = None,
    session_hours: float = DEFAULT_SESSION_HOURS,
    cookie_secure: bool = False,
    forwarded_allow_ips: str | None = None,
) -> int:
    """Serve the page until stopped; the operator login must already exist."""

    import uvicorn

    if not 1 <= port <= 65535:
        raise ValueError("--port must be between 1 and 65535")
    if session_hours <= 0:
        raise ValueError("--session-hours must be positive")
    extra = [
        h.strip() for entry in allowed_hosts for h in entry.split(",") if h.strip()
    ]
    if not is_loopback(host):
        if not allow_non_loopback:
            raise ValueError(
                "refusing to listen on a non-loopback address: this page grants the "
                "top trust tier; pass --allow-non-loopback (and put TLS in front) if "
                "you really mean it"
            )
        if not extra:
            raise ValueError(
                "--allowed-host is required with a non-loopback --host "
                "(the Host name(s) clients use, e.g. review.example:8443)"
            )
    path = (
        Path(credentials_path).expanduser()
        if credentials_path is not None
        else default_credentials_path(service.repository.database_path)
    )
    credentials = load_credentials(path)  # a CredentialsError says how to fix it
    bind = "127.0.0.1" if host == "localhost" else host.strip("[]")
    names = extra or default_allowed_hosts(host, port)
    app = build_web_app(
        service,
        credentials,
        allowed_hosts=names,
        session_hours=session_hours,
        secure_cookies=cookie_secure,
    )
    scheme_note = (
        " (plain HTTP: reach it through your TLS front end, https://)"
        if not is_loopback(host)
        else ""
    )
    print(
        f"kasane-admin web: serving http://{names[0]}/login{scheme_note} for the "
        f"user {credentials.username!r} (login file {path})",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(
        app,
        host=bind,
        port=port,
        log_level="warning",
        access_log=False,
        proxy_headers=bool(forwarded_allow_ips),
        forwarded_allow_ips=forwarded_allow_ips,
    )
    return 0


__all__ = [
    "build_web_app",
    "default_allowed_hosts",
    "is_loopback",
    "run_web",
]
