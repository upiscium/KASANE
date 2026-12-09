"""Server-side read scopes (Issue #69): a scoped instance never serves, counts,
indexes or compares knowledge outside its scopes, whatever a request asks."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from mcp import Client
from test_level0_retrieval import draft, request, store
from test_level2 import assess, claim, compose, plan

from kasane import Level0RetrievalService, VaultRepository
from kasane.mcp_server import (
    PROPOSE_TOOL,
    TOOL_NAME,
    WriteAccess,
    build_server,
)
from kasane.mcp_server.__main__ import main as cli_main
from kasane.retrieval import Level1RetrievalService
from kasane.retrieval.fake_llm import ScriptedLLMProvider
from kasane.scopes import ref_in_scopes, selectors_outside
from kasane.trust import AgentContext, TrustService

MINE = "vault://project/kasane/procedures/rotate-password"
EVIL = "vault://project/kasane-evil/rotate-password"
OTHER = "vault://project/other/rotate-password"
SECRET = "vault://private/alice/secret-runbook"
SHARED = "vault://global/rotate-password"
ALL = (MINE, EVIL, OTHER, SECRET, SHARED)
SCOPES = ["project/kasane"]


@pytest.fixture
def repository(tmp_path: Path) -> VaultRepository:
    repo = VaultRepository(tmp_path / "vault.db")
    for ref in ALL:
        store(
            repo,
            draft(
                ref,
                title="Rotate the password",
                body="Rotate the database password with the vault tool.",
            ),
        )
    return repo


def scoped(repository: VaultRepository, tmp_path: Path) -> Level0RetrievalService:
    return Level0RetrievalService(repository, tmp_path / "index.db", read_scopes=SCOPES)


def call(server: Any, name: str, arguments: Any) -> Any:
    async def run() -> Any:
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    return anyio.run(run)


def refs_in(result: Any) -> set[str]:
    return {entry["uri"] for entry in result.structured_content["knowledge_refs"]}


def retrieve(server: Any, **kwargs: Any) -> Any:
    return call(server, TOOL_NAME, request("rotate password", **kwargs))


# -- matching ---------------------------------------------------------------


def test_matching_uses_path_boundaries() -> None:
    assert ref_in_scopes(MINE, SCOPES)
    assert ref_in_scopes("vault://project/kasane/x", SCOPES)
    assert not ref_in_scopes(EVIL, SCOPES)  # prefix lookalike
    assert not ref_in_scopes(SECRET, SCOPES)
    assert ref_in_scopes(SECRET, None)  # no limit configured
    assert selectors_outside(["project/kasane/procedures"], SCOPES) == []
    assert selectors_outside(["project/kasane"], SCOPES) == []
    assert selectors_outside(["project/kasane"], ["project/kasane/procedures"]) == [
        "project/kasane"
    ]  # broader than the allowed scope
    assert selectors_outside(["global"], SCOPES) == ["global"]
    assert selectors_outside(["project/kasane-evil"], SCOPES) == ["project/kasane-evil"]
    assert selectors_outside(["anything"], None) == []


# -- over MCP -----------------------------------------------------------------


@pytest.mark.parametrize(
    "scope",
    [
        ["private/alice"],
        ["global"],
        ["project/other"],
        ["project/kasane-evil"],  # prefix trick
        ["project/kasane", "private/alice"],  # one allowed, one not
        ["project/kasane", "project/kasane-evil"],
    ],
)
def test_a_request_cannot_widen_beyond_the_read_scopes(
    repository: VaultRepository, tmp_path: Path, scope: list[str]
) -> None:
    server = build_server(scoped(repository, tmp_path), read_scopes=SCOPES)

    result = retrieve(server, scope=scope)

    assert result.is_error is True
    text = result.content[0].text
    assert text.startswith("scope refused")
    for ref in ALL:
        assert ref not in text
    assert "kasane" not in text.replace(scope[-1], "")  # configured scopes unnamed


def test_a_selector_broader_than_the_allowed_scope_is_refused(
    repository: VaultRepository, tmp_path: Path
) -> None:
    server = build_server(
        Level0RetrievalService(
            repository,
            tmp_path / "index.db",
            read_scopes=["project/kasane/procedures"],
        ),
        read_scopes=["project/kasane/procedures"],
    )

    result = retrieve(server, scope=["project/kasane"])

    assert result.is_error is True
    assert result.content[0].text.startswith("scope refused")


def test_a_request_inside_the_scopes_is_served(
    repository: VaultRepository, tmp_path: Path
) -> None:
    server = build_server(scoped(repository, tmp_path), read_scopes=SCOPES)

    for scope in (["project/kasane"], ["project/kasane/procedures"]):
        result = retrieve(server, scope=scope)
        assert result.is_error is False
        assert refs_in(result) == {MINE}


def test_an_omitted_scope_means_everything_the_server_serves(
    repository: VaultRepository, tmp_path: Path
) -> None:
    server = build_server(scoped(repository, tmp_path), read_scopes=SCOPES)

    result = retrieve(server)  # the contract default "global" is not served

    assert result.is_error is False
    assert refs_in(result) == {MINE}
    assert not any(
        token in json.dumps(result.structured_content)
        for token in ("alice", "kasane-evil", "other", "global")
    )


def test_the_default_scope_applies_inside_the_read_scopes(
    repository: VaultRepository, tmp_path: Path
) -> None:
    server = build_server(
        scoped(repository, tmp_path),
        default_scope=["project/kasane/procedures"],
        read_scopes=SCOPES,
    )

    assert refs_in(retrieve(server)) == {MINE}


def test_an_unscoped_server_is_unchanged(
    repository: VaultRepository, tmp_path: Path
) -> None:
    level0 = Level0RetrievalService(repository, tmp_path / "index.db")
    server = build_server(level0)

    result = retrieve(server, scope=["private/alice", "global", "project/other"])

    assert refs_in(result) == {SECRET, SHARED, OTHER}


# -- the service enforces on its own -------------------------------------------


def test_the_service_never_reads_outside_its_scopes_even_without_the_mcp_check(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service = scoped(repository, tmp_path)

    result = service.retrieve(
        request("rotate password", scope=["private/alice", "project/other", "global"])
    )

    assert result.capsule is not None
    assert result.capsule["knowledge_refs"] == []
    text = json.dumps(result.capsule)
    for ref in (EVIL, OTHER, SECRET, SHARED):
        assert ref not in text
    # nothing about the unreadable records is counted either
    d = result.diagnostics
    assert d.candidate_count == 1  # only the readable record was ever a candidate


def test_a_scoped_instance_has_its_own_derived_index(
    repository: VaultRepository, tmp_path: Path
) -> None:
    unscoped = Level0RetrievalService(repository)
    scoped_service = Level0RetrievalService(repository, read_scopes=SCOPES)

    assert scoped_service.index.database_path != unscoped.index.database_path
    assert scoped_service.index.database_path.name.startswith("vault.level0-index.")


def test_level1_never_sends_unreadable_records_to_providers(
    repository: VaultRepository, tmp_path: Path
) -> None:
    seen: list[str] = []

    class SpySemantic:
        def generate(
            self, records: Any, query: Any, scope: Any, now: Any, **_: Any
        ) -> Any:
            seen.extend(record.knowledge_ref for record in records)
            return SimpleNamespace(
                candidates=(),
                synchronization=SimpleNamespace(rebuilt=False, watermark="w"),
            )

    class NoRerank:
        provider_id = "test:none"
        model_id = "test:none-v1"

        def rerank(self, query: Any, candidates: Any) -> Any:
            return ()

    level0 = scoped(repository, tmp_path)
    level1 = Level1RetrievalService(
        level0, semantic_service=SpySemantic(), reranker=NoRerank()
    )
    value = request("rotate password", scope=["project/kasane"])
    value["mode"] = "thorough"

    level1.retrieve(value)

    assert seen
    assert set(seen) == {MINE}


def test_level2_never_sends_unreadable_records_to_the_llm(
    repository: VaultRepository, tmp_path: Path
) -> None:
    provider = ScriptedLLMProvider(
        [plan("rotate password"), assess(), compose([claim("rotate the password")])]
    )
    level1 = Level1RetrievalService(
        scoped(repository, tmp_path), llm_provider=provider, level2_policy="always"
    )
    value = request("rotate password", scope=["project/kasane"])
    value["mode"] = "thorough"

    result = level1.retrieve(value)

    assert result.artifact["retrieval"]["level"] == 2
    assert provider.requests
    sent = " ".join(str(item) for item in provider.requests)
    assert "rotate-password" in sent or "Rotate the password" in sent
    for ref in (EVIL, OTHER, SECRET, SHARED):
        assert ref not in sent


def test_a_malformed_scope_is_refused_by_a_scoped_server(
    repository: VaultRepository, tmp_path: Path
) -> None:
    server = build_server(scoped(repository, tmp_path), read_scopes=SCOPES)

    for bad in ("private/alice", ["project/kasane", 7], {"a": 1}):
        value = request("rotate password")
        value["scope"] = bad
        result = call(server, TOOL_NAME, value)
        assert result.is_error is True
        assert result.content[0].text.startswith("scope refused")


# -- intake tools --------------------------------------------------------------


def writer(repository: VaultRepository, tmp_path: Path, **scopes: Any) -> Any:
    trust = TrustService(repository, read_scopes=SCOPES, **scopes)
    agent = AgentContext(actor="opencode", session="s1", model="m1")
    return build_server(
        scoped(repository, tmp_path),
        write=WriteAccess(trust, agent),
        read_scopes=SCOPES,
    )


def proposal(ref: str, **overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": "0.1",
        "knowledge_ref": ref,
        "knowledge_type": "procedure",
        "title": "Rotate the password",
        "body": "Rotate the database password with the vault tool.",
        "tags": [],
        "sources": [{"source_type": "session", "handle": "session:author"}],
    }
    value.update(overrides)
    return value


def test_a_proposal_is_neither_blocked_by_nor_shown_unreadable_knowledge(
    repository: VaultRepository, tmp_path: Path
) -> None:
    server = writer(repository, tmp_path)

    result = call(
        server,
        PROPOSE_TOOL,
        proposal(
            "vault://project/kasane/procedures/other",
            title="Alice private runbook",
            body="Totally different words about quartz and granite.",
        ),
    )

    assert result.is_error is False
    for ref in (EVIL, OTHER, SECRET, SHARED):
        assert ref not in json.dumps(result.structured_content)


def test_a_proposal_outside_the_read_scopes_is_refused(
    repository: VaultRepository, tmp_path: Path
) -> None:
    server = writer(repository, tmp_path)

    for ref in (
        "vault://private/alice/new-note",
        "vault://project/kasane-evil/new-note",
    ):
        result = call(server, PROPOSE_TOOL, proposal(ref))
        assert result.is_error is True
        assert "outside the allowed scopes" in result.content[0].text


def test_a_signal_on_unreadable_knowledge_reveals_nothing(
    repository: VaultRepository, tmp_path: Path
) -> None:
    server = writer(repository, tmp_path)
    present = call(
        server,
        "kasane_corroborate",
        {"knowledge_ref": SECRET},
    )
    absent = call(
        server,
        "kasane_corroborate",
        {"knowledge_ref": "vault://private/alice/does-not-exist"},
    )

    assert present.is_error is absent.is_error is True
    assert present.content[0].text.replace("secret-runbook", "X") == (
        absent.content[0].text.replace("does-not-exist", "X")
    )


# -- command line --------------------------------------------------------------


def serve(vault: Path, *extra: str) -> int:
    with pytest.raises(SystemExit) as raised:
        cli_main(["serve", "--vault", str(vault), *extra])
    return int(raised.value.code or 0)


def test_the_command_line_refuses_unusable_read_scopes(
    repository: VaultRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = tmp_path / "vault.db"

    assert serve(vault, "--read-scope", "Not A Scope") == 2
    assert serve(vault, "--read-scope", "elsewhere/x") == 2
    assert (
        serve(vault, "--read-scope", "project/kasane", "--default-scope", "global") == 2
    )  # a default outside the read scopes
    monkeypatch.setenv("KASANE_READ_SCOPES", " , ")
    assert serve(vault) == 2  # empty must not mean everything
