"""``kasane-admin web``: the approval queue as a web page (#98)."""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
import uvicorn
from test_admin import REF, agent, distinct, proposal, signal, to_t2

from kasane import admin_web
from kasane.admin import main as admin_main
from kasane.admin_auth import (
    CredentialsError,
    ScryptParams,
    make_credentials,
    write_credentials,
)
from kasane.admin_web import (
    LOGIN_FAILURES,
    LOGIN_WINDOW_SECONDS,
    MAX_BODY_BYTES,
    build_web_app,
    default_allowed_hosts,
    is_loopback,
    run_web,
)
from kasane.trust import (
    ChangedSinceShownError,
    TrustRejectedError,
    TrustService,
)
from kasane.vault.models import KnowledgeStatus
from kasane.vault.repository import VaultRepository

HOST = "127.0.0.1:8765"
USER = "operator"
PASSWORD = "correct horse battery staple"
# Cheap scrypt for the tests; the real cost is a default of the module.
FAST = ScryptParams(n=2**4, r=8, p=1)
CREDENTIALS = make_credentials(USER, PASSWORD, params=FAST)
SECOND = "vault://project/kasane/procedures/second-candidate"
LOW = "vault://project/kasane/procedures/only-verified"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    return tmp_path / "vault.db"


@pytest.fixture
def service(vault: Path) -> TrustService:
    return TrustService(VaultRepository(vault))


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_app(service: TrustService, clock: Clock | None = None, **options: Any) -> Any:
    return build_web_app(
        service,
        CREDENTIALS,
        allowed_hosts=[HOST, "localhost:8765"],
        clock=clock or time.monotonic,
        **options,
    )


def run_client(
    app: Any,
    scenario: Callable[[httpx2.AsyncClient], Awaitable[None]],
    *,
    client_address: tuple[str, int] = ("127.0.0.1", 50000),
    scheme: str = "http",
) -> None:
    async def main() -> None:
        transport = httpx2.ASGITransport(app=app, client=client_address)
        async with httpx2.AsyncClient(
            transport=transport, base_url=f"{scheme}://{HOST}"
        ) as client:
            await scenario(client)

    anyio.run(main)


FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def login_token_of(page: str) -> str:
    match = re.search(r'name="login_token" value="([^"]+)"', page)
    assert match, "no login form token on the page"
    return match.group(1)


async def log_in(
    client: httpx2.AsyncClient,
    *,
    username: str = USER,
    password: str = PASSWORD,
    headers: dict[str, str] | None = None,
) -> httpx2.Response:
    """Fetch the form (its token and cookie), then post the credentials."""

    form = await client.get("/login", headers=headers)
    assert form.status_code == 200, form.status_code
    return await client.post(
        "/login",
        data={
            "login_token": login_token_of(form.text),
            "username": username,
            "password": password,
        },
        headers=headers,
    )


async def sign_in(client: httpx2.AsyncClient) -> str:
    """Log in and return the CSRF token of the session."""

    response = await log_in(client)
    assert response.status_code == 303
    page = await client.get("/")
    assert page.status_code == 200
    return csrf_of(page.text)


def csrf_of(page: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', page)
    assert match, "no CSRF token on the page"
    return match.group(1)


def shown_refs(page: str) -> list[str]:
    return re.findall(r'<p class="meta"><code>([^<]+)</code>', page)


def event_shape(service: TrustService, ref: str) -> list[tuple[str, str, Any]]:
    return [
        (e.event_type.value, e.actor, e.metadata)
        for e in service.repository.list_events(ref)
    ]


def to_t2_distinct(service: TrustService, ref: str, index: int, author: str) -> None:
    """Like ``to_t2`` with a body that is not a near-duplicate of the others."""

    service.propose(proposal(ref, body=distinct(index)), agent(f"author-{ref}", author))
    service.signal(
        signal("verification", ref, verification="passed", note="ok"),
        agent(f"v-{ref}", "reviewer"),
    )
    for session in ("u1", "u2"):
        service.signal(
            signal("outcome", ref, outcome="success", note="ok"),
            agent(f"{session}-{ref}", "user"),
        )


def two_candidates(service: TrustService) -> None:
    to_t2(service, REF)
    to_t2_distinct(service, SECOND, 2, "someone")
    # Verified only (one verification, no successes): not in the queue.
    service.propose(proposal(LOW, body=distinct(3)), agent("l"))
    service.signal(
        signal("verification", LOW, verification="passed", note="ok"),
        agent("lv", "reviewer"),
    )


# -- sign in --------------------------------------------------------------------
def test_the_queue_needs_a_session_and_the_login_page_has_no_script(
    service: TrustService,
) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        home = await client.get("/")
        assert home.status_code == 303 and home.headers["location"] == "/login"
        login = await client.get("/login")
        assert login.status_code == 200
        assert "<script" not in login.text.lower()
        assert PASSWORD not in login.text
        assert 'type="password"' in login.text and 'name="username"' in login.text

    run_client(make_app(service), scenario)


def test_a_wrong_password_and_a_wrong_user_get_the_same_refusal_and_no_session(
    service: TrustService,
) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        bad_password = await log_in(client, password="not the right password")
        bad_user = await log_in(client, username="nobody")
        for bad in (bad_password, bad_user):
            assert bad.status_code == 401
            cookies = bad.headers.get_list("set-cookie")
            assert not any("kasane_admin_session" in c for c in cookies)
            assert "That user name or password is not right." in bad.text
        # Nothing tells the two apart: same status, same text (the form token differs).
        assert re.sub(r'value="[^"]+"', "", bad_password.text) == re.sub(
            r'value="[^"]+"', "", bad_user.text
        )
        assert (await client.get("/")).status_code == 303

    run_client(make_app(service), scenario)


def test_a_good_login_sets_a_strict_http_only_cookie_and_hides_the_password(
    service: TrustService,
) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        good = await log_in(client)
        cookies = " ".join(good.headers.get_list("set-cookie")).lower()
        assert good.status_code == 303
        assert "kasane_admin_session=" in cookies
        assert (
            "httponly" in cookies
            and "samesite=strict" in cookies
            and "path=/" in cookies
        )
        assert "secure" not in cookies  # plain HTTP: the browser would drop it
        assert PASSWORD.lower() not in cookies
        assert "max-age=86400" in cookies  # the default session is a day

    run_client(make_app(service), scenario)


def test_the_session_cookie_is_secure_over_https_or_when_asked(
    service: TrustService,
) -> None:
    async def https(client: httpx2.AsyncClient) -> None:
        good = await log_in(client)
        assert "secure" in " ".join(good.headers.get_list("set-cookie")).lower()

    run_client(make_app(service), https, scheme="https")

    async def forced(client: httpx2.AsyncClient) -> None:
        # The nonce cookie is Secure too, so a plain-http client (like a browser)
        # does not send it back by itself: replay it by hand.
        form = await client.get("/login")
        nonce = _login_cookie_header(form).split(";")[0]
        good = await client.post(
            "/login",
            data={
                "login_token": login_token_of(form.text),
                "username": USER,
                "password": PASSWORD,
            },
            headers={"Cookie": nonce},
        )
        assert good.status_code == 303
        assert "secure" in " ".join(good.headers.get_list("set-cookie")).lower()

    # Behind a TLS proxy the app itself sees plain http: the option forces it.
    run_client(make_app(service, secure_cookies=True), forced)


def _login_cookie_header(response: httpx2.Response) -> str:
    headers = [
        h for h in response.headers.get_list("set-cookie") if "kasane_admin_login" in h
    ]
    assert len(headers) == 1, headers
    return headers[0]


def test_the_login_nonce_cookie_is_secure_exactly_when_the_session_cookie_is(
    service: TrustService,
) -> None:
    async def https(client: httpx2.AsyncClient) -> None:
        form = await client.get("/login")
        assert "secure" in _login_cookie_header(form).lower()
        failed = await log_in(client, password="not-the-password-at-all")
        assert failed.status_code == 401
        assert "secure" in _login_cookie_header(failed).lower()

    run_client(make_app(service), https, scheme="https")

    async def forced(client: httpx2.AsyncClient) -> None:
        assert "secure" in _login_cookie_header(await client.get("/login")).lower()

    run_client(make_app(service, secure_cookies=True), forced)

    async def plain(client: httpx2.AsyncClient) -> None:
        form = await client.get("/login")
        assert "secure" not in _login_cookie_header(form).lower()
        assert "httponly" in _login_cookie_header(form).lower()

    run_client(make_app(service), plain)


def test_the_session_lifetime_is_configurable(service: TrustService) -> None:
    clock = Clock()

    async def scenario(client: httpx2.AsyncClient) -> None:
        good = await log_in(client)
        assert "max-age=7200" in " ".join(good.headers.get_list("set-cookie")).lower()
        clock.now += 2 * 3600 - 1
        assert (await client.get("/")).status_code == 200
        clock.now += 2
        assert (await client.get("/")).status_code == 303  # expired

    run_client(make_app(service, clock, session_hours=2), scenario)


def test_a_session_lifetime_must_be_positive(service: TrustService) -> None:
    with pytest.raises(ValueError, match="session_hours"):
        make_app(service, session_hours=0)


def test_the_login_form_needs_its_own_token_and_cookie(service: TrustService) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        form = await client.get("/login")
        token = login_token_of(form.text)
        good = {"username": USER, "password": PASSWORD}
        # No token at all, a wrong token, and the right token without the cookie.
        assert (await client.post("/login", data=good)).status_code == 403
        assert (
            await client.post("/login", data={**good, "login_token": "x" * 64})
        ).status_code == 403
        client.cookies.clear()
        assert (
            await client.post("/login", data={**good, "login_token": token})
        ).status_code == 403
        assert (await client.get("/")).status_code == 303

    run_client(make_app(service), scenario)


def test_a_login_form_of_another_process_is_not_accepted(service: TrustService) -> None:
    other = make_app(service)  # a restarted process has another secret

    async def get_token() -> tuple[str, str]:
        transport = httpx2.ASGITransport(app=other)
        async with httpx2.AsyncClient(
            transport=transport, base_url=f"http://{HOST}"
        ) as client:
            form = await client.get("/login")
            return login_token_of(form.text), client.cookies["kasane_admin_login"]

    token, nonce = anyio.run(get_token)

    async def scenario(client: httpx2.AsyncClient) -> None:
        client.cookies.set("kasane_admin_login", nonce, path="/login")
        response = await client.post(
            "/login",
            data={"login_token": token, "username": USER, "password": PASSWORD},
        )
        assert response.status_code == 403

    run_client(make_app(service), scenario)


def test_repeated_failures_lock_that_address_for_a_while(
    service: TrustService,
) -> None:
    clock = Clock()

    async def scenario(client: httpx2.AsyncClient) -> None:
        for _ in range(LOGIN_FAILURES):
            assert (
                await log_in(client, password="wrong password 1")
            ).status_code == 401
        # Even the right password is refused during the lockout.
        locked = await client.post(
            "/login",
            data={"login_token": "x", "username": USER, "password": PASSWORD},
        )
        assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
        clock.now += LOGIN_WINDOW_SECONDS + 1
        assert (await log_in(client)).status_code == 303

    run_client(make_app(service, clock), scenario)


def test_one_address_cannot_lock_another_out(service: TrustService) -> None:
    app = make_app(service)

    async def attacker(client: httpx2.AsyncClient) -> None:
        for _ in range(LOGIN_FAILURES):
            await log_in(client, password="wrong password 1")
        assert (await log_in(client)).status_code == 429

    async def operator(client: httpx2.AsyncClient) -> None:
        assert (await log_in(client)).status_code == 303  # unaffected

    run_client(app, attacker, client_address=("203.0.113.9", 4000))
    run_client(app, operator, client_address=("192.0.2.10", 5000))


def test_a_successful_login_forgives_earlier_failures_of_that_address(
    service: TrustService,
) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        for _ in range(LOGIN_FAILURES - 1):
            await log_in(client, password="wrong password 1")
        csrf = await sign_in(client)
        await client.post("/logout", data={"csrf": csrf})
        for _ in range(LOGIN_FAILURES - 1):
            assert (
                await log_in(client, password="wrong password 2")
            ).status_code == 401
        assert (await log_in(client)).status_code == 303  # still not locked

    run_client(make_app(service), scenario)


def test_the_password_check_runs_for_an_unknown_user_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kasane import admin_auth

    calls: list[str] = []
    real = admin_auth._derive

    def counting(password: str, salt: bytes, params: ScryptParams) -> bytes:
        calls.append(password)
        return real(password, salt, params)

    monkeypatch.setattr(admin_auth, "_derive", counting)

    assert admin_auth.verify(CREDENTIALS, "nobody", PASSWORD) is False
    assert admin_auth.verify(CREDENTIALS, USER, "not the password") is False
    assert admin_auth.verify(CREDENTIALS, USER, PASSWORD) is True
    assert len(calls) == 3  # the expensive step ran every time


# -- what is shown --------------------------------------------------------------
def test_the_page_shows_exactly_the_queue_the_cli_shows(
    vault: Path,
    service: TrustService,
    capsys: pytest.CaptureFixture[str],
) -> None:
    two_candidates(service)
    assert admin_main(["--vault", str(vault), "--json", "queue"]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert {item["knowledge_ref"] for item in cli} == {REF, SECOND}  # LOW is not in it

    async def scenario(client: httpx2.AsyncClient) -> None:
        await sign_in(client)
        page = (await client.get("/")).text
        assert sorted(shown_refs(page)) == sorted(item["knowledge_ref"] for item in cli)
        assert LOW not in page
        for item in cli:
            assert f"revision {item['revision']}" in page
            assert f"corroborations: {item['corroborations']}" in page
            assert f"successes: {item['successes']}" in page
            for actor in item["actors"]:
                assert f"<td>{actor}</td>" in page  # who vouched, from the event log

    run_client(make_app(service), scenario)


def test_an_empty_queue_says_so(service: TrustService) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        await sign_in(client)
        page = (await client.get("/")).text
        assert "0 item(s)" in page and "Nothing is waiting." in page

    run_client(make_app(service), scenario)


# -- actions: the same effects and events as the CLI ----------------------------
def test_approve_makes_it_canonical_with_the_same_events_as_the_cli(
    tmp_path: Path, service: TrustService, capsys: pytest.CaptureFixture[str]
) -> None:
    to_t2(service)
    twin_path = tmp_path / "twin.db"
    twin = TrustService(VaultRepository(twin_path))
    to_t2(twin)
    assert (
        admin_main(["--vault", str(twin_path), "approve", REF, "--note", "looks right"])
        == 0
    )
    capsys.readouterr()

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        revision = service.repository.get_knowledge(REF).revision
        done = await client.post(
            "/approve",
            data={
                "csrf": csrf,
                "ref": REF,
                "revision": str(revision),
                "note": "looks right",
            },
        )
        assert done.status_code == 303
        assert "is now canonical" in (await client.get("/")).text

    run_client(make_app(service), scenario)

    assert service.repository.get_knowledge(REF).status is KnowledgeStatus.CANONICAL
    web = event_shape(service, REF)
    assert web[-1][:2] == ("PROMOTED", "operator")
    # Same event types, actors and decision metadata as `kasane-admin approve`.
    assert [(t, a) for t, a, _ in web] == [(t, a) for t, a, _ in event_shape(twin, REF)]
    assert web[-1][2] == event_shape(twin, REF)[-1][2]


def test_reject_needs_a_reason_and_archives_with_the_same_events_as_the_cli(
    tmp_path: Path, service: TrustService, capsys: pytest.CaptureFixture[str]
) -> None:
    to_t2(service)
    twin_path = tmp_path / "twin.db"
    twin = TrustService(VaultRepository(twin_path))
    to_t2(twin)
    assert (
        admin_main(["--vault", str(twin_path), "reject", REF, "--reason", "outdated"])
        == 0
    )
    capsys.readouterr()

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        revision = str(service.repository.get_knowledge(REF).revision)
        empty = await client.post(
            "/reject",
            data={"csrf": csrf, "ref": REF, "revision": revision, "reason": "  "},
        )
        assert empty.status_code == 303
        assert "A reason is required" in (await client.get("/")).text
        assert service.repository.get_knowledge(REF).status is KnowledgeStatus.VERIFIED
        done = await client.post(
            "/reject",
            data={"csrf": csrf, "ref": REF, "revision": revision, "reason": "outdated"},
        )
        assert done.status_code == 303
        assert "was rejected and archived" in (await client.get("/")).text

    run_client(make_app(service), scenario)

    assert service.repository.get_knowledge(REF).status is KnowledgeStatus.ARCHIVED
    web = event_shape(service, REF)
    assert [(t, a) for t, a, _ in web] == [(t, a) for t, a, _ in event_shape(twin, REF)]
    assert web[-1][2] == event_shape(twin, REF)[-1][2]
    assert web[-1][1] == "operator"


def test_an_action_applies_only_to_the_revision_that_was_shown(
    service: TrustService,
) -> None:
    to_t2(service)
    shown = service.repository.get_knowledge(REF).revision

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        # A reviewer holding an older revision (the record moved on since).
        stale = await client.post(
            "/approve", data={"csrf": csrf, "ref": REF, "revision": str(shown - 1)}
        )
        assert stale.status_code == 303
        assert "changed since it was shown" in (await client.get("/")).text
        assert service.repository.get_knowledge(REF).status is KnowledgeStatus.VERIFIED
        stale_reject = await client.post(
            "/reject",
            data={"csrf": csrf, "ref": REF, "revision": str(shown + 3), "reason": "x"},
        )
        assert stale_reject.status_code == 303
        assert service.repository.get_knowledge(REF).status is KnowledgeStatus.VERIFIED

    run_client(make_app(service), scenario)


def test_the_trust_service_refuses_a_changed_revision_and_writes_nothing(
    service: TrustService,
) -> None:
    to_t2(service)
    record = service.repository.get_knowledge(REF)
    events = len(service.repository.list_events(REF))

    with pytest.raises(ChangedSinceShownError, match="changed since it was shown"):
        service.approve(REF, expected_revision=record.revision + 1)
    with pytest.raises(ChangedSinceShownError):
        service.reject(REF, reason="r", expected_revision=record.revision - 1)

    assert len(service.repository.list_events(REF)) == events
    assert service.repository.get_knowledge(REF).status is KnowledgeStatus.VERIFIED
    # The CLI path (no expected revision) is unchanged.
    assert service.approve(REF).record.status is KnowledgeStatus.CANONICAL


def test_something_not_in_the_queue_is_refused_with_a_message(
    service: TrustService,
) -> None:
    two_candidates(service)
    revision = service.repository.get_knowledge(LOW).revision

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        await client.post(
            "/approve", data={"csrf": csrf, "ref": LOW, "revision": str(revision)}
        )
        flash = (await client.get("/")).text
        assert "Refused:" in flash and "not approval-eligible" in flash
        assert service.repository.get_knowledge(LOW).status is KnowledgeStatus.VERIFIED

    run_client(make_app(service), scenario)


def test_frozen_agent_writes_do_not_stop_the_operator_but_are_shown(
    service: TrustService,
) -> None:
    to_t2(service)
    service.freeze(reason="incident")
    revision = str(service.repository.get_knowledge(REF).revision)

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        page = (await client.get("/")).text
        assert "agent writes are frozen" in page
        await client.post(
            "/approve", data={"csrf": csrf, "ref": REF, "revision": revision}
        )
        assert service.repository.get_knowledge(REF).status is KnowledgeStatus.CANONICAL

    run_client(make_app(service), scenario)


# -- request checks ------------------------------------------------------------
def test_a_post_without_the_csrf_token_or_with_a_wrong_one_does_nothing(
    service: TrustService,
) -> None:
    to_t2(service)
    revision = str(service.repository.get_knowledge(REF).revision)

    async def scenario(client: httpx2.AsyncClient) -> None:
        await sign_in(client)
        for data in (
            {"ref": REF, "revision": revision},
            {"csrf": "wrong", "ref": REF, "revision": revision},
            {"csrf": "", "ref": REF, "revision": revision},
        ):
            assert (await client.post("/approve", data=data)).status_code == 403
        assert service.repository.get_knowledge(REF).status is KnowledgeStatus.VERIFIED

    run_client(make_app(service), scenario)


def test_a_post_without_a_session_is_refused(service: TrustService) -> None:
    to_t2(service)

    async def scenario(client: httpx2.AsyncClient) -> None:
        response = await client.post(
            "/approve", data={"csrf": "x", "ref": REF, "revision": "1"}
        )
        assert response.status_code == 403
        assert service.repository.get_knowledge(REF).status is KnowledgeStatus.VERIFIED

    run_client(make_app(service), scenario)


def test_only_the_configured_host_names_are_answered(service: TrustService) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        for path in ("/", "/login"):
            rebound = await client.get(path, headers={"Host": "evil.example:8765"})
            assert rebound.status_code == 421
        assert (
            await client.post(
                "/login",
                data={"username": USER, "password": PASSWORD},
                headers={"Host": "evil.example"},
            )
        ).status_code == 421
        assert (
            await client.get("/login", headers={"Host": "localhost:8765"})
        ).status_code == 200

    run_client(make_app(service), scenario)


def test_cross_origin_and_cross_site_posts_are_refused(service: TrustService) -> None:
    to_t2(service)
    revision = str(service.repository.get_knowledge(REF).revision)

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        data = {"csrf": csrf, "ref": REF, "revision": revision}
        evil = await client.post(
            "/approve", data=data, headers={"Origin": "http://evil.example"}
        )
        site = await client.post(
            "/approve", data=data, headers={"Sec-Fetch-Site": "cross-site"}
        )
        assert evil.status_code == 403 and site.status_code == 403
        assert service.repository.get_knowledge(REF).status is KnowledgeStatus.VERIFIED
        ok = await client.post(
            "/approve", data=data, headers={"Origin": f"http://{HOST}"}
        )
        assert ok.status_code == 303

    run_client(make_app(service), scenario)


def test_content_type_and_body_size_are_checked(service: TrustService) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        wrong_type = await client.post(
            "/approve",
            content=b'{"csrf": "x"}',
            headers={"Content-Type": "application/json"},
        )
        assert wrong_type.status_code == 415
        huge = await client.post(
            "/approve",
            content=b"csrf=" + csrf.encode() + b"&note=" + b"a" * (MAX_BODY_BYTES + 10),
            headers=FORM,
        )
        assert huge.status_code == 413
        bad = await client.post("/approve", content=b"csrf=\xff\xfe", headers=FORM)
        assert bad.status_code == 400

    run_client(make_app(service), scenario)


def test_signing_out_ends_the_session(service: TrustService) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        assert (await client.post("/logout", data={"csrf": "wrong"})).status_code == 403
        out = await client.post("/logout", data={"csrf": csrf})
        assert out.status_code == 303 and out.headers["location"] == "/login"
        client.cookies.clear()  # a stolen copy of the old cookie must not work either
        assert (await client.get("/")).status_code == 303

    run_client(make_app(service), scenario)


def test_an_old_session_cookie_stops_working_after_logout(
    service: TrustService,
) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        old = dict(client.cookies)
        await client.post("/logout", data={"csrf": csrf})
        client.cookies.clear()
        for name, value in old.items():
            client.cookies.set(name, value)
        assert (await client.get("/")).status_code == 303

    run_client(make_app(service), scenario)


def test_a_session_expires(service: TrustService) -> None:
    clock = Clock()

    async def scenario(client: httpx2.AsyncClient) -> None:
        await sign_in(client)
        assert (await client.get("/")).status_code == 200
        clock.now += 23 * 3600  # the default session lasts a day
        assert (await client.get("/")).status_code == 200
        clock.now += 2 * 3600
        assert (await client.get("/")).status_code == 303

    run_client(make_app(service, clock), scenario)


# -- agent-written text is never HTML -------------------------------------------
def test_titles_bodies_and_reasons_are_escaped_and_the_page_has_no_script(
    service: TrustService,
) -> None:
    evil_title = '<script>alert("t")</script> & <b>bold</b>'
    evil_body = '<img src=x onerror=alert(1)> "quoted" \'single\' &amp; <a href="javascript:1">x</a>'
    other = "vault://project/kasane/procedures/evil-candidate"
    bad = proposal(other, body=evil_body + distinct(7))
    bad["title"] = evil_title
    service.propose(bad, agent("evil-author", "evilbot"))
    service.signal(
        signal("verification", other, verification="passed", note="ok"),
        agent("ev", "reviewer"),
    )
    for session in ("e1", "e2"):
        service.signal(
            signal("outcome", other, outcome="success", note="ok"),
            agent(session, "user"),
        )

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        page = await client.get("/")
        text = page.text
        assert "<script" not in text.lower()
        assert "&lt;script&gt;" in text and "&lt;img src=x onerror=alert(1)&gt;" in text
        assert "<img" not in text and '<a href="javascript' not in text
        real_tags = re.findall(r"<[^>]*>", text)  # escaped text has no real "<"
        assert not any(re.search(r"\son\w+\s*=", tag) for tag in real_tags)
        # Reflected values are escaped too (a reason with markup, on an error page).
        revision = str(service.repository.get_knowledge(other).revision)
        await client.post(
            "/reject",
            data={
                "csrf": csrf,
                "ref": "vault://project/kasane/procedures/<b>nope",
                "revision": "1",
                "reason": "<i>x</i>",
            },
        )
        flash = (await client.get("/")).text
        assert "<b>nope" not in flash and "<i>x</i>" not in flash
        assert revision.isdigit()

    run_client(make_app(service), scenario)


def test_responses_carry_a_script_forbidding_csp_and_no_external_resources(
    service: TrustService,
) -> None:
    to_t2(service)

    async def scenario(client: httpx2.AsyncClient) -> None:
        await sign_in(client)
        for path in ("/login", "/", "/style.css"):
            response = await client.get(path)
            policy = response.headers["content-security-policy"]
            assert "default-src 'none'" in policy and "script-src" not in policy
            assert "form-action 'self'" in policy and "frame-ancestors 'none'" in policy
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["referrer-policy"] == "same-origin"
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-frame-options"] == "DENY"
        page = (await client.get("/")).text
        targets = re.findall(r'(?:href|src|action)="([^"]*)"', page)
        assert set(targets) <= {"/style.css", "/approve", "/reject", "/logout"}
        assert "<script" not in page.lower()
        assert "http://" not in page and "https://" not in page

    run_client(make_app(service), scenario)


def test_vault_errors_are_a_message_without_details(
    service: TrustService, monkeypatch: pytest.MonkeyPatch
) -> None:
    to_t2(service)
    revision = str(service.repository.get_knowledge(REF).revision)

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("/secret/path/vault.db is on fire")

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        monkeypatch.setattr(service, "approve", boom)
        await client.post(
            "/approve", data={"csrf": csrf, "ref": REF, "revision": revision}
        )
        flash = (await client.get("/")).text
        assert "could not be updated" in flash
        assert "/secret/path" not in flash and "on fire" not in flash

    run_client(make_app(service), scenario)


# -- starting it ----------------------------------------------------------------
def test_non_loopback_needs_a_flag_and_a_host_name_and_a_valid_port(
    service: TrustService, login_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(kw))

    with pytest.raises(ValueError, match="non-loopback"):
        run_web(service, host="0.0.0.0", port=8765)
    with pytest.raises(ValueError, match="--allowed-host"):
        run_web(service, host="0.0.0.0", port=8765, allow_non_loopback=True)
    with pytest.raises(ValueError, match="--port"):
        run_web(service, host="127.0.0.1", port=0)
    assert started == []
    assert (
        run_web(
            service,
            host="10.0.0.5",
            port=9000,
            allow_non_loopback=True,
            allowed_hosts=["review.example:9000"],
            credentials_path=login_file,
        )
        == 0
    )
    assert started[-1]["host"] == "10.0.0.5" and started[-1]["access_log"] is False


@pytest.fixture
def login_file(tmp_path: Path) -> Path:
    path = tmp_path / "login.json"
    write_credentials(path, CREDENTIALS)
    return path


def test_the_start_prints_no_secret_and_serves_with_the_stored_login(
    service: TrustService,
    login_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.append((app, kw)))

    assert (
        run_web(service, host="127.0.0.1", port=8765, credentials_path=login_file) == 0
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "http://127.0.0.1:8765/login" in captured.err
    assert f"'{USER}'" in captured.err and PASSWORD not in captured.err
    app, kwargs = seen[0]
    assert kwargs["host"] == "127.0.0.1" and kwargs["log_level"] == "warning"
    assert app.state.web.credentials.username == USER
    assert kwargs["access_log"] is False and kwargs["proxy_headers"] is False


def test_proxy_headers_are_trusted_only_from_the_listed_addresses(
    service: TrustService, login_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.append(kw))

    run_web(
        service,
        host="127.0.0.1",
        port=8765,
        credentials_path=login_file,
        forwarded_allow_ips="10.0.0.2",
    )

    assert seen[0]["proxy_headers"] is True
    assert seen[0]["forwarded_allow_ips"] == "10.0.0.2"


def test_allowed_hosts_may_be_given_as_a_comma_separated_list(
    service: TrustService, login_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.append(app))

    run_web(
        service,
        host="0.0.0.0",
        port=8000,
        allow_non_loopback=True,
        allowed_hosts=["review.example:8443, 127.0.0.1:8000", ""],
        credentials_path=login_file,
    )

    assert seen[0].state.web.allowed_hosts == {
        "review.example:8443",
        "127.0.0.1:8000",
    }


def test_the_page_refuses_to_start_without_a_login_and_says_how_to_make_one(
    vault: Path, service: TrustService, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        admin_main(["--vault", str(vault), "web"])

    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert "web-password" in err and "no login is set up" in err


def test_the_page_refuses_a_login_file_that_others_can_read(
    service: TrustService,
    login_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    login_file.chmod(0o644)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)

    with pytest.raises(CredentialsError, match="readable by other users"):
        run_web(service, host="127.0.0.1", port=8765, credentials_path=login_file)


def test_the_cli_refuses_a_public_address_with_a_message(
    vault: Path, service: TrustService, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        admin_main(["--vault", str(vault), "web", "--host", "0.0.0.0"])

    assert exit_info.value.code == 1
    assert "non-loopback" in capsys.readouterr().err


def test_host_helpers() -> None:
    assert is_loopback("127.0.0.1") and is_loopback("localhost") and is_loopback("::1")
    assert not is_loopback("0.0.0.0") and not is_loopback("10.0.0.5")
    assert not is_loopback("example.com")
    assert default_allowed_hosts("127.0.0.1", 8765) == [
        "127.0.0.1:8765",
        "localhost:8765",
    ]
    assert default_allowed_hosts("::1", 9) == ["[::1]:9"]
    assert admin_web.SECURITY_HEADERS["Cache-Control"] == "no-store"


# -- over a real socket ---------------------------------------------------------
@pytest.fixture
def live(service: TrustService) -> Iterator[tuple[str, int]]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    app = build_web_app(
        service,
        CREDENTIALS,
        allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"],
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="error", access_log=False
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_a_round_trip_over_a_real_socket(
    service: TrustService, live: tuple[str, int]
) -> None:
    to_t2(service)
    to_t2_distinct(service, SECOND, 2, "someone")
    base, port = live

    async def main() -> None:
        async with httpx2.AsyncClient(base_url=base) as client:
            assert (await client.get("/")).status_code == 303
            assert (
                await log_in(client, password="wrong password 1")
            ).status_code == 401
            assert (await log_in(client)).status_code == 303
            page = (await client.get("/")).text
            assert sorted(shown_refs(page)) == sorted([REF, SECOND])
            csrf = csrf_of(page)
            first = str(service.repository.get_knowledge(REF).revision)
            second = str(service.repository.get_knowledge(SECOND).revision)
            assert (
                await client.post(
                    "/approve", data={"csrf": csrf, "ref": REF, "revision": first}
                )
            ).status_code == 303
            assert (
                await client.post(
                    "/reject",
                    data={
                        "csrf": csrf,
                        "ref": SECOND,
                        "revision": second,
                        "reason": "no",
                    },
                )
            ).status_code == 303
            assert "Nothing is waiting." in (await client.get("/")).text
            # A request that names another Host is not answered (real header, real port).
            rebound = await client.get("/", headers={"Host": f"evil.example:{port}"})
            assert rebound.status_code == 421

    anyio.run(main)

    assert service.repository.get_knowledge(REF).status is KnowledgeStatus.CANONICAL
    assert service.repository.get_knowledge(SECOND).status is KnowledgeStatus.ARCHIVED


def test_trust_rejected_errors_stay_value_errors_for_the_cli() -> None:
    # `kasane-admin` turns ValueError subclasses into a message and exit 1.
    assert issubclass(ChangedSinceShownError, TrustRejectedError)
    assert issubclass(TrustRejectedError, ValueError)


def test_a_failure_reported_after_the_page_was_rendered_blocks_the_approval(
    service: TrustService,
) -> None:
    to_t2(service)
    shown = str(service.repository.get_knowledge(REF).revision)

    async def scenario(client: httpx2.AsyncClient) -> None:
        csrf = await sign_in(client)
        # After rendering: a third user reports a failure (the revision does not change).
        service.signal(
            signal("outcome", REF, outcome="failure", note="broke in production"),
            agent("late-user", "someone-else"),
        )
        assert str(service.repository.get_knowledge(REF).revision) == shown
        await client.post(
            "/approve", data={"csrf": csrf, "ref": REF, "revision": shown}
        )
        flash = (await client.get("/")).text
        assert "Refused:" in flash and "not approval-eligible" in flash
        assert (
            service.repository.get_knowledge(REF).status
            is not KnowledgeStatus.CANONICAL
        )

    run_client(make_app(service), scenario)


# -- what a browser really sends (#119) --------------------------------------------
BROWSER = {
    "Origin": f"http://{HOST}",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "navigate",
}


def test_the_headers_declare_a_referrer_policy_that_keeps_the_origin_on_posts(
    service: TrustService,
) -> None:
    """`no-referrer` makes browsers send `Origin: null` on form POSTs: nobody could sign in."""

    async def scenario(client: httpx2.AsyncClient) -> None:
        for path in ("/login", "/style.css"):
            policy = (await client.get(path)).headers["referrer-policy"]
            assert policy == "same-origin", (path, policy)

    run_client(make_app(service), scenario)


def test_a_browser_can_sign_in_approve_reject_and_sign_out(
    service: TrustService,
) -> None:
    to_t2(service)
    refs = [REF]
    revision = str(service.repository.get_knowledge(REF).revision)

    async def scenario(client: httpx2.AsyncClient) -> None:
        signed_in = await log_in(client, headers=BROWSER)
        assert signed_in.status_code == 303, signed_in.text
        page = await client.get("/", headers=BROWSER)
        csrf = csrf_of(page.text)
        data = {"csrf": csrf, "ref": refs[0], "revision": revision}
        rejected_without_reason = await client.post(
            "/reject", data={**data, "reason": ""}, headers=BROWSER
        )
        assert rejected_without_reason.status_code == 303  # flash, nothing written
        approved = await client.post("/approve", data=data, headers=BROWSER)
        assert approved.status_code == 303
        assert service.repository.get_knowledge(REF).status is KnowledgeStatus.CANONICAL
        out = await client.post("/logout", data={"csrf": csrf}, headers=BROWSER)
        assert out.status_code == 303

    run_client(make_app(service), scenario)


def test_origin_null_and_foreign_origins_stay_refused_everywhere(
    service: TrustService,
) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        form = await client.get("/login")
        token = login_token_of(form.text)
        for origin in ("null", "http://evil.example", f"http://{HOST}.evil.example"):
            response = await client.post(
                "/login",
                data={"login_token": token, "username": USER, "password": PASSWORD},
                headers={"Origin": origin},
            )
            assert response.status_code == 403, origin
            assert "cross-origin" in response.text
        assert (await client.get("/")).status_code == 303  # not signed in

    run_client(make_app(service), scenario)


def test_the_https_front_end_origin_is_accepted_with_the_forwarded_scheme(
    service: TrustService,
) -> None:
    """Behind the TLS proxy the browser's Origin is https while the app sees http."""

    async def scenario(client: httpx2.AsyncClient) -> None:
        headers = {**BROWSER, "Origin": f"https://{HOST}"}
        assert (await log_in(client, headers=headers)).status_code == 303

    run_client(make_app(service), scenario)


def browser_origin_for(policy: str, host: str) -> str:
    """The Origin a browser sends on a same-origin form POST under ``policy``.

    Fetch standard, "append a request `Origin` header": for a request that is not GET
    or HEAD the origin is serialized as `null` when the referrer policy is
    `no-referrer`; otherwise (`same-origin`, `strict-origin`, ...) it is the origin.
    """

    return "null" if policy == "no-referrer" else f"http://{host}"


def test_a_browser_following_the_declared_referrer_policy_can_sign_in(
    service: TrustService,
) -> None:
    """The failure of #119, derived from the server's own header instead of assumed."""

    async def scenario(client: httpx2.AsyncClient) -> None:
        form = await client.get("/login")
        policy = form.headers["referrer-policy"]
        origin = browser_origin_for(policy, HOST)
        assert origin != "null", f"Referrer-Policy {policy!r} makes browsers send null"
        signed_in = await client.post(
            "/login",
            data={
                "login_token": login_token_of(form.text),
                "username": USER,
                "password": PASSWORD,
            },
            headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"},
        )
        assert signed_in.status_code == 303

    run_client(make_app(service), scenario)


# -- dark theme (#118) ------------------------------------------------------------
def _luminance(hex_colour: str) -> float:
    digits = hex_colour.lstrip("#")
    channels = [int(digits[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(first: str, second: str) -> float:
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


DECLARED_PAIRS = [
    ("text", "bg"),
    ("text", "panel"),
    ("muted", "bg"),
    ("muted", "panel"),
    ("text", "pre"),
    ("text", "input-bg"),
    ("ok-text", "ok-bg"),
    ("err-text", "err-bg"),
    ("warn-text", "warn-bg"),
    ("btn-text", "approve"),
    ("btn-text", "reject"),
]


def test_the_stylesheet_is_dark_and_every_declared_pair_is_readable() -> None:
    declared = dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})", admin_web.STYLE))

    assert "color-scheme: dark" in admin_web.STYLE  # dark controls and scrollbars
    assert _luminance(declared["bg"]) < 0.05 and _luminance(declared["panel"]) < 0.05
    for foreground, background in DECLARED_PAIRS:
        ratio = _contrast(declared[foreground], declared[background])
        assert ratio >= 4.5, (foreground, background, round(ratio, 2))


def test_no_light_colours_are_left_outside_the_variables() -> None:
    body = admin_web.STYLE.split("}", 1)[1]  # after the :root block that declares them

    assert not re.findall(
        r"#[0-9a-fA-F]{3,6}\b", body
    )  # every colour goes through a variable


def test_every_page_declares_the_dark_colour_scheme(
    service: TrustService, tmp_path: Path
) -> None:
    app = make_app(service)

    async def scenario(client: httpx2.AsyncClient) -> None:
        login = await client.get("/login")
        assert '<meta name="color-scheme" content="dark">' in login.text
        css = await client.get("/style.css")
        assert css.status_code == 200 and "color-scheme: dark" in css.text
        # still no script and the same strict policy
        assert "<script" not in login.text.lower()
        assert "style-src 'self'" in login.headers["content-security-policy"]

    run_client(app, scenario)


# -- cap on concurrent password hashing (#128) ------------------------------------
def test_at_most_the_capped_number_of_hashes_run_at_once(
    service: TrustService, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    lock = threading.Lock()
    running = 0
    peak = 0
    gate = threading.Event()

    def slow_verify(*args: Any) -> bool:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        gate.wait(5)
        with lock:
            running -= 1
        return False

    monkeypatch.setattr(admin_web, "verify", slow_verify)
    app = make_app(service, max_concurrent_hashes=2, hash_wait_seconds=30)

    async def scenario(client: httpx2.AsyncClient) -> None:
        results: list[int] = []

        async def attempt() -> None:
            results.append((await log_in(client)).status_code)

        async def release_later() -> None:
            while peak < 2:
                await anyio.sleep(0.01)
            await anyio.sleep(0.2)  # a third hash would have started by now
            assert peak == 2
            gate.set()

        async with anyio.create_task_group() as group:
            for _ in range(5):
                group.start_soon(attempt)
            group.start_soon(release_later)
        assert results == [401] * 5

    run_client(app, scenario)
    assert peak == 2


def test_a_sign_in_that_cannot_get_a_slot_is_answered_503_and_not_counted(
    service: TrustService, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    gate = threading.Event()

    def slow_verify(*args: Any) -> bool:
        gate.wait(5)
        return False

    monkeypatch.setattr(admin_web, "verify", slow_verify)
    app = make_app(service, max_concurrent_hashes=1, hash_wait_seconds=0.2)

    async def scenario(client: httpx2.AsyncClient) -> None:
        outcome: dict[str, int] = {}

        async def first() -> None:
            outcome["first"] = (await log_in(client)).status_code

        async with anyio.create_task_group() as group:
            group.start_soon(first)
            await anyio.sleep(0.1)  # the first sign-in holds the only slot
            busy = await log_in(client)
            assert busy.status_code == 503
            assert busy.headers["Retry-After"] == "2"
            gate.set()
        assert outcome["first"] == 401

    run_client(app, scenario)


def test_busy_answers_do_not_lock_an_address_out(
    service: TrustService, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    gate = threading.Event()
    real_verify = admin_web.verify

    def gated(*args: Any) -> bool:
        if not gate.is_set():
            gate.wait(5)
        return real_verify(*args)

    monkeypatch.setattr(admin_web, "verify", gated)
    app = make_app(service, max_concurrent_hashes=1, hash_wait_seconds=0.05)

    async def scenario(client: httpx2.AsyncClient) -> None:
        async def holder() -> None:
            await log_in(client, password="wrong password here")

        async with anyio.create_task_group() as group:
            group.start_soon(holder)
            await anyio.sleep(0.1)
            for _ in range(admin_web.LOGIN_FAILURES + 2):
                assert (await log_in(client)).status_code == 503
            gate.set()
        # Not one 503 counted as a failure: the right password still signs in.
        assert (await log_in(client)).status_code == 303

    run_client(app, scenario)


def test_the_slot_is_freed_after_each_sign_in(service: TrustService) -> None:
    app = make_app(service, max_concurrent_hashes=1, hash_wait_seconds=0.5)

    async def scenario(client: httpx2.AsyncClient) -> None:
        for _ in range(3):
            assert (
                await log_in(client, password="wrong password here")
            ).status_code == 401
        assert (await log_in(client)).status_code == 303

    run_client(app, scenario)
