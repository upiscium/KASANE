"""Writer identity from a gateway-set header (#73)."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from kasane.mcp_server import (
    CORROBORATE_TOOL,
    OUTCOME_TOOL,
    PROPOSE_TOOL,
    TOOL_NAME,
    VERIFY_TOOL,
    WriteAccess,
    build_server,
)
from kasane.mcp_server.__main__ import main as cli_main
from kasane.mcp_server.http import build_http_app, vault_health
from kasane.retrieval.service import Level0RetrievalService
from kasane.trust import AgentContext, TrustService
from kasane.vault.repository import VaultRepository

HEADER = "X-Ritsu-Client"
REF = "vault://global/identity/header-check"


class Served:
    def __init__(self, url: str, repository: VaultRepository) -> None:
        self.url = url
        self.repository = repository

    def actors(self) -> list[str]:
        return [e.actor for e in self.repository.list_events(REF)]


def _serve(tmp_path: Path, write: WriteAccess | None) -> Iterator[Served]:
    repository = VaultRepository(tmp_path / "vault.db")
    service = Level0RetrievalService(repository, tmp_path / "index.db")
    server = build_server(service, write=write)
    app = build_http_app(server, vault_health(service))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    uvi = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=uvi.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not uvi.started and time.time() < deadline:
        time.sleep(0.05)
    assert uvi.started
    try:
        yield Served(f"http://127.0.0.1:{port}/mcp", repository)
    finally:
        uvi.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def gateway(tmp_path: Path) -> Iterator[Served]:
    repository = VaultRepository(tmp_path / "vault.db")
    access = WriteAccess(
        TrustService(repository), identity_header=HEADER, model="gw-model"
    )
    yield from _serve(tmp_path, access)


def client(url: str, client_id: str | None) -> Client:
    headers = {HEADER: client_id} if client_id is not None else {}
    http = httpx2.AsyncClient(headers=headers)
    return Client(streamable_http_client(url, http_client=http))


def proposal() -> dict[str, Any]:
    return {
        "schema_version": "0.1",
        "knowledge_ref": REF,
        "knowledge_type": "procedure",
        "title": "Gateway identity header check",
        "body": "The actor of a write comes from the gateway header only.",
        "sources": [{"source_type": "session", "handle": "s"}],
    }


def call(url: str, client_id: str | None, tool: str, args: dict[str, Any]) -> Any:
    async def run() -> Any:
        async with client(url, client_id) as c:
            return await c.call_tool(tool, args)

    return anyio.run(run)


def test_two_clients_are_recorded_as_two_actors(gateway: Served) -> None:
    written = call(gateway.url, "alpha", PROPOSE_TOOL, proposal())
    corroborated = call(
        gateway.url,
        "beta",
        CORROBORATE_TOOL,
        {"knowledge_ref": REF, "note": "independent confirmation"},
    )

    assert not written.is_error and not corroborated.is_error
    assert gateway.actors()[0] == "alpha"
    assert "beta" in gateway.actors()
    assert "gw:alpha" in str(gateway.repository.list_events(REF)[0].metadata)


def test_a_client_cannot_verify_its_own_proposal(gateway: Served) -> None:
    call(gateway.url, "alpha", PROPOSE_TOOL, proposal())

    own = call(
        gateway.url,
        "alpha",
        VERIFY_TOOL,
        {"knowledge_ref": REF, "verification": "passed", "note": "mine"},
    )
    other = call(
        gateway.url,
        "beta",
        VERIFY_TOOL,
        {"knowledge_ref": REF, "verification": "passed", "note": "reviewed"},
    )

    assert own.is_error and "self-verification" in own.content[0].text
    assert not other.is_error


@pytest.mark.parametrize(
    "client_id",
    [None, "has space", "bad/slash", "", "x" * 200, "policy", "operator", "-lead"],
)
def test_missing_or_invalid_header_is_refused_and_writes_nothing(
    gateway: Served, client_id: str | None
) -> None:
    result = call(gateway.url, client_id, PROPOSE_TOOL, proposal())

    assert result.is_error
    assert "write refused" in result.content[0].text
    assert gateway.actors() == []


def test_tool_arguments_cannot_set_the_actor(gateway: Served) -> None:
    with_actor = {**proposal(), "actor": "root"}
    outcome = call(
        gateway.url,
        "alpha",
        OUTCOME_TOOL,
        {"knowledge_ref": REF, "outcome": "success", "note": "n", "actor": "root"},
    )
    refused = call(gateway.url, "alpha", PROPOSE_TOOL, with_actor)

    assert refused.is_error
    assert outcome.is_error
    assert gateway.actors() == []


def test_retrieval_needs_no_header(gateway: Served) -> None:
    request = {
        "schema_version": "0.1",
        "query": "anything",
        "scope": ["global"],
        "mode": "fast",
        "budget": {"max_tokens": 1000, "max_bytes": 4000, "max_evidence_items": 2},
    }

    result = call(gateway.url, None, TOOL_NAME, request)

    assert not result.is_error


def test_a_fixed_identity_ignores_the_header(tmp_path: Path) -> None:
    repository = VaultRepository(tmp_path / "vault.db")
    fixed = WriteAccess(
        TrustService(repository),
        AgentContext(actor="configured", session="s", model="m"),
    )
    for served in _serve(tmp_path, fixed):
        result = call(served.url, "mallory", PROPOSE_TOOL, proposal())

        assert not result.is_error
        assert served.actors() == ["configured"]


def test_without_a_request_there_is_no_identity(tmp_path: Path) -> None:
    # stdio / in-process: no HTTP request, so the header mode refuses writes.
    repository = VaultRepository(tmp_path / "vault.db")
    access = WriteAccess(
        TrustService(repository), identity_header=HEADER, model="gw-model"
    )
    server = build_server(
        Level0RetrievalService(repository, tmp_path / "i.db"), write=access
    )

    async def run() -> Any:
        async with Client(server) as c:
            return await c.call_tool(PROPOSE_TOOL, proposal())

    result = anyio.run(run)

    assert result.is_error and "missing X-Ritsu-Client header" in result.content[0].text


def test_write_access_needs_exactly_one_identity_source(tmp_path: Path) -> None:
    trust = TrustService(VaultRepository(tmp_path / "v.db"))
    agent = AgentContext(actor="a", session="s", model="m")

    with pytest.raises(ValueError):
        WriteAccess(trust)
    with pytest.raises(ValueError):
        WriteAccess(trust, agent, identity_header=HEADER, model="m")
    with pytest.raises(ValueError):
        WriteAccess(trust, identity_header=HEADER)


@pytest.mark.parametrize(
    "extra",
    [
        ["--transport", "stdio"],  # header mode is HTTP-only
        ["--transport", "streamable-http", "--actor", "a"],
        ["--transport", "streamable-http", "--session", "s"],
        ["--transport", "streamable-http", "--model", ""],
        ["--transport", "streamable-http", "--trusted-identity-header", "bad name"],
    ],
)
def test_cli_rejects_inconsistent_options(
    tmp_path: Path, extra: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault.db"
    VaultRepository(vault)
    base = [
        "serve",
        "--vault",
        str(vault),
        "--allow-write",
        "--model",
        "m",
        "--trusted-identity-header",
        HEADER,
    ]
    with pytest.raises(SystemExit) as exit_info:
        cli_main([*base, *extra])

    assert exit_info.value.code == 2


def test_cli_requires_allow_write(tmp_path: Path) -> None:
    vault = tmp_path / "vault.db"
    VaultRepository(vault)

    with pytest.raises(SystemExit) as exit_info:
        cli_main(
            [
                "serve",
                "--vault",
                str(vault),
                "--transport",
                "streamable-http",
                "--trusted-identity-header",
                HEADER,
            ]
        )

    assert exit_info.value.code == 2


def test_header_name_is_validated_where_it_is_owned(tmp_path: Path) -> None:
    trust = TrustService(VaultRepository(tmp_path / "v.db"))

    for bad in ("bad name", "x" * 65, "a/b"):
        with pytest.raises(ValueError):
            WriteAccess(trust, identity_header=bad, model="m")


def test_missing_request_headers_are_logged_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from kasane.mcp_server import _warn_no_headers

    _warn_no_headers.cache_clear()
    access = WriteAccess(
        TrustService(VaultRepository(tmp_path / "v.db")),
        identity_header="X-Once-Check",
        model="m",
    )

    with caplog.at_level("WARNING", logger="kasane.mcp"):
        for _ in range(3):
            with pytest.raises(ValueError):
                access.resolve(None)

    assert caplog.text.count("gateway identity mode (X-Once-Check)") == 1
