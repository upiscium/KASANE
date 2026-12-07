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
TOKEN = "unit-test-token-" + "x" * 27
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


def make_app(service: TrustService, clock: Clock | None = None) -> Any:
    return build_web_app(
        service,
        TOKEN,
        allowed_hosts=[HOST, "localhost:8765"],
        clock=clock or time.monotonic,
    )


def run_client(
    app: Any, scenario: Callable[[httpx2.AsyncClient], Awaitable[None]]
) -> None:
    async def main() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url=f"http://{HOST}"
        ) as client:
            await scenario(client)

    anyio.run(main)


FORM = {"Content-Type": "application/x-www-form-urlencoded"}


async def sign_in(client: httpx2.AsyncClient) -> str:
    """Log in and return the CSRF token of the session."""

    response = await client.post("/login", data={"token": TOKEN})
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
        assert TOKEN not in login.text

    run_client(make_app(service), scenario)


def test_a_wrong_token_is_refused_and_a_good_one_sets_a_strict_http_only_cookie(
    service: TrustService,
) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        bad = await client.post("/login", data={"token": "nope"})
        assert bad.status_code == 401
        assert (
            "set-cookie" not in bad.headers and "kasane_admin_session" not in bad.text
        )
        good = await client.post("/login", data={"token": TOKEN})
        cookie = good.headers["set-cookie"].lower()
        assert good.status_code == 303
        assert (
            "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
        )
        assert TOKEN.lower() not in cookie

    run_client(make_app(service), scenario)


def test_repeated_wrong_tokens_lock_the_login_for_a_while(
    service: TrustService,
) -> None:
    clock = Clock()

    async def scenario(client: httpx2.AsyncClient) -> None:
        for _ in range(LOGIN_FAILURES):
            assert (
                await client.post("/login", data={"token": "bad"})
            ).status_code == 401
        # Even the right token is refused during the lockout.
        locked = await client.post("/login", data={"token": TOKEN})
        assert locked.status_code == 429 and "retry-after" in locked.headers
        clock.now += LOGIN_WINDOW_SECONDS + 1
        assert (await client.post("/login", data={"token": TOKEN})).status_code == 303

    run_client(make_app(service, clock), scenario)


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
                "/login", data={"token": TOKEN}, headers={"Host": "evil.example"}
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
        clock.now += 9 * 3600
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
            assert response.headers["referrer-policy"] == "no-referrer"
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
    service: TrustService, monkeypatch: pytest.MonkeyPatch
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
        )
        == 0
    )
    assert started[-1]["host"] == "10.0.0.5" and started[-1]["access_log"] is False


def test_the_token_is_printed_once_to_stderr_and_not_logged(
    service: TrustService,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.append((app, kw)))

    assert run_web(service, host="127.0.0.1", port=8765) == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "http://127.0.0.1:8765/login" in captured.err
    token = captured.err.strip().splitlines()[-1]
    assert len(token) >= 40 and captured.err.count(token) == 1
    app, kwargs = seen[0]
    assert kwargs["host"] == "127.0.0.1" and kwargs["log_level"] == "warning"
    assert app.state.web.token == token and kwargs["access_log"] is False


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
        service, TOKEN, allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"]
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
                await client.post("/login", data={"token": "wrong"})
            ).status_code == 401
            assert (
                await client.post("/login", data={"token": TOKEN})
            ).status_code == 303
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
