"""The RITSU acceptance script, run against local servers and a fake gateway (#100).

The real gateway is not available to the tests, so a stand-in maps each client's
token to the identity header it would set (RITSU sets `X-Ritsu-Client` from the
authenticated client).  This checks the script's own logic: that it exercises the
right tools and that its PASS/FAIL verdicts are right when identities are separated
and when they are not.
"""

from __future__ import annotations

import argparse
import importlib.util
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import anyio
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from kasane.mcp_server import WriteAccess, build_server
from kasane.mcp_server.http import build_http_app, vault_health
from kasane.retrieval.service import Level0RetrievalService
from kasane.trust import AgentContext, TrustService
from kasane.vault.repository import VaultRepository

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/ritsu/acceptance.py"
TOKENS = {"token-a": "client-a", "token-b": "client-b"}


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ritsu_acceptance", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def app_for(
    tmp_path: Path, name: str, write: WriteAccess | None = None
) -> tuple[object, VaultRepository]:
    repository = VaultRepository(tmp_path / f"{name}.db")
    service = Level0RetrievalService(repository, tmp_path / f"{name}-index.db")
    return build_http_app(
        build_server(service, write=write), vault_health(service)
    ), repository


@pytest.fixture
def reader(tmp_path: Path) -> Iterator[str]:
    app, _ = app_for(tmp_path, "reader")
    yield from _run(app)


@pytest.fixture
def header_writer(tmp_path: Path) -> Iterator[str]:
    repository = VaultRepository(tmp_path / "writer.db")
    access = WriteAccess(
        TrustService(repository), identity_header="X-Ritsu-Client", model="m"
    )
    service = Level0RetrievalService(repository, tmp_path / "writer-index.db")
    app = build_http_app(build_server(service, write=access), vault_health(service))
    yield from _run(app)


@pytest.fixture
def fixed_writer(tmp_path: Path) -> Iterator[str]:
    repository = VaultRepository(tmp_path / "fixed.db")
    access = WriteAccess(
        TrustService(repository),
        AgentContext(actor="ritsu-agent", session="ritsu-agent", model="m"),
    )
    service = Level0RetrievalService(repository, tmp_path / "fixed-index.db")
    app = build_http_app(build_server(service, write=access), vault_health(service))
    yield from _run(app)


def _run(app: object) -> Iterator[str]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    uvi = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")  # type: ignore[arg-type]
    )
    thread = threading.Thread(target=uvi.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not uvi.started and time.time() < deadline:
        time.sleep(0.05)
    assert uvi.started
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        uvi.should_exit = True
        thread.join(timeout=10)


def fake_gateway(module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the script's client with one that adds the header RITSU would set."""

    def client(url: str, token: str) -> Client:
        http = httpx2.AsyncClient(headers={"X-Ritsu-Client": TOKENS[token]})
        return Client(streamable_http_client(url, http_client=http))

    monkeypatch.setattr(module, "client", client)
    monkeypatch.setenv("RITSU_TOKEN_A", "token-a")
    monkeypatch.setenv("RITSU_TOKEN_B", "token-b")


def run_script(module: ModuleType, reader: str, writer: str) -> list[tuple[str, bool]]:
    module.RESULTS.clear()
    anyio.run(module.run, argparse.Namespace(reader_url=reader, writer_url=writer))
    return [(name, ok) for name, ok, _ in module.RESULTS]


def test_with_identity_headers_every_check_passes(
    reader: str, header_writer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_script()
    fake_gateway(module, monkeypatch)

    results = run_script(module, reader, header_writer)

    assert len(results) == 6
    assert all(ok for _, ok in results), results


def test_a_gateway_that_sets_no_identity_is_reported_as_failures(
    reader: str, header_writer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_script()

    def client(url: str, token: str) -> Client:  # no X-Ritsu-Client at all
        http = httpx2.AsyncClient()
        return Client(streamable_http_client(url, http_client=http))

    monkeypatch.setattr(module, "client", client)
    monkeypatch.setenv("RITSU_TOKEN_A", "token-a")
    monkeypatch.setenv("RITSU_TOKEN_B", "token-b")

    results = dict(run_script(module, reader, header_writer))

    assert results["writer: client A can propose through the gateway"] is False


def test_one_fixed_identity_cannot_pass_the_two_actor_checks(
    reader: str, fixed_writer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_script()
    fake_gateway(module, monkeypatch)

    results = dict(run_script(module, reader, fixed_writer))

    # Both clients are the same writer: B's corroboration of A's proposal fails,
    # and A (the author) still cannot verify.
    assert (
        results[
            "writer: B's corroboration of A's proposal counts (two different actors)"
        ]
        is False
    )
    assert results["writer: the author A cannot verify its own proposal"] is True


def test_the_script_refuses_to_run_without_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_script()
    monkeypatch.delenv("RITSU_TOKEN_A", raising=False)
    monkeypatch.delenv("RITSU_TOKEN_B", raising=False)

    with pytest.raises(SystemExit):
        anyio.run(module.run, argparse.Namespace(reader_url="x", writer_url="y"))


def test_the_script_rejects_a_url_that_is_not_http(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    module = load_script()
    monkeypatch.setattr(
        sys,
        "argv",
        ["acceptance.py", "--reader-url", "/tmp/x", "--writer-url", "http://h"],
    )

    with pytest.raises(SystemExit) as exit_info:
        module.main()

    assert exit_info.value.code == 2
    assert "not an http(s) URL" in capsys.readouterr().err


def test_the_test_proposal_goes_into_a_private_namespace_and_is_announced(
    reader: str,
    header_writer: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = load_script()
    fake_gateway(module, monkeypatch)

    run_script(module, reader, header_writer)

    out = capsys.readouterr().out
    first = out.splitlines()[0]
    assert first.startswith("test reference: vault://private/ritsu-acceptance/check-")
    assert first.split(": ", 1)[1] in out.split("--ref ")[1]  # the same ref in the hint


def test_two_runs_in_the_same_second_do_not_collide(
    reader: str, header_writer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_script()
    fake_gateway(module, monkeypatch)
    monkeypatch.setattr(module.time, "time", lambda: 1_800_000_000.0)

    first = run_script(module, reader, header_writer)
    second = run_script(module, reader, header_writer)

    assert all(ok for _, ok in first), first
    assert all(ok for _, ok in second), second  # same clock, still a new proposal


def test_a_denied_verify_tool_is_not_mistaken_for_the_self_verification_rule(
    reader: str, header_writer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_script()
    fake_gateway(module, monkeypatch)
    original = module.call

    async def deny_verify(url: str, token: str, tool: str, args: dict) -> object:  # type: ignore[type-arg]
        if tool == "kasane_verify":
            return SimpleNamespace(
                is_error=True, content=[SimpleNamespace(text="tool denied by gateway")]
            )
        return await original(url, token, tool, args)

    monkeypatch.setattr(module, "call", deny_verify)

    module.RESULTS.clear()
    anyio.run(
        module.run, argparse.Namespace(reader_url=reader, writer_url=header_writer)
    )

    verdict = {name: (ok, detail) for name, ok, detail in module.RESULTS}
    ok, detail = verdict["writer: the author A cannot verify its own proposal"]
    assert ok is False
    assert "tool denied by gateway" in detail and "allow kasane_verify" in detail


def test_direct_mode_plays_the_gateway_and_needs_no_tokens(
    reader: str,
    header_writer: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = load_script()
    monkeypatch.delenv("RITSU_TOKEN_A", raising=False)
    monkeypatch.delenv("RITSU_TOKEN_B", raising=False)

    module.RESULTS.clear()
    anyio.run(
        module.run,
        argparse.Namespace(reader_url=reader, writer_url=header_writer, direct=True),
    )

    assert [ok for _, ok, _ in module.RESULTS] == [True] * 6
    assert "DIRECT mode" in capsys.readouterr().out
