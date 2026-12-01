"""Streamable HTTP transport, /health and tool annotations (#64)."""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
import uvicorn
from mcp import Client

from kasane.evaluation.level0 import TEST_TOKENIZER_ID, seed_fixture_vault
from kasane.mcp_server import TOOL_NAME, WriteAccess, build_server
from kasane.mcp_server.http import build_http_app, vault_health
from kasane.retrieval.service import Level0RetrievalService
from kasane.trust import AgentContext, TrustPolicyConfig, TrustService
from kasane.vault.repository import VaultRepository

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evaluation/level0/knowledge-fixture.json"
GOLDEN = json.loads((ROOT / "evaluation/level0/golden-queries.json").read_text())
PROFILES = json.loads((ROOT / "evaluation/level0/budget-profiles.json").read_text())


def _request() -> dict[str, Any]:
    query = next(q for q in GOLDEN["queries"] if q["query_id"] == "q01-exact-title")
    request: dict[str, Any] = dict(query["request"])
    request["budget"] = dict(PROFILES["profiles"]["normal"])
    request["tokenizer"] = {"id": TEST_TOKENIZER_ID}
    request.setdefault("min_trust", "T3")
    return request


class Running:
    def __init__(self, url: str, service: Level0RetrievalService) -> None:
        self.url = url
        self.service = service


def _serve(tmp_path: Path, *, write: bool = False) -> Iterator[Running]:
    vault = tmp_path / "vault.db"
    seed_fixture_vault(FIXTURE, vault)
    repository = VaultRepository(vault)
    service = Level0RetrievalService(
        repository, tmp_path / "index.db", token_counters={TEST_TOKENIZER_ID: len}
    )
    access = None
    if write:
        access = WriteAccess(
            TrustService(repository, TrustPolicyConfig()),
            AgentContext(actor="tester", session="s1", model="m1"),
        )
    server = build_server(service, write=access)
    app = build_http_app(server, vault_health(service))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    uvi = uvicorn.Server(config)
    thread = threading.Thread(target=uvi.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not uvi.started and time.time() < deadline:
        time.sleep(0.05)
    assert uvi.started
    try:
        yield Running(f"http://127.0.0.1:{port}", service)
    finally:
        uvi.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def http(tmp_path: Path) -> Iterator[Running]:
    yield from _serve(tmp_path)


@pytest.fixture
def http_write(tmp_path: Path) -> Iterator[Running]:
    yield from _serve(tmp_path, write=True)


def _get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def test_client_can_initialize_list_and_call_over_http(http: Running) -> None:
    async def run() -> Any:
        async with Client(f"{http.url}/mcp") as client:
            tools = await client.list_tools()
            result = await client.call_tool(TOOL_NAME, _request())
            return tools, result

    tools, result = anyio.run(run)

    assert [tool.name for tool in tools.tools] == [TOOL_NAME]
    assert not result.is_error
    assert result.structured_content["schema_version"] == "0.1"
    assert result.structured_content["knowledge_refs"]


def test_two_interleaved_clients_work_without_sessions(http: Running) -> None:
    async def run() -> list[Any]:
        async with (
            Client(f"{http.url}/mcp") as first,
            Client(f"{http.url}/mcp") as second,
        ):
            a = await first.call_tool(TOOL_NAME, _request())
            b = await second.call_tool(TOOL_NAME, _request())
            c = await first.call_tool(TOOL_NAME, _request())
            return [a, b, c]

    results = anyio.run(run)

    assert all(not r.is_error for r in results)
    refs = [[k["uri"] for k in r.structured_content["knowledge_refs"]] for r in results]
    assert refs[0] == refs[1] == refs[2]


def test_health_is_ok_for_a_healthy_vault(http: Running) -> None:
    assert _get(f"{http.url}/health") == (200, "ok")


def test_health_fails_when_the_vault_is_unusable(http: Running, tmp_path: Path) -> None:
    (tmp_path / "vault.db").write_bytes(b"not a sqlite database" * 50)

    status, body = _get(f"{http.url}/health")

    assert status == 503
    assert body == "vault unavailable"


def test_tools_carry_effect_annotations_and_are_byte_stable(
    http_write: Running,
) -> None:
    async def listing() -> str:
        async with Client(f"{http_write.url}/mcp") as client:
            tools = await client.list_tools()
        return json.dumps(
            [t.model_dump(mode="json", by_alias=True) for t in tools.tools],
            sort_keys=False,
        )

    first = anyio.run(listing)
    second = anyio.run(listing)
    tools = json.loads(first)

    assert first == second  # byte-stable across two listings
    assert [t["name"] for t in tools] == [
        "kasane_retrieve",
        "kasane_propose",
        "kasane_corroborate",
        "kasane_verify",
        "kasane_report_outcome",
    ]
    by_name = {t["name"]: t["annotations"] for t in tools}
    assert by_name["kasane_retrieve"] == {
        "title": "Retrieve a Context Capsule",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    for name in [t["name"] for t in tools[1:]]:
        assert by_name[name]["readOnlyHint"] is False
        assert by_name[name]["destructiveHint"] is False
        assert by_name[name]["openWorldHint"] is False


def test_cli_serves_streamable_http(tmp_path: Path) -> None:
    import subprocess
    import sys

    vault = tmp_path / "vault.db"
    seed_fixture_vault(FIXTURE, vault)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "kasane.mcp_server",
            "serve",
            "--vault",
            str(vault),
            "--index",
            str(tmp_path / "index.db"),
            "--transport",
            "streamable-http",
            "--port",
            str(port),
        ],
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.time() + 30
        status = 0
        while time.time() < deadline and process.poll() is None:
            try:
                status, _ = _get(f"http://127.0.0.1:{port}/health")
            except OSError:
                time.sleep(0.2)
                continue
            if status == 200:
                break
        stderr = process.stderr.read() if process.poll() and process.stderr else b""
        assert status == 200, stderr or status

        async def run() -> Any:
            async with Client(f"http://127.0.0.1:{port}/mcp") as client:
                return await client.list_tools()

        assert [t.name for t in anyio.run(run).tools] == [TOOL_NAME]
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_invalid_port_environment_is_a_clean_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kasane.mcp_server.__main__ import main

    monkeypatch.setenv("KASANE_MCP_PORT", "not-a-port")

    with pytest.raises(SystemExit) as exit_info:
        main(["serve", "--vault", "unused.db", "--transport", "streamable-http"])

    assert "KASANE_MCP_PORT" in str(exit_info.value)
