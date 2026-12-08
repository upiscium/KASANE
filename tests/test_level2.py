"""Level 2: capsule assembly and wiring into retrieve() (#84)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from kasane.contracts import validate_contract
from kasane.evaluation.caller_load import load_corpus
from kasane.evaluation.level0 import _store_records
from kasane.retrieval import Level1RetrievalService
from kasane.retrieval.budget import BudgetAccountant
from kasane.retrieval.excerpt import best_window
from kasane.retrieval.fake_embeddings import DeterministicEmbeddingProvider
from kasane.retrieval.fake_llm import ScriptedLLMProvider
from kasane.retrieval.level2 import (
    MISSING_NOTE_CHARS,
    assemble_level2,
    condense_context,
)
from kasane.retrieval.librarian import (
    Assessment,
    Candidate,
    ComposedClaim,
    Composition,
    Conflict,
    LibrarianConfig,
    LibrarianDiagnostics,
    LibrarianResult,
)
from kasane.retrieval.request import parse_retrieval_request
from kasane.retrieval.rerank import DeterministicRerankProvider
from kasane.retrieval.service import Level0RetrievalService
from kasane.vault.repository import VaultRepository

CORPUS = load_corpus(
    Path(__file__).resolve().parents[1] / "evaluation/caller-load/corpus.json"
)
TLS = "vault://global/ops/tls-certificate-rotation"
API = "vault://global/ops/api-key-rotation"
DB = "vault://global/ops/database-credential-rotation"


@pytest.fixture
def repository(tmp_path: Path) -> VaultRepository:
    repo = VaultRepository(tmp_path / "vault.db")
    _store_records(repo, CORPUS["records"])
    return repo


def request(
    query: str = "rotate", mode: str = "thorough", **budget: int
) -> dict[str, Any]:
    return {
        "schema_version": "0.1",
        "query": query,
        "scope": ["global", "project/service-a", "project/service-b"],
        "mode": mode,
        "min_trust": "T3",
        "budget": {
            "max_tokens": 4000,
            "max_bytes": 16000,
            "max_evidence_items": 3,
            **budget,
        },
    }


def plan(query: str = "TLS certificate rotation") -> str:
    return json.dumps({"rewritten_query": query, "sub_queries": []})


def assess(sufficient: bool = True, conflicts: Any = (), missing: Any = ()) -> str:
    return json.dumps(
        {
            "sufficient": sufficient,
            "conflicts": list(conflicts),
            "missing": list(missing),
        }
    )


def compose(
    claims: Any = (), context: str = "Rotate TLS certificates every 90 days."
) -> str:
    return json.dumps({"context": context, "claims": list(claims)})


def claim(
    statement: str, ids: Any = ("e1",), kind: str = "critical_fact"
) -> dict[str, Any]:
    return {"kind": kind, "statement": statement, "evidence_ids": list(ids)}


def thorough(
    repository: VaultRepository, tmp_path: Path, script: list[Any] | None
) -> tuple[Level1RetrievalService, ScriptedLLMProvider | None]:
    provider = None if script is None else ScriptedLLMProvider(script)
    return (
        Level1RetrievalService(
            repository,
            llm_provider=provider,
            librarian_config=LibrarianConfig(),
        ),
        provider,
    )


def auto(
    repository: VaultRepository, tmp_path: Path, script: list[Any]
) -> tuple[Level1RetrievalService, ScriptedLLMProvider]:
    provider = ScriptedLLMProvider(script)
    return (
        Level1RetrievalService(
            repository,
            semantic_index_path=tmp_path / "semantic.db",
            embedding_provider=DeterministicEmbeddingProvider(),
            rerank_provider=DeterministicRerankProvider(),
            llm_provider=provider,
        ),
        provider,
    )


def test_thorough_without_level1_runs_level2_with_path_0_2(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [
        plan(),
        assess(),
        compose([claim("TLS certificates rotate every 90 days", ["e1"])]),
    ]
    service, provider = thorough(repository, tmp_path, script)

    result = service.retrieve(request())

    capsule = result.artifact
    validate_contract("context-capsule.schema.json", capsule)
    assert (capsule["retrieval"]["level"], capsule["retrieval"]["path"]) == (2, [0, 2])
    assert capsule["retrieval"]["mode"] == "thorough"
    # The context only repeated the claim, so the capsule leaves it out (#117).
    assert capsule["context"] == ""
    (fact,) = capsule["critical_facts"]
    assert fact["id"] == "l2-1" and fact["evidence_refs"] == ["evidence-1"]
    assert capsule["knowledge_refs"][0]["uri"] == TLS
    assert len(provider.requests) == 3 if provider else False
    d = result.diagnostics
    assert (d.level, d.path, d.llm_call_count, d.librarian_rounds) == (2, (0, 2), 3, 1)


def test_auto_with_level1_reaches_level2_with_path_0_1_2(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [plan(), assess(), compose([claim("rotate every 90 days")])]
    service, _ = auto(repository, tmp_path, script)

    result = service.retrieve(request(mode="auto", max_evidence_items=1))

    validate_contract("context-capsule.schema.json", result.artifact)
    retrieval = result.artifact["retrieval"]
    assert (retrieval["mode"], retrieval["level"], retrieval["path"]) == (
        "auto",
        2,
        [0, 1, 2],
    )


def test_auto_does_not_call_the_model_when_level0_is_sufficient(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, provider = auto(repository, tmp_path, [plan()])

    result = service.retrieve(request("retry failed requests", mode="auto"))

    assert result.artifact["retrieval"]["level"] == 0
    assert provider.requests == []


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        (["not json"], "level2_invalid_output"),
        ([RuntimeError("HTTP 500")], "level2_provider_failure"),
        ([TimeoutError("slow")], "level2_deadline"),
        ([plan("zzqq nothing matches")], "level2_no_candidates"),
        ([plan(), assess(), "not json"], "level2_invalid_output"),
    ],
)
def test_every_fallback_returns_the_lower_level_unchanged(
    repository: VaultRepository, tmp_path: Path, script: list[Any], reason: str
) -> None:
    service, _ = thorough(repository, tmp_path, script)
    plain = Level0RetrievalService(repository).retrieve(request())

    result = service.retrieve(request())

    assert result.artifact["retrieval"]["level"] == 0
    assert result.artifact["retrieval"]["path"] == [0]
    assert result.artifact["knowledge_refs"] == plain.artifact["knowledge_refs"]
    assert result.diagnostics.fallback_reason == reason


def test_a_level2_fallback_after_level1_keeps_the_level1_capsule(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, _ = auto(repository, tmp_path, ["not json"])

    result = service.retrieve(request(mode="auto", max_evidence_items=1))

    assert (
        result.artifact["retrieval"]["level"],
        result.artifact["retrieval"]["path"],
    ) == (1, [0, 1])
    assert result.diagnostics.fallback_reason == "level2_invalid_output"


def test_without_an_llm_provider_level2_is_never_attempted(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, _ = thorough(repository, tmp_path, None)

    result = service.retrieve(request())

    assert result.artifact["retrieval"]["level"] == 0
    assert result.diagnostics.fallback_reason == "level1_provider_unavailable"


def test_auto_without_level1_does_not_enter_level2(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, provider = thorough(repository, tmp_path, [plan()])

    result = service.retrieve(request(mode="auto"))

    assert result.artifact["retrieval"]["level"] == 0
    assert result.diagnostics.fallback_reason == "level1_provider_unavailable"
    assert provider is not None and provider.requests == []


def test_a_budget_that_cannot_hold_level2_falls_back(
    repository: VaultRepository, tmp_path: Path
) -> None:
    long_context = "x" * 1500
    script = [plan(), assess(), compose([claim("kept")], context=long_context)]
    service, _ = thorough(repository, tmp_path, script)

    result = service.retrieve(request(max_tokens=400, max_bytes=1500))

    assert result.artifact["retrieval"]["level"] == 0
    assert result.diagnostics.fallback_reason == "level2_budget"


def test_dropped_claims_become_insufficient_evidence_and_degrade(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [
        plan(),
        assess(),
        compose([claim("kept", ["e1"]), claim("uncited", ["e9"])]),
    ]
    service, _ = thorough(repository, tmp_path, script)

    result = service.retrieve(request())

    capsule = result.artifact
    validate_contract("context-capsule.schema.json", capsule)
    assert capsule["status"] == "degraded"
    assert [c["statement"] for c in capsule["critical_facts"]] == ["kept"]
    item = next(u for u in capsule["unresolved"] if u["id"] == "l2-claims")
    assert (
        item["kind"] == "insufficient_evidence"
        and "1 model-written claim" in item["question"]
    )
    assert result.diagnostics.claims_dropped == 1


# -- assembly unit tests ------------------------------------------------------
def lib_result(
    records: list[Any],
    claims: list[ComposedClaim],
    *,
    assessment: Assessment | None = None,
    dropped: int = 0,
) -> LibrarianResult:
    cands = tuple(
        Candidate(r.knowledge_ref, str(r.revision), r.title, r.body[:80])
        for r in records
    )
    return LibrarianResult(
        cands,
        None,
        assessment or Assessment(True, (), ()),
        LibrarianDiagnostics(llm_calls=3, rounds=1),
        Composition("Synthesis.", tuple(claims), dropped),
    )


def assemble(
    repository: VaultRepository,
    refs: list[str],
    result_claims: list[ComposedClaim],
    *,
    assessment: Assessment | None = None,
    dropped: int = 0,
    **budget: Any,
) -> tuple[dict[str, Any] | None, int]:
    level0 = Level0RetrievalService(repository)
    req = parse_retrieval_request(request(**budget))
    records = [repository.get_knowledge(r) for r in refs]
    result = lib_result(records, result_claims, assessment=assessment, dropped=dropped)
    capsule, _, selected = assemble_level2(
        level0, req, records, result, (0, 2), BudgetAccountant(req, {})
    )
    return capsule, selected


def test_conflicts_are_reported_with_both_evidence_refs_and_never_resolved(
    repository: VaultRepository,
) -> None:
    a, b = "vault://project/service-a/cache-ttl", "vault://project/service-b/cache-ttl"
    assessment = Assessment(False, (Conflict((a, b), "300 vs 60 seconds"),), ())

    capsule, _ = assemble(repository, [a, b], [], assessment=assessment)

    assert capsule is not None
    validate_contract("context-capsule.schema.json", capsule)
    (item,) = [u for u in capsule["unresolved"] if u["kind"] == "conflicting_evidence"]
    assert item["evidence_refs"] == ["evidence-1", "evidence-2"]
    assert "300 vs 60" in item["question"]
    assert capsule["retrieval"]["terminal_reason"] == "conflict"
    # All evidence was delivered: a reported conflict does not degrade the capsule.
    assert capsule["status"] == "complete"


def test_a_conflict_is_hidden_when_one_side_is_cut_by_the_evidence_cap(
    repository: VaultRepository,
) -> None:
    a, b = "vault://project/service-a/cache-ttl", "vault://project/service-b/cache-ttl"
    assessment = Assessment(True, (Conflict((a, b), "x"),), ())

    capsule, selected = assemble(
        repository, [a, b], [], assessment=assessment, max_evidence_items=1
    )

    assert capsule is not None and selected == 1
    assert not [u for u in capsule["unresolved"] if u["kind"] == "conflicting_evidence"]
    hidden = next(u for u in capsule["unresolved"] if u["id"] == "l2-conflict-hidden")
    assert "1 conflict(s)" in hidden["question"]
    assert capsule["status"] == "degraded"


def test_missing_information_is_reported_and_marks_the_reason(
    repository: VaultRepository,
) -> None:
    assessment = Assessment(False, (), ("rotation of ssh keys",))

    capsule, _ = assemble(repository, [TLS], [], assessment=assessment)

    assert capsule is not None
    item = next(u for u in capsule["unresolved"] if u["id"] == "missing")
    assert "rotation of ssh keys" in item["question"]
    assert item["kind"] == "insufficient_evidence"
    assert capsule["retrieval"]["terminal_reason"] == "insufficient_evidence"


def test_claims_keep_only_citations_that_survive_the_evidence_cap(
    repository: VaultRepository,
) -> None:
    claims = [
        ComposedClaim("critical_fact", "both", ("e1", "e2")),
        ComposedClaim("pitfall", "second only", ("e2",)),
    ]

    capsule, selected = assemble(repository, [TLS, API], claims, max_evidence_items=1)

    assert capsule is not None and selected == 1
    validate_contract("context-capsule.schema.json", capsule)
    (kept,) = capsule["critical_facts"]
    assert kept["evidence_refs"] == ["evidence-1"]  # e2 was cut
    assert capsule["pitfalls"] == [] or all(
        c["id"].startswith(("pitfall-", "l2-")) for c in capsule["pitfalls"]
    )
    assert not any(c["statement"] == "second only" for c in capsule["pitfalls"])


def test_claims_are_dropped_in_rank_order_when_the_budget_is_tight(
    repository: VaultRepository,
) -> None:
    claims = [
        ComposedClaim("critical_fact", f"claim {i} " + "w" * 200, ("e1",))
        for i in range(8)
    ]
    roomy, _ = assemble(repository, [TLS], claims)
    tight, _ = assemble(repository, [TLS], claims, max_tokens=1200, max_bytes=2600)

    assert roomy is not None and tight is not None
    assert len(roomy["critical_facts"]) == 8
    kept = [c["statement"].split()[1] for c in tight["critical_facts"]]
    assert 0 < len(kept) < 8 and kept == [str(i) for i in range(len(kept))]
    assert tight["status"] == "degraded"
    assert any("did not fit the budget" in u["question"] for u in tight["unresolved"])
    validate_contract("context-capsule.schema.json", tight)


def test_assembly_needs_a_composition_and_an_assessment(
    repository: VaultRepository,
) -> None:
    level0 = Level0RetrievalService(repository)
    req = parse_retrieval_request(request())
    empty = LibrarianResult((), None, None, LibrarianDiagnostics())

    assert assemble_level2(
        level0, req, [], empty, (0, 2), BudgetAccountant(req, {})
    ) == (
        None,
        None,
        0,
    )


# -- MCP wiring ---------------------------------------------------------------
def test_backend_is_level0_unless_an_llm_endpoint_is_configured(
    repository: VaultRepository, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from kasane.mcp_server.__main__ import _retrieval_backend

    parser = argparse.ArgumentParser()
    level0 = Level0RetrievalService(repository)

    assert _retrieval_backend(parser, level0, {}) is level0
    assert capsys.readouterr().err == ""

    configured = _retrieval_backend(
        parser,
        level0,
        {"KASANE_LLM_BASE_URL": "http://llm.internal:8080/v1", "KASANE_LLM_MODEL": "m"},
    )

    assert isinstance(configured, Level1RetrievalService)
    assert configured.level0 is level0
    notice = capsys.readouterr().err
    assert (
        "openai-compatible:llm.internal:8080" in notice
        and "private knowledge" in notice
    )
    with pytest.raises(SystemExit) as exit_info:
        _retrieval_backend(parser, level0, {"KASANE_LLM_BASE_URL": "http://h/v1"})
    assert exit_info.value.code == 2


def test_level2_is_reachable_through_the_mcp_tool(
    repository: VaultRepository, tmp_path: Path
) -> None:
    import anyio
    from mcp import Client

    from kasane.mcp_server import TOOL_NAME, build_server

    service, _ = thorough(
        repository,
        tmp_path,
        [plan(), assess(), compose([claim("rotate every 90 days")])],
    )

    async def run() -> Any:
        async with Client(build_server(service)) as client:
            return await client.call_tool(TOOL_NAME, request())

    result = anyio.run(run)

    assert not result.is_error
    retrieval = result.structured_content["retrieval"]
    assert (retrieval["level"], retrieval["path"]) == (2, [0, 2])


def test_a_fallback_after_model_calls_keeps_the_call_counts(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, _ = thorough(repository, tmp_path, [plan(), assess(), "not json"])

    result = service.retrieve(request())

    assert result.diagnostics.fallback_reason == "level2_invalid_output"
    assert result.diagnostics.llm_call_count == 3
    assert result.artifact["retrieval"]["level"] == 0


def test_the_always_policy_runs_level2_even_when_level0_is_complete(
    repository: VaultRepository,
) -> None:
    provider = ScriptedLLMProvider(
        [plan("retry policy"), assess(), compose([claim("retry at most 3 times")])]
    )
    needed = Level1RetrievalService(
        repository, llm_provider=ScriptedLLMProvider([plan()])
    )
    always = Level1RetrievalService(
        repository, llm_provider=provider, level2_policy="always"
    )

    quiet = needed.retrieve(request("retry failed requests"))
    forced = always.retrieve(request("retry failed requests"))

    assert quiet.artifact["retrieval"]["level"] == 0  # complete: no Level 2
    assert forced.artifact["retrieval"]["level"] == 2
    assert len(provider.requests) == 3
    with pytest.raises(ValueError):
        Level1RetrievalService(repository, level2_policy="sometimes")


def test_the_always_policy_does_not_apply_to_auto(
    repository: VaultRepository, tmp_path: Path
) -> None:
    provider = ScriptedLLMProvider([plan()])
    service = Level1RetrievalService(
        repository,
        semantic_index_path=tmp_path / "semantic.db",
        embedding_provider=DeterministicEmbeddingProvider(),
        rerank_provider=DeterministicRerankProvider(),
        llm_provider=provider,
        level2_policy="always",
    )

    result = service.retrieve(request("retry failed requests", mode="auto"))

    assert result.artifact["retrieval"]["level"] == 0 and provider.requests == []


def test_cited_evidence_is_shown_first_and_uncited_candidates_are_not_a_degradation(
    repository: VaultRepository,
) -> None:
    claims = [ComposedClaim("critical_fact", "db rotates every 60 days", ("e3",))]

    capsule, selected = assemble(
        repository, [TLS, API, DB], claims, max_evidence_items=1
    )

    assert capsule is not None and selected == 1
    validate_contract("context-capsule.schema.json", capsule)
    assert [k["uri"] for k in capsule["knowledge_refs"]] == [DB]
    (fact,) = capsule["critical_facts"]
    assert fact["evidence_refs"] == ["evidence-1"]  # relabelled to the new position
    assert capsule["status"] == "complete"
    assert not capsule["unresolved"]
    assert capsule["retrieval"]["terminal_reason"] == "sufficient"


def test_cutting_cited_evidence_still_marks_the_capsule_degraded(
    repository: VaultRepository,
) -> None:
    claims = [
        ComposedClaim("critical_fact", "tls", ("e1",)),
        ComposedClaim("critical_fact", "api", ("e2",)),
    ]

    capsule, selected = assemble(repository, [TLS, API], claims, max_evidence_items=1)

    assert capsule is not None and selected == 1
    assert capsule["status"] == "degraded"
    assert capsule["retrieval"]["terminal_reason"] == "budget_limited"
    assert any(u["id"] == "l2-claims" for u in capsule["unresolved"])


def test_claims_dropped_counts_every_claim_that_did_not_reach_the_capsule(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [
        plan(),
        assess(),
        compose([claim("kept", ["e1"]), claim("uncited", ["e9"])]),
    ]
    service, _ = thorough(repository, tmp_path, script)

    result = service.retrieve(request())

    assert result.diagnostics.claims_dropped == 1  # the uncited one only

    script2 = [
        plan("rotation"),
        assess(),
        compose(
            [claim("first", ["e1"]), claim("second", ["e2"]), claim("bad", ["e9"])]
        ),
    ]
    service2, _ = thorough(repository, tmp_path, script2)
    cut = service2.retrieve(request(max_evidence_items=1))

    assert cut.diagnostics.claims_dropped == 2  # invalid + cut with its evidence


def test_internal_failure_after_the_model_was_called_keeps_the_counts(
    repository: VaultRepository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kasane.retrieval.service as service_module

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise KeyError("diverged index")

    monkeypatch.setattr(service_module, "assemble_level2", boom)
    service, _ = thorough(
        repository, tmp_path, [plan(), assess(), compose([claim("x")])]
    )

    result = service.retrieve(request())

    assert result.diagnostics.fallback_reason == "level2_internal_failure"
    assert result.diagnostics.llm_call_count == 3
    assert result.artifact["retrieval"]["level"] == 0


def test_drift_flagged_claims_are_counted_in_the_diagnostics(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [
        plan(),
        assess(),
        compose(
            [
                claim("Rotate every 7 days", ["e1"]),
                claim("Rotate every 90 days", ["e1"]),
            ]
        ),
    ]
    service, _ = thorough(repository, tmp_path, script)

    result = service.retrieve(request())

    assert result.diagnostics.claims_drift_flagged == 1  # "7" is not in the excerpt


def test_a_composition_without_valid_claims_falls_back(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, _ = thorough(
        repository, tmp_path, [plan(), assess(), compose([claim("uncited", ["e9"])])]
    )

    result = service.retrieve(request())

    assert result.artifact["retrieval"]["level"] == 0
    assert result.diagnostics.fallback_reason == "level2_no_valid_claims"
    assert result.diagnostics.llm_call_count == 3


def test_level2_does_not_turn_a_no_match_into_a_match(
    repository: VaultRepository, tmp_path: Path
) -> None:
    # Level 0 finds nothing for the query; the model rewrites it into something
    # that hits unrelated records, but judges the evidence insufficient.
    script = [plan("rotation"), assess(False), compose([claim("rotate every 90 days")])]
    service, _ = thorough(repository, tmp_path, script)

    result = service.retrieve(request("quantum zebra nebula"))

    capsule = result.artifact
    assert capsule["status"] == "failed" and capsule["knowledge_refs"] == []
    assert capsule["retrieval"]["level"] == 0
    assert result.diagnostics.fallback_reason == "level2_insufficient"


def test_a_rewritten_query_may_rescue_a_no_match_when_the_evidence_is_sufficient(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [plan("rotation"), assess(True), compose([claim("rotate every 90 days")])]
    service, _ = thorough(repository, tmp_path, script)

    result = service.retrieve(request("quantum zebra nebula"))

    assert result.artifact["retrieval"]["level"] == 2
    assert result.diagnostics.fallback_reason is None


def test_the_validation_rule_that_rejected_a_reply_is_reported_without_model_text(
    repository: VaultRepository, tmp_path: Path
) -> None:
    bad = json.dumps({"rewritten_query": "", "sub_queries": []})
    service, _ = thorough(repository, tmp_path, [bad])

    result = service.retrieve(request())

    detail = result.diagnostics.fallback_detail
    assert result.diagnostics.fallback_reason == "level2_invalid_output"
    assert detail is not None and "rewritten_query" in detail


def test_level2_settings_come_from_the_environment_with_the_approved_defaults() -> None:
    import argparse

    from kasane.mcp_server.__main__ import _librarian_config

    parser = argparse.ArgumentParser()

    default = _librarian_config(parser, {})
    custom = _librarian_config(
        parser,
        {"KASANE_LEVEL2_PLAN_USES_TASK": "0", "KASANE_LEVEL2_EXCERPT_CHARS": "1500"},
    )

    assert (default.plan_uses_task, default.excerpt_chars) == (True, 512)
    assert (custom.plan_uses_task, custom.excerpt_chars) == (False, 1500)
    for bad in (
        {"KASANE_LEVEL2_EXCERPT_CHARS": "50"},
        {"KASANE_LEVEL2_EXCERPT_CHARS": "x"},
    ):
        with pytest.raises(SystemExit) as exit_info:
            _librarian_config(parser, bad)
        assert exit_info.value.code == 2


def test_the_backend_passes_the_level2_settings_to_the_service(
    repository: VaultRepository,
) -> None:
    import argparse

    from kasane.mcp_server.__main__ import _retrieval_backend

    backend = _retrieval_backend(
        argparse.ArgumentParser(),
        Level0RetrievalService(repository),
        {
            "KASANE_LLM_BASE_URL": "http://llm.internal:8080/v1",
            "KASANE_LLM_MODEL": "m",
            "KASANE_LEVEL2_PLAN_USES_TASK": "0",
        },
    )

    assert isinstance(backend, Level1RetrievalService)
    assert backend.librarian_config.plan_uses_task is False


# -- run log ------------------------------------------------------------------
def logged(
    repository: VaultRepository, tmp_path: Path, script: list[Any]
) -> tuple[Level1RetrievalService, ScriptedLLMProvider, Any]:
    from kasane.retrieval.librarian_log import LibrarianLog

    provider = ScriptedLLMProvider(script)
    log = LibrarianLog(tmp_path / "run-log.jsonl")
    service = Level1RetrievalService(
        repository, llm_provider=provider, librarian_log=log
    )
    return service, provider, log


def test_a_successful_level2_run_appends_exactly_one_chained_record(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, _, log = logged(
        repository,
        tmp_path,
        [plan(), assess(), compose([claim("rotate every 90 days", ["e1"])])],
    )

    result = service.retrieve(request())

    (record,) = log.records()
    assert record["kind"] == "run" and record["prev"] == "0" * 64
    assert result.diagnostics.librarian_run_id == record["run_id"]
    assert result.diagnostics.run_log_error is None
    assert record["outcome"]["result"] == "level2"
    assert (record["outcome"]["level"], record["outcome"]["path"]) == (2, [0, 2])
    assert record["llm"]["calls"] == 3
    assert record["rounds"][0]["queries"] == ["TLS certificate rotation"]
    refs = [c["ref"] for c in record["rounds"][0]["new_candidates"]]
    assert TLS in refs and all(
        len(c["excerpt_sha256"]) == 64 for c in record["rounds"][0]["new_candidates"]
    )
    (claim_record,) = record["composition"]["claims"]
    assert claim_record["statement"] == "rotate every 90 days"
    assert claim_record["evidence"][0]["ref"] == refs[0] and claim_record["drift"] == []
    assert log.verify().ok
    text = json.dumps(record)
    body = CORPUS["records"][0]["body"]
    assert (
        body not in text
        and "Rotate internal TLS certificates every 90 days." not in text
    )


def test_every_run_appends_one_more_record_to_the_same_chain(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [
        plan(),
        assess(),
        compose([claim("a")]),
        plan(),
        assess(),
        compose([claim("b")]),
    ]
    service, _, log = logged(repository, tmp_path, script)

    service.retrieve(request())
    service.retrieve(request())

    first, second = log.records()
    assert second["prev"] == first["digest"] and second["seq"] == 2
    assert first["run_id"] != second["run_id"]
    assert log.verify().ok


def test_a_fallback_after_the_model_was_called_is_recorded_too(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, _, log = logged(repository, tmp_path, [plan(), assess(), "not json"])

    result = service.retrieve(request())

    (record,) = log.records()
    assert record["outcome"]["result"] == "fallback"
    assert record["outcome"]["fallback_reason"] == "level2_invalid_output"
    assert record["outcome"]["fallback_detail"]
    assert (record["outcome"]["level"], record["outcome"]["path"]) == (0, [0])
    assert record["llm"]["calls"] == 3 and record["composition"] is None
    assert result.artifact["retrieval"]["level"] == 0
    assert result.diagnostics.librarian_run_id == record["run_id"]


def test_dropped_claims_are_recorded(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [
        plan(),
        assess(),
        compose([claim("kept", ["e1"]), claim("uncited", ["e9"])]),
    ]
    service, _, log = logged(repository, tmp_path, script)

    service.retrieve(request())

    (record,) = log.records()
    assert record["composition"]["dropped_claims"] == 1
    assert record["outcome"]["claims_lost"] == 1


def test_nothing_is_logged_when_the_model_was_never_called(
    repository: VaultRepository, tmp_path: Path
) -> None:
    from kasane.retrieval.librarian_log import LibrarianLog

    log = LibrarianLog(tmp_path / "run-log.jsonl")
    needed = Level1RetrievalService(
        repository, llm_provider=ScriptedLLMProvider([plan()]), librarian_log=log
    )
    unavailable = Level1RetrievalService(
        repository, llm_provider=None, librarian_log=log
    )

    needed.retrieve(request("retry failed requests"))  # complete: no Level 2
    unavailable.retrieve(request())  # no provider

    assert log.records() == []


def test_a_provider_failure_on_the_first_call_is_still_one_record(
    repository: VaultRepository, tmp_path: Path
) -> None:
    service, _, log = logged(repository, tmp_path, [RuntimeError("HTTP 500")])

    service.retrieve(request())

    (record,) = log.records()
    assert record["outcome"]["fallback_reason"] == "level2_provider_failure"
    assert "RuntimeError" in record["outcome"]["fallback_detail"]


def test_a_failing_log_never_changes_the_capsule(
    repository: VaultRepository, tmp_path: Path
) -> None:
    from kasane.retrieval.librarian_log import LibrarianLog

    blocker = tmp_path / "blocker"
    blocker.write_text("a file where a directory is needed")
    provider = ScriptedLLMProvider([plan(), assess(), compose([claim("rotate")])])
    service = Level1RetrievalService(
        repository,
        llm_provider=provider,
        librarian_log=LibrarianLog(blocker / "run-log.jsonl"),
    )

    result = service.retrieve(request())

    assert result.artifact["retrieval"]["level"] == 2  # the capsule is unaffected
    assert result.diagnostics.librarian_run_id is None
    assert result.diagnostics.run_log_error is not None
    assert not result.diagnostics.run_log_error.startswith("None")


def test_the_mcp_backend_logs_beside_the_vault_or_where_the_environment_says(
    repository: VaultRepository, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from kasane.mcp_server.__main__ import _retrieval_backend

    env = {
        "KASANE_LLM_BASE_URL": "http://llm.internal:8080/v1",
        "KASANE_LLM_MODEL": "m",
    }
    level0 = Level0RetrievalService(repository)

    default = _retrieval_backend(argparse.ArgumentParser(), level0, env)
    custom = _retrieval_backend(
        argparse.ArgumentParser(),
        level0,
        {**env, "KASANE_LIBRARIAN_LOG": str(tmp_path / "elsewhere.jsonl")},
    )

    assert isinstance(default, Level1RetrievalService)
    assert isinstance(custom, Level1RetrievalService)
    assert default.librarian_log is not None and custom.librarian_log is not None
    assert default.librarian_log.path == repository.database_path.with_suffix(
        ".librarian-log.jsonl"
    )
    assert custom.librarian_log.path == tmp_path / "elsewhere.jsonl"
    assert "librarian-log" in capsys.readouterr().err


# -- byte ceiling (#92) --------------------------------------------------------
def _assemble_with_ceiling(
    repository: VaultRepository,
    ceiling: int | None,
    claims: tuple[tuple[str, ...], ...] = (("e1",),),
) -> tuple[dict[str, Any] | None, int, int]:
    level0 = Level0RetrievalService(repository)
    req = parse_retrieval_request(request())
    refs = [r["knowledge_ref"] for r in CORPUS["records"][:3]]
    records = [repository.get_knowledge(r) for r in refs]
    result = lib_result(
        records,
        [ComposedClaim("critical_fact", "kept", ids) for ids in claims],
    )
    capsule, measurement, selected = assemble_level2(
        level0, req, records, result, (0, 2), BudgetAccountant(req, {}), ceiling
    )
    return capsule, selected, measurement.serialized_bytes if measurement else 0


def test_without_a_ceiling_all_candidates_are_shown(
    repository: VaultRepository,
) -> None:
    capsule, selected, _ = _assemble_with_ceiling(repository, None)

    assert capsule is not None and selected == 3


def test_a_ceiling_trims_uncited_evidence_from_the_end(
    repository: VaultRepository,
) -> None:
    _, _, size = _assemble_with_ceiling(repository, None)

    capsule, selected, trimmed = _assemble_with_ceiling(repository, size - 1)

    assert capsule is not None and selected < 3 and trimmed <= size - 1
    assert capsule["status"] == "complete"  # trimming padding is not degradation
    assert [c["statement"] for c in capsule["critical_facts"]] == ["kept"]
    validate_contract("context-capsule.schema.json", capsule)


def test_a_ceiling_never_removes_cited_evidence_or_claims(
    repository: VaultRepository,
) -> None:
    capsule, selected, _ = _assemble_with_ceiling(repository, 1)  # unreachable

    assert capsule is not None and selected == 1
    assert [c["statement"] for c in capsule["critical_facts"]] == ["kept"]
    assert capsule["status"] == "complete"


def test_a_ceiling_keeps_every_cited_evidence_item(
    repository: VaultRepository,
) -> None:
    capsule, selected, _ = _assemble_with_ceiling(
        repository, 1, claims=(("e1",), ("e3",))
    )

    assert capsule is not None and selected == 2  # e1 and e3 stay, e2 is padding
    assert len(capsule["critical_facts"]) == 2
    refs = {k["id"] for k in capsule["knowledge_refs"]}
    for fact in capsule["critical_facts"]:
        assert set(fact["knowledge_refs"]) <= refs
    validate_contract("context-capsule.schema.json", capsule)


def test_the_librarian_sees_the_window_that_answers_not_the_first_hit(
    tmp_path: Path,
) -> None:
    filler = "Background paragraph about layout and hosts. " * 30
    answer = "The gateway returns 409 embedding_space_mismatch for a wrong space id."
    records = [
        {
            "knowledge_ref": "vault://global/ops/gateway-notes",
            "knowledge_type": "guidance",
            "title": "Gateway notes",
            "body": "The gateway lists spaces first. " + filler + answer + filler,
            "tags": [],
            "status": "canonical",
        }
    ]
    repository = VaultRepository(tmp_path / "vault.db")
    _store_records(repository, records)
    service = Level1RetrievalService(repository)
    stored = repository.list_knowledge()
    service.level0.index.synchronize(stored)

    retrieve = service._lexical_retriever({r.knowledge_ref: r for r in stored})
    (candidate,) = retrieve("error for a wrong space id")

    assert "409 embedding_space_mismatch" in candidate.excerpt
    assert len(candidate.excerpt) <= service.librarian_config.excerpt_chars


def test_the_capsule_evidence_is_the_text_the_librarian_was_shown(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [plan(), assess(), compose([claim("rotate every 90 days", ["e1"])])]
    service, _ = thorough(repository, tmp_path, script)

    result = service.retrieve(request())

    capsule = result.artifact
    assert capsule["retrieval"]["level"] == 2
    record = repository.get_knowledge(
        next(k["uri"] for k in capsule["knowledge_refs"] if k["id"] == "knowledge-1")
    )
    shown = best_window(record.body, record.title, "TLS certificate rotation", 512)
    assert capsule["evidence"][0]["excerpt"] == shown


def test_a_longer_model_window_never_breaks_the_capsule_excerpt_bound(
    repository: VaultRepository, tmp_path: Path
) -> None:
    from kasane.retrieval.librarian import LibrarianConfig

    provider = ScriptedLLMProvider(
        [plan(), assess(), compose([claim("rotate every 90 days", ["e1"])])]
    )
    service = Level1RetrievalService(
        repository,
        llm_provider=provider,
        librarian_config=LibrarianConfig(excerpt_chars=1500),
        level2_policy="always",
    )

    result = service.retrieve(request())

    capsule = result.artifact
    validate_contract("context-capsule.schema.json", capsule)
    assert all(len(e["excerpt"]) <= 512 for e in capsule["evidence"])


def test_with_a_long_window_the_capsule_keeps_the_supporting_sentence(
    tmp_path: Path,
) -> None:
    from kasane.retrieval.librarian import LibrarianConfig

    filler = "Background paragraph about layout and hosts. " * 25
    answer = "The gateway returns 409 embedding_space_mismatch for a wrong space id."
    records = [
        {
            "knowledge_ref": "vault://global/ops/gateway-notes",
            "knowledge_type": "guidance",
            "title": "Gateway notes",
            "body": filler + answer + " End.",  # the whole record fits the window
            "tags": [],
            "status": "canonical",
        }
    ]
    repository = VaultRepository(tmp_path / "vault.db")
    _store_records(repository, records)
    provider = ScriptedLLMProvider(
        [
            plan("error for a wrong space id"),
            assess(),
            compose([claim("a wrong space id gives 409 embedding_space_mismatch")]),
        ]
    )
    service = Level1RetrievalService(
        repository,
        llm_provider=provider,
        librarian_config=LibrarianConfig(excerpt_chars=1500),
        level2_policy="always",
    )

    result = service.retrieve(request("error for a wrong space id"))

    capsule = result.artifact
    assert capsule["retrieval"]["level"] == 2
    validate_contract("context-capsule.schema.json", capsule)
    assert "409 embedding_space_mismatch" in capsule["evidence"][0]["excerpt"]
    assert len(capsule["evidence"][0]["excerpt"]) <= 512


# -- evidence by reference (#106) ----------------------------------------------
def referenced(**kw: Any) -> dict[str, Any]:
    return {**request(**kw), "evidence_detail": "reference"}


def test_a_reference_capsule_omits_the_excerpts_of_cited_evidence_only(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [plan(), assess(), compose([claim("rotate every 90 days", ["e1"])])]
    service, _ = thorough(repository, tmp_path, script)

    result = service.retrieve(referenced())

    capsule = result.artifact
    validate_contract("context-capsule.schema.json", capsule)
    assert capsule["retrieval"]["level"] == 2
    by_id = {e["id"]: e for e in capsule["evidence"]}
    assert "excerpt" not in by_id["evidence-1"]  # cited by the claim
    assert by_id["evidence-1"]["knowledge_ref"] == "knowledge-1"
    assert by_id["evidence-1"]["provenance"]["handle"]
    others = [e for e in capsule["evidence"] if e["id"] != "evidence-1"]
    assert others and all("excerpt" in e for e in others)  # uncited keep theirs
    # the claim still points at the evidence it cites
    assert capsule["critical_facts"][0]["evidence_refs"] == ["evidence-1"]


def test_the_default_capsule_still_carries_every_excerpt(
    repository: VaultRepository, tmp_path: Path
) -> None:
    script = [plan(), assess(), compose([claim("rotate every 90 days", ["e1"])])]
    service, _ = thorough(repository, tmp_path, script)

    explicit = service.retrieve({**request(), "evidence_detail": "excerpt"})

    assert all("excerpt" in e for e in explicit.artifact["evidence"])
    assert explicit.artifact["retrieval"]["level"] == 2


def test_a_reference_capsule_is_smaller_by_the_omitted_excerpts(
    repository: VaultRepository, tmp_path: Path
) -> None:
    plain_service, _ = thorough(
        repository, tmp_path, [plan(), assess(), compose([claim("a", ["e1"])])]
    )
    ref_service, _ = thorough(
        repository, tmp_path, [plan(), assess(), compose([claim("a", ["e1"])])]
    )

    plain = plain_service.retrieve(request())
    short = ref_service.retrieve(referenced())

    assert short.diagnostics.serialized_bytes < plain.diagnostics.serialized_bytes


def test_evidence_in_a_conflict_keeps_its_excerpt_even_when_cited(
    repository: VaultRepository,
) -> None:
    a, b = "vault://project/service-a/cache-ttl", "vault://project/service-b/cache-ttl"
    assessment = Assessment(False, (Conflict((a, b), "300 vs 60 seconds"),), ())
    level0 = Level0RetrievalService(repository)
    req = parse_retrieval_request(referenced())
    records = [repository.get_knowledge(r) for r in (a, b)]
    result = lib_result(
        records,
        [ComposedClaim("critical_fact", "ttl differs", ("e1", "e2"))],
        assessment=assessment,
    )

    capsule, _, _ = assemble_level2(
        level0, req, records, result, (0, 2), BudgetAccountant(req, {})
    )

    assert capsule is not None
    validate_contract("context-capsule.schema.json", capsule)
    assert [e["id"] for e in capsule["evidence"]] == ["evidence-1", "evidence-2"]
    assert all("excerpt" in e for e in capsule["evidence"])  # both sides readable


def test_the_request_parser_accepts_and_defaults_the_evidence_detail() -> None:
    assert parse_retrieval_request(request()).evidence_detail == "excerpt"
    assert parse_retrieval_request(referenced()).evidence_detail == "reference"
    with pytest.raises(ValueError, match="evidence_detail"):
        parse_retrieval_request({**request(), "evidence_detail": "everything"})


LONG_HANDLES = (
    (
        "specific instructions on how to retry failed requests, including conditions, "
        "number of retries, backoff strategy, and handling of non-idempotent requests"
    ),
    "information on how to handle database migrations in the context of a release alert",
    "timeframe or conditions for initiating a rollback",
)


def test_several_long_handles_become_one_short_note(
    repository: VaultRepository,
) -> None:
    assessment = Assessment(False, (), LONG_HANDLES)

    capsule, _ = assemble(repository, [TLS], [], assessment=assessment)

    assert capsule is not None
    validate_contract("context-capsule.schema.json", capsule)
    items = [u for u in capsule["unresolved"] if u["id"].startswith("missing")]
    assert [u["id"] for u in items] == ["missing"]  # one item, not one per handle
    note = items[0]["question"]
    assert note.startswith("No eligible evidence found for: ")
    assert len(note) <= MISSING_NOTE_CHARS
    # every handle is still recognisable by its first words, and cut with an ellipsis
    assert "specific instructions on how to retry" in note
    assert "information on how to handle database" in note
    assert "timeframe or conditions for initiating a" in note
    assert note.count("\u2026") == 3  # all three are over 48 characters
    # the signal is the same as before: status reason and terminal reason
    assert capsule["retrieval"]["terminal_reason"] == "insufficient_evidence"


def test_the_note_is_much_smaller_than_one_item_per_handle(
    repository: VaultRepository,
) -> None:
    import json

    assessment = Assessment(False, (), LONG_HANDLES)
    capsule, _ = assemble(repository, [TLS], [], assessment=assessment)
    assert capsule is not None
    item = next(u for u in capsule["unresolved"] if u["id"] == "missing")

    new_size = len(json.dumps(item, separators=(",", ":")))
    old_size = sum(
        len(
            json.dumps(
                {
                    "id": f"missing-{n}",
                    "kind": "insufficient_evidence",
                    "question": f"No eligible evidence found for: {handle}",
                    "knowledge_refs": [],
                    "evidence_refs": [],
                },
                separators=(",", ":"),
            )
        )
        for n, handle in enumerate(LONG_HANDLES, start=1)
    )
    assert new_size < old_size / 2


def test_shorten_cuts_at_a_word_and_never_exceeds_the_limit() -> None:
    from kasane.retrieval.level2 import shorten

    assert shorten("short", 20) == "short"
    cut = shorten("alpha beta gamma delta epsilon", 18)
    assert cut == "alpha beta gamma\u2026" and len(cut) <= 18
    no_space = shorten("x" * 100, 10)  # no word boundary to cut at
    assert len(no_space) == 10 and no_space.endswith("\u2026")
    assert shorten("  many   spaces \n here ", 50) == "many spaces here"


def test_one_missing_handle_is_a_single_short_item(
    repository: VaultRepository,
) -> None:
    capsule, _ = assemble(
        repository, [TLS], [], assessment=Assessment(False, (), (LONG_HANDLES[0],))
    )

    assert capsule is not None
    (item,) = [u for u in capsule["unresolved"] if u["id"] == "missing"]
    assert len(item["question"]) <= MISSING_NOTE_CHARS
    assert item["question"].endswith("\u2026")


def test_the_run_log_keeps_the_full_handles_that_the_capsule_shortens(
    repository: VaultRepository, tmp_path: Path
) -> None:
    long_handle = LONG_HANDLES[0]
    service, _, log = logged(
        repository,
        tmp_path,
        [plan(), assess(False, missing=[long_handle]), compose([claim("rotate")])],
    )

    result = service.retrieve(request())

    (record,) = log.records()
    assert record["assessment"]["missing"] == [long_handle]  # whole, not cut
    (item,) = [u for u in result.artifact["unresolved"] if u["id"] == "missing"]
    assert len(item["question"]) < len(long_handle)
    assert long_handle not in item["question"]


# -- context that repeats the claims (#117) -------------------------------------
def test_a_context_that_only_repeats_the_claims_becomes_empty() -> None:
    context = (
        "Rotate internal TLS certificates every 90 days. "
        "Never reuse a private key across rotations."
    )
    statements = [
        "Rotate internal TLS certificates every 90 days",
        "Never reuse a private key across rotations",
    ]

    assert condense_context(context, statements) == ""


def test_a_sentence_with_something_new_stays_whole() -> None:
    context = (
        "Rotate TLS certificates every 90 days. "
        "After installing the new certificate, reload the service without "
        "restarting it."
    )

    kept = condense_context(context, ["Rotate TLS certificates every 90 days"])

    assert kept == (
        "After installing the new certificate, reload the service without "
        "restarting it."
    )


def test_a_number_the_claims_do_not_carry_keeps_its_sentence() -> None:
    # Every word is covered, the 24 is not: the sentence must stay.
    kept = condense_context(
        "Keep both keys valid for 24 hours.", ["Keep both keys valid for 12 hours"]
    )

    assert kept == "Keep both keys valid for 24 hours."


def test_a_negation_the_claims_do_not_carry_keeps_its_sentence() -> None:
    kept = condense_context(
        "Do not rotate during a backup window.", ["Rotate during a backup window"]
    )

    assert kept == "Do not rotate during a backup window."


def test_an_absence_statement_is_kept() -> None:
    kept = condense_context(
        "No default cache TTL is specified for other services.",
        ["The default cache TTL for service A is 300 seconds"],
    )

    assert kept.startswith("No default cache TTL")


def test_without_claims_the_context_is_left_alone() -> None:
    assert condense_context("Rotate every 90 days.", []) == "Rotate every 90 days."


def test_japanese_sentences_are_compared_by_character_pairs() -> None:
    context = "証明書は90日ごとに更新する。秘密鍵を再利用してはならない。"

    kept = condense_context(context, ["証明書は90日ごとに更新する"])

    assert kept == "秘密鍵を再利用してはならない。"


def test_a_japanese_sentence_with_a_negation_the_claims_lack_is_kept() -> None:
    # Almost every character pair is shared, but only the context says "ない".
    context = "証明書は90日ごとに更新しない。"

    kept = condense_context(context, ["証明書は90日ごとに更新する"])

    assert kept == context


def test_a_japanese_sentence_whose_markers_the_claims_carry_is_dropped() -> None:
    context = "証明書は90日ごとに更新しない。"

    assert condense_context(context, ["証明書は90日ごとに更新しない"]) == ""


def test_a_number_inside_a_word_must_be_carried_by_the_claims() -> None:
    assert condense_context("Use v2 now.", ["Use v1 now"]) == "Use v2 now."
    assert condense_context("Use v2 now.", ["Use v2 now"]) == ""


def test_an_ellipsis_does_not_split_a_sentence() -> None:
    # "Wait..." alone would be judged (and dropped) as a sentence of its own,
    # leaving the broken fragment "go now." behind (#130).
    context = "Wait... go now."

    assert condense_context(context, ["Wait before it ends"]) == context
    assert condense_context("Wait\u2026 go now.", ["Wait before it ends"]) == (
        "Wait\u2026 go now."
    )
    # An ordinary full stop still ends a sentence.
    assert condense_context("Wait. Go now.", ["Wait here"]) == "Go now."


def test_modal_words_must_be_carried_by_the_claims() -> None:
    claim = ["The system must not rotate keys during backups"]

    # Same polarity, other modality: the context says something the claim does not.
    for sentence in (
        "The system should not rotate keys during backups.",
        "The system can not rotate keys during backups.",
        "The system shouldn't rotate keys during backups.",
        "The system might not rotate keys during backups.",
    ):
        assert condense_context(sentence, claim) == sentence
    # The same words as the claim are still a repeat.
    assert condense_context("The system must not rotate keys.", claim) == ""


def test_negation_polarity_is_kept() -> None:
    assert (
        condense_context(
            "The system rotates keys during backups.",
            ["Keys are not rotated during backups"],
        )
        == "The system rotates keys during backups."
    )


def test_a_tie_between_claims_does_not_depend_on_their_order() -> None:
    sentence = "Keys rotate during backups."
    plain = "Keys rotate during backups"
    negating = "Keys do not rotate during backups don"

    for claims in ([plain, negating], [negating, plain]):
        assert condense_context(sentence, claims) == sentence


def test_words_sharing_five_letters_are_not_told_apart_by_design() -> None:
    # Decision (#130): the five-letter stem is what lets rotate/rotated/rotation
    # meet; the price is that "private" and "privacy" collide.  A collision can
    # only drop a sentence whose other terms the claims also carry (60% share, all
    # numbers and negations), so it is accepted and pinned here.
    assert (
        condense_context("Store the privacy notice.", ["Store the private key"]) == ""
    )


def test_cjk_markers_are_substring_matches_by_design() -> None:
    # Decision (#130): a marker found inside a longer word ("ず" in "ずっと") keeps
    # the sentence.  That can only keep more, never drop more.
    context = "証明書をずっと更新する。"

    assert condense_context(context, ["証明書を更新する"]) == context


def test_the_capsule_context_drops_what_the_claims_say(
    repository: VaultRepository,
) -> None:
    records = [repository.get_knowledge(TLS)]
    claims = [ComposedClaim("critical_fact", "Rotate TLS every 90 days", ("e1",))]
    result = lib_result(records, claims)
    result = replace(
        result,
        composition=Composition(
            "Rotate TLS every 90 days. Reload without restarting.", tuple(claims), 0
        ),
    )
    level0 = Level0RetrievalService(repository)
    req = parse_retrieval_request(request())

    capsule, _, _ = assemble_level2(
        level0, req, records, result, (0, 2), BudgetAccountant(req, {})
    )

    assert capsule is not None
    validate_contract("context-capsule.schema.json", capsule)
    assert capsule["context"] == "Reload without restarting."
    assert [c["statement"] for c in capsule["critical_facts"]] == [
        "Rotate TLS every 90 days"
    ]


def test_a_decimal_number_is_compared_whole() -> None:
    # "3.5" must not be read as 3 and 5: the claim says 5, not 3.5.
    kept = condense_context("Wait 3.5 seconds.", ["Wait 5 seconds"])

    assert kept == "Wait 3.5 seconds."
    assert condense_context("Wait 3.5 seconds.", ["Wait 3.5 seconds"]) == ""


def test_a_scope_word_the_claims_do_not_carry_keeps_its_sentence() -> None:
    claims = ["Rotate the certificates on Friday"]

    assert condense_context("Rotate the certificates only on Friday.", claims) != ""
    assert (
        condense_context("Rotate the certificates unless it is Friday.", claims) != ""
    )
    assert condense_context("All certificates rotate on Friday.", claims) != ""
