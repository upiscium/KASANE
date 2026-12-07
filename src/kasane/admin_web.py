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
- a random token, printed once at start, is exchanged for an HttpOnly,
  SameSite=Strict session cookie; every POST needs the session's CSRF token and,
  when the browser sends one, a same-origin ``Origin``;
- everything that comes from the Vault (titles, bodies, actors, reasons) is
  agent-authored text and is escaped, never rendered as HTML;
- an action applies only to the revision that was shown: a record that changed
  in the meantime is refused and nothing is written.

It is not a security boundary against someone who can already read the token or
the Vault file; it keeps a web page from being a way around the approval rule.
"""

from __future__ import annotations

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

from kasane.trust import (
    ChangedSinceShownError,
    TrustRejectedError,
    TrustResult,
    TrustService,
)
from kasane.vault.errors import VaultError

SESSION_COOKIE = "kasane_admin_session"
SESSION_SECONDS = 8 * 3600
MAX_BODY_BYTES = 64 * 1024
MAX_FIELD_CHARS = 2000
LOGIN_FAILURES = 5
LOGIN_WINDOW_SECONDS = 60.0
EVENT_ROWS = 40
FORM_TYPE = "application/x-www-form-urlencoded"

CSP = (
    "default-src 'none'; style-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

STYLE = """
body { font: 15px/1.5 system-ui, sans-serif; max-width: 62rem; margin: 1.5rem auto; padding: 0 1rem; color: #1b1b1b; background: #fafafa; }
h1 { font-size: 1.4rem; } h2 { font-size: 1.1rem; margin: 0 0 .3rem; }
.item { background: #fff; border: 1px solid #c9c9c9; border-radius: 6px; padding: 1rem; margin: 1rem 0; }
.meta, .banner { color: #444; } .banner { background: #fff4d6; border: 1px solid #e0c36b; padding: .5rem .8rem; border-radius: 6px; }
.flash-ok { background: #e3f5e1; border: 1px solid #8fc28a; padding: .5rem .8rem; border-radius: 6px; }
.flash-error { background: #fde4e4; border: 1px solid #d99; padding: .5rem .8rem; border-radius: 6px; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #f3f3f3; padding: .6rem; border-radius: 4px; max-height: 24rem; overflow: auto; }
table { border-collapse: collapse; font-size: .9rem; } td, th { border-bottom: 1px solid #ddd; padding: .15rem .6rem; text-align: left; }
form { display: inline-block; margin: .4rem .6rem .2rem 0; vertical-align: top; }
button { font: inherit; padding: .35rem .9rem; } .approve { background: #2e7d32; color: #fff; border: 0; border-radius: 4px; }
.reject { background: #b71c1c; color: #fff; border: 0; border-radius: 4px; }
textarea, input[type=text], input[type=password] { font: inherit; width: 22rem; max-width: 100%; }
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
    token: str
    allowed_hosts: frozenset[str]
    clock: Callable[[], float] = time.monotonic
    sessions: dict[str, _Session] = field(default_factory=dict)
    failures: deque[float] = field(default_factory=deque)

    def locked_out(self) -> bool:
        cutoff = self.clock() - LOGIN_WINDOW_SECONDS
        while self.failures and self.failures[0] < cutoff:
            self.failures.popleft()
        return len(self.failures) >= LOGIN_FAILURES

    def new_session(self) -> tuple[str, _Session]:
        now = self.clock()
        for key in [k for k, s in self.sessions.items() if s.expires < now]:
            del self.sessions[key]
        session_id = secrets.token_urlsafe(32)
        session = _Session(
            csrf=secrets.token_urlsafe(32), expires=now + SESSION_SECONDS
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
    token: str,
    *,
    allowed_hosts: Iterable[str],
    clock: Callable[[], float] = time.monotonic,
) -> Starlette:
    state = WebState(
        service=service,
        token=token,
        allowed_hosts=frozenset(h.lower() for h in allowed_hosts),
        clock=clock,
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
            '<link rel="stylesheet" href="/style.css"></head><body>'
            f"{body}</body></html>"
        )
        return HTMLResponse(text, status_code=status)

    def login_page(message: str | None = None, *, status: int = 200) -> HTMLResponse:
        note = f'<p class="flash-error">{esc(message)}</p>' if message else ""
        return page(
            "KASANE approval queue: sign in",
            "<h1>KASANE approval queue</h1>"
            f"{note}"
            "<p>Enter the token printed when <code>kasane-admin web</code> started.</p>"
            '<form method="post" action="/login">'
            '<input type="password" name="token" autocomplete="off" required> '
            '<button type="submit">Sign in</button></form>',
            status=status,
        )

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

    async def login_form(request: Request) -> Response:
        denied = check_host(request)
        if denied is not None:
            return denied
        return login_page()

    async def login(request: Request) -> Response:
        denied = check_host(request) or check_origin(request)
        if denied is not None:
            return denied
        if state.locked_out():
            return PlainTextResponse(
                "too many attempts; wait a minute",
                status_code=429,
                headers={"Retry-After": str(int(LOGIN_WINDOW_SECONDS))},
            )
        form = await read_form(request)
        if isinstance(form, Response):
            return form
        sent = form.get("token", "")
        if not hmac.compare_digest(sent.encode(), state.token.encode()):
            state.failures.append(state.clock())
            return login_page("That token is not right.", status=401)
        session_id, _ = state.new_session()
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=SESSION_SECONDS,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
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


def new_token() -> str:
    return secrets.token_urlsafe(32)


def run_web(
    service: TrustService,
    *,
    host: str,
    port: int,
    allow_non_loopback: bool = False,
    allowed_hosts: Iterable[str] = (),
) -> int:
    """Serve the page until interrupted; the token is printed once, to stderr."""

    import uvicorn

    if not 1 <= port <= 65535:
        raise ValueError("--port must be between 1 and 65535")
    extra = [h for h in allowed_hosts if h]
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
    bind = "127.0.0.1" if host == "localhost" else host.strip("[]")
    names = extra or default_allowed_hosts(host, port)
    token = new_token()
    app = build_web_app(service, token, allowed_hosts=names)
    scheme_note = (
        " (this page speaks plain HTTP: reach it through your TLS front end, https://)"
        if not is_loopback(host)
        else ""
    )
    print(
        f"kasane-admin web: open http://{names[0]}/login{scheme_note} and enter this "
        f"token (shown once, valid until this process stops):\n{token}",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(app, host=bind, port=port, log_level="warning", access_log=False)
    return 0


__all__ = [
    "build_web_app",
    "default_allowed_hosts",
    "is_loopback",
    "new_token",
    "run_web",
]
