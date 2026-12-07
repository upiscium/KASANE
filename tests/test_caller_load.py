"""Caller-load evaluation, drift flags and the committed reports (#71)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kasane.evaluation.caller_load import (
    capsule_text,
    claim_drift,
    default_root,
    evaluate,
    fact_retention,
    generate_report,
    load_corpus,
)
from kasane.retrieval.drift import drift_terms

ROOT = default_root()
CORPUS = ROOT / "corpus.json"


def test_drift_flags_numbers_negations_and_scope_words() -> None:
    excerpt = "Rotate keys every 30 days. Never log a key."

    assert drift_terms("Rotate keys every 30 days and never log them", [excerpt]) == []
    assert drift_terms("Rotate keys every 60 days", [excerpt]) == ["60"]
    assert drift_terms("Always log keys", [excerpt]) == ["always"]
    assert drift_terms("Do not log keys", [excerpt]) == ["not"]
    assert drift_terms("Only rotate in prod, 7 days", [excerpt]) == ["7", "only"]


def test_drift_uses_every_cited_excerpt_and_handles_japanese() -> None:
    assert drift_terms("never 3 times", ["never", "retry 3 times"]) == []
    assert drift_terms("本番では禁止", ["本番では許可"]) == ["禁止"]
    assert drift_terms("本番では禁止", ["本番では禁止されている"]) == []
    assert drift_terms("anything 5", []) == ["5"]


def test_fact_retention_counts_any_needle_case_insensitively() -> None:
    facts = [
        {"id": "a", "needles": ["90 DAYS"]},
        {"id": "b", "needles": ["never reuse", "no reuse"]},
        {"id": "c", "needles": ["absent"]},
    ]

    assert fact_retention(facts, "rotate every 90 days; no   reuse allowed") == 2 / 3
    assert fact_retention([], "text") is None


def capsule(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "context": "Relevant knowledge: X",
        "critical_facts": [],
        "constraints": [],
        "pitfalls": [],
        "evidence": [
            {
                "id": "evidence-1",
                "knowledge_ref": "knowledge-1",
                "excerpt": "Keep 30 days.",
            }
        ],
        "knowledge_refs": [{"id": "knowledge-1", "uri": "vault://global/x"}],
    }
    base.update(fields)
    return base


def test_capsule_text_covers_context_claims_and_excerpts() -> None:
    text = capsule_text(
        capsule(pitfalls=[{"id": "pitfall-1-1", "statement": "Does  NOT apply"}])
    )

    assert "relevant knowledge: x" in text
    assert "does not apply" in text and "keep 30 days." in text


def test_only_model_written_claims_are_checked_for_drift() -> None:
    cap = capsule(
        critical_facts=[
            {
                "id": "l2-1",
                "statement": "Keep 90 days",
                "evidence_refs": ["evidence-1"],
                "knowledge_refs": ["knowledge-1"],
            },
            {
                "id": "l2-2",
                "statement": "Keep 30 days",
                "evidence_refs": ["evidence-1"],
                "knowledge_refs": [],
            },
        ],
        pitfalls=[{"id": "pitfall-1-1", "statement": "does not apply when env = prod"}],
    )

    assert claim_drift(cap) == (2, 1)
    assert claim_drift(capsule()) == (0, 0)


def test_corpus_is_well_formed() -> None:
    corpus = load_corpus(CORPUS)
    refs = {r["knowledge_ref"] for r in corpus["records"]}

    assert len(corpus["records"]) == 19 and len(corpus["tasks"]) == 18
    assert len({t["task_id"] for t in corpus["tasks"]}) == len(corpus["tasks"])
    for task in corpus["tasks"]:
        assert set(task["expected_relevant_refs"]) <= refs
        assert bool(task["expected_no_match"]) == (not task["expected_relevant_refs"])
        if not task["expected_no_match"]:
            assert task["critical_facts"], task["task_id"]
        for fact in task["critical_facts"]:
            assert fact["needles"]
    assert sum(1 for t in corpus["tasks"] if t.get("ambiguous_without_task")) >= 4
    assert any(t.get("conflicting_evidence") for t in corpus["tasks"])


def test_every_fact_needle_exists_in_the_expected_records() -> None:
    corpus = load_corpus(CORPUS)
    bodies = {
        r["knowledge_ref"]: " ".join(r["body"].casefold().split())
        for r in corpus["records"]
    }
    for task in corpus["tasks"]:
        joined = " ".join(bodies[r] for r in task["expected_relevant_refs"])
        for fact in task["critical_facts"]:
            assert any(n.casefold() in joined for n in fact["needles"]), (
                task["task_id"],
                fact["id"],
            )


def test_evaluate_scores_an_empty_retriever_as_zero() -> None:
    corpus = load_corpus(CORPUS)

    def empty(request: dict[str, Any]) -> Any:
        return SimpleNamespace(
            artifact=capsule(
                status="failed", context="", evidence=[], knowledge_refs=[]
            )
        )

    report = evaluate(corpus, empty)

    assert report["task_count"] == 18
    assert report["metrics"]["critical_fact_retention"] == 0.0
    assert report["metrics"]["relevant_recall"] == 0.0
    assert report["metrics"]["unsupported_claim_rate"] is None
    # Only the two no-match tasks count as correct when nothing is selected.
    assert report["metrics"]["no_match_accuracy"] == round(2 / 18, 6)


@pytest.mark.parametrize("level", [0, 1])
def test_committed_reports_match_the_code(level: int, tmp_path: Path) -> None:
    report = generate_report(CORPUS, level, tmp_path)

    committed = json.loads((ROOT / f"report-level{level}.json").read_text("utf-8"))
    assert report == committed
    assert report["metrics"]["no_match_accuracy"] == 1.0


def test_the_committed_thorough_level1_report_matches_the_code(tmp_path: Path) -> None:
    report = generate_report(CORPUS, 1, tmp_path, mode="thorough")

    committed = json.loads((ROOT / "report-level1-thorough.json").read_text("utf-8"))
    assert report == committed
    assert report["mode"] == "thorough"


def test_long_runbooks_expose_the_excerpt_gap(tmp_path: Path) -> None:
    report = generate_report(CORPUS, 0, tmp_path)
    long_tasks = [
        t for t in report["per_task"] if t["task_id"].startswith(("t16", "t17", "t18"))
    ]

    assert len(long_tasks) == 3
    assert all(t["critical_fact_retention"] < 0.5 for t in long_tasks)
    assert all(
        t["capsule_bytes"] < t["baseline_bytes"]
        for t in long_tasks
        if t["baseline_bytes"]
    )


def test_a_fact_cannot_match_across_two_parts_of_the_capsule() -> None:
    text = capsule_text(
        capsule(
            context="Rotate keys, do not",
            evidence=[
                {"id": "e", "knowledge_ref": "k", "excerpt": "restart the service"}
            ],
        )
    )

    assert fact_retention([{"id": "f", "needles": ["do not restart"]}], text) == 0.0
    joined = capsule_text(capsule(context="do not restart the service", evidence=[]))
    assert fact_retention([{"id": "f", "needles": ["do not restart"]}], joined) == 1.0


def test_a_claim_without_citations_has_every_checked_term_flagged() -> None:
    cap = capsule(
        critical_facts=[
            {
                "id": "l2-1",
                "statement": "Keep 30 days",
                "evidence_refs": [],
                "knowledge_refs": [],
            }
        ]
    )

    assert claim_drift(cap) == (1, 1)  # the excerpt says 30 days, but it is not cited


def test_no_match_needs_a_failed_capsule() -> None:
    from kasane.evaluation.caller_load import _no_match_correct

    no_match = {"expected_no_match": True}
    assert _no_match_correct(no_match, {"status": "failed"}, [])
    assert not _no_match_correct(no_match, {"status": "complete"}, [])
    assert not _no_match_correct(no_match, {"status": "failed"}, ["vault://global/x"])
    assert _no_match_correct(
        {"expected_no_match": False}, {"status": "complete"}, ["r"]
    )
    assert not _no_match_correct({"expected_no_match": False}, {"status": "failed"}, [])


def test_a_provider_run_in_thorough_mode_reports_diagnostics_and_identity(
    tmp_path: Path,
) -> None:
    from kasane.evaluation.caller_load import generate_report
    from kasane.retrieval.fake_embeddings import DeterministicEmbeddingProvider
    from kasane.retrieval.rerank import DeterministicRerankProvider

    report = generate_report(
        ROOT / "corpus.json",
        1,
        tmp_path,
        providers=(DeterministicEmbeddingProvider(), DeterministicRerankProvider()),
        mode="thorough",
    )

    assert report["mode"] == "thorough"
    assert report["providers"]["embedding"] == (
        "test:deterministic-semantic / test:golden-concepts-v1"
    )
    assert report["providers"]["rerank"] == (
        "test:deterministic-reranker / test:hybrid-concepts-v1"
    )
    assert report["semantic_policy"] == "reorder"
    # Level 1 runs wherever the lexical stage found something; where it found
    # nothing (the no-match tasks) Level 0 decides and says so.
    for task in report["per_task"]:
        diagnostics = task["diagnostics"]
        if diagnostics["level"] == 0:
            assert diagnostics["fallback_reason"] == "level1_no_lexical_candidates"
            assert not task["selected_refs"]
        else:
            assert diagnostics["level"] == 1
    assert sum(t["diagnostics"]["level"] == 0 for t in report["per_task"]) == 2
    assert all("elapsed_ms" in t["diagnostics"] for t in report["per_task"])


@pytest.mark.parametrize(
    ("real_providers", "explicit", "expected"),
    [
        (False, None, "admit"),
        (True, None, "reorder"),
        (True, "admit", "admit"),
        (False, "reorder", "reorder"),
    ],
)
def test_the_semantic_policy_actually_reaches_the_service(
    real_providers: bool,
    explicit: str | None,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A silently ignored policy produced a whole invalid measurement (#103)."""

    import kasane.evaluation.caller_load as module
    from kasane.evaluation.caller_load import level_retriever
    from kasane.retrieval.fake_embeddings import DeterministicEmbeddingProvider
    from kasane.retrieval.rerank import DeterministicRerankProvider

    seen: dict[str, object] = {}
    original = module.Level1RetrievalService

    class Spy(original):  # type: ignore[valid-type, misc]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            seen["policy"] = self.semantic_policy

    monkeypatch.setattr(module, "Level1RetrievalService", Spy)
    providers = (
        (DeterministicEmbeddingProvider(), DeterministicRerankProvider())
        if real_providers
        else None
    )

    level_retriever(
        load_corpus(CORPUS), 1, tmp_path, providers=providers, semantic_policy=explicit
    )

    assert seen["policy"] == expected


def test_a_claim_whose_evidence_excerpt_was_omitted_is_not_flagged_for_drift() -> None:
    cap = capsule(
        critical_facts=[
            {
                "id": "l2-1",
                "statement": "Keep 30 days",
                "evidence_refs": ["evidence-1"],
                "knowledge_refs": ["knowledge-1"],
            }
        ],
        evidence=[
            {
                "id": "evidence-1",
                "knowledge_ref": "knowledge-1",
                "provenance": {"source_type": "repository", "handle": "h"},
            }
        ],
    )

    assert claim_drift(cap) == (1, 0)  # counted, but nothing to check it against
