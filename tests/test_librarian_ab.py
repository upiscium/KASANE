"""The Level 2 A/B machinery, with a deterministic stand-in model (#85)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from kasane.evaluation.caller_load import default_root, load_corpus
from kasane.evaluation.librarian_ab import (
    CONDITIONS,
    Condition,
    diagnostic_metrics,
    render_markdown,
    run_ab,
    run_condition,
    subset_metrics,
)
from kasane.retrieval.llm import (
    CAPABILITY_CHAT,
    LLMRequest,
    LLMResponse,
)

CORPUS = default_root() / "corpus.json"


class StandIn:
    """Answers Plan, Assess and Compose with valid, deterministic JSON."""

    provider_id = "test:stand-in"
    model_id = "stand-in-1"
    capabilities = frozenset({CAPABILITY_CHAT})

    def __init__(self) -> None:
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest, *, timeout_seconds: float) -> LLMResponse:
        self.requests.append(request)
        system = request.messages[0].content
        user = request.messages[1].content
        if "Rewrite the caller query" in system:
            query = re.search(r'Caller query:\n"""(.*?)"""', user, re.DOTALL)
            text = (query.group(1) if query else "rotate").split("\n")[0][:80]
            return LLMResponse(
                json.dumps({"rewritten_query": text or "rotate", "sub_queries": []}),
                "stop",
                30,
                10,
            )
        if "judge whether the evidence is enough" in system:
            return LLMResponse(
                json.dumps({"sufficient": True, "conflicts": [], "missing": []}),
                "stop",
                100,
                8,
            )
        first = re.search(r"<<<EVIDENCE id=e1>>>\n[^\n]*\n([^\n]*)", user)
        sentence = first.group(1).split(".")[0] if first else "evidence"
        claims = [
            {"kind": "critical_fact", "statement": sentence, "evidence_ids": ["e1"]}
        ]
        return LLMResponse(
            json.dumps({"context": f"Summary: {sentence}", "claims": claims}),
            "stop",
            200,
            40,
        )


def test_default_conditions_cover_both_axes() -> None:
    assert {(c.plan_uses_task, c.excerpt_chars) for c in CONDITIONS} == {
        (False, 512),
        (True, 512),
        (False, 1500),
        (True, 1500),
    }
    assert len({c.name for c in CONDITIONS}) == 4


def test_a_condition_runs_the_whole_corpus_in_level2(tmp_path: Path) -> None:
    corpus = load_corpus(CORPUS)

    report = run_condition(corpus, CONDITIONS[0], StandIn(), tmp_path)

    assert report["task_count"] == len(corpus["tasks"])
    diag = report["diagnostic_metrics"]
    # No-match tasks cannot produce a Level 2 capsule: they fall back, truthfully.
    assert 0.5 < diag["level2_rate"] < 1.0
    assert set(diag["fallbacks"]) <= {"level2_no_candidates"}
    assert diag["mean_llm_calls"] > 0 and diag["mean_input_tokens"] > 0
    assert diag["model_claims"] > 0
    assert report["condition"]["excerpt_chars"] == 512
    for task in report["per_task"]:
        assert set(task["diagnostics"]) >= {
            "level",
            "path",
            "fallback_reason",
            "llm_calls",
        }


def test_task_text_reaches_the_model_only_in_the_task_on_conditions(
    tmp_path: Path,
) -> None:
    corpus = load_corpus(CORPUS)
    summary = "I renew the TLS certificate of our internal payment service"
    off, on = StandIn(), StandIn()

    run_condition(corpus, Condition("off", False, 512), off, tmp_path / "off")
    run_condition(corpus, Condition("on", True, 512), on, tmp_path / "on")

    def mentions(model: StandIn) -> bool:
        return any(summary in r.messages[1].content for r in model.requests)

    assert not mentions(off) and mentions(on)


def test_the_excerpt_window_changes_what_the_model_sees(tmp_path: Path) -> None:
    corpus = load_corpus(CORPUS)
    small, large = StandIn(), StandIn()

    run_condition(corpus, Condition("s", False, 200), small, tmp_path / "s")
    run_condition(corpus, Condition("l", False, 1500), large, tmp_path / "l")

    def longest(model: StandIn) -> int:
        return max(len(r.messages[1].content) for r in model.requests)

    assert longest(large) > longest(small)


def test_run_ab_aggregates_repeats_and_renders_a_table(tmp_path: Path) -> None:
    conditions = (CONDITIONS[0], CONDITIONS[1])

    report = run_ab(CORPUS, StandIn(), conditions, repeats=2, model="stand-in-1")

    assert report["schema_version"] == "librarian-ab-v1"
    assert report["repeats"] == 2 and set(report["conditions"]) == {
        c.name for c in conditions
    }
    first = report["conditions"][conditions[0].name]
    assert len(first["metrics_by_run"]) == len(first["diagnostic_metrics_by_run"]) == 2
    assert first["per_task_first_run"]
    baselines = {
        f"Level {n}": json.loads((default_root() / f"report-level{n}.json").read_text())
        for n in (0, 1)
    }

    table = render_markdown(report, baselines)

    assert "| Level 0 (baseline) |" in table and "| Level 1 (baseline) |" in table
    for condition in conditions:
        assert f"| {condition.name} |" in table
    assert "Ambiguous queries" in table and "Long bodies" in table


def test_repeats_must_be_positive() -> None:
    with pytest.raises(ValueError):
        run_ab(CORPUS, StandIn(), CONDITIONS[:1], repeats=0)


def row(task_id: str, ambiguous: bool, **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "task_id": task_id,
        "ambiguous_without_task": ambiguous,
        "critical_fact_retention": 1.0,
        "recall": 1.0,
        "diagnostics": {
            "level": 2,
            "fallback_reason": None,
            "llm_calls": 3,
            "llm_input_tokens": 100,
            "llm_output_tokens": 20,
            "elapsed_ms": 1000.0,
            "claims_dropped": 0,
            "drift_flagged": 0,
            "model_claims": 2,
        },
    }
    base.update(fields)
    return base


def test_diagnostic_metrics_summarise_behaviour_and_cost() -> None:
    rows = [
        row("t01", True),
        row("t02", True),
        row("t03", False),
        row(
            "t04",
            False,
            diagnostics={
                "level": 0,
                "fallback_reason": "level2_deadline",
                "llm_calls": 1,
                "llm_input_tokens": 50,
                "llm_output_tokens": 0,
                "elapsed_ms": 31000.0,
                "claims_dropped": 1,
                "drift_flagged": 1,
                "model_claims": 0,
            },
        ),
    ]

    metrics = diagnostic_metrics(rows)

    assert metrics["level2_rate"] == 0.75
    assert metrics["fallbacks"] == {"level2_deadline": 1}
    assert metrics["mean_llm_calls"] == 2.5
    assert metrics["p95_elapsed_ms"] == 31000.0
    assert metrics["model_claims"] == 6 and metrics["drift_flagged_claims"] == 1
    assert metrics["drift_flag_rate"] == round(1 / 6, 6)
    assert metrics["claims_dropped"] == 1
    assert metrics["infrastructure_failures"] == 1  # the deadline fallback


def test_subsets_separate_ambiguous_long_and_other_tasks() -> None:
    rows = [
        row("t01-a", True, critical_fact_retention=0.0, recall=0.5),
        row("t05-b", False, critical_fact_retention=1.0, recall=1.0),
        row("t16-c", False, critical_fact_retention=0.25, recall=1.0),
        row("t99-no-facts", False, critical_fact_retention=None, recall=None),
    ]

    subsets = subset_metrics(rows)

    assert subsets["ambiguous_without_task"] == {
        "tasks": 1,
        "critical_fact_retention": 0.0,
        "relevant_recall": 0.5,
    }
    assert subsets["long_body"]["critical_fact_retention"] == 0.25
    assert subsets["other"]["tasks"] == 2
    assert subsets["other"]["critical_fact_retention"] == 1.0


class Flaky:
    """Fails the first ``failures`` calls with a connection error, then works."""

    provider_id = "test:flaky"
    model_id = "flaky-1"
    capabilities = frozenset({CAPABILITY_CHAT})

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.inner = StandIn()

    def complete(self, request: LLMRequest, *, timeout_seconds: float) -> LLMResponse:
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("LLM provider unreachable")
        return self.inner.complete(request, timeout_seconds=timeout_seconds)


def test_a_short_outage_is_retried_and_does_not_decide_the_comparison(
    tmp_path: Path,
) -> None:
    corpus = load_corpus(CORPUS)
    pauses: list[float] = []

    report = run_condition(
        corpus,
        CONDITIONS[0],
        Flaky(failures=2),
        tmp_path,
        sleep=pauses.append,
        retry_delay=7.0,
    )

    assert report["infrastructure_retries"] == 2 and pauses == [7.0, 7.0]
    assert report["diagnostic_metrics"]["infrastructure_failures"] == 0
    assert report["diagnostic_metrics"]["level2_rate"] > 0.5


def test_a_persistent_outage_aborts_the_condition_instead_of_recording_noise(
    tmp_path: Path,
) -> None:
    from kasane.evaluation.librarian_ab import ProviderUnavailable

    corpus = load_corpus(CORPUS)

    with pytest.raises(ProviderUnavailable, match="ConnectionError"):
        run_condition(
            corpus,
            CONDITIONS[0],
            Flaky(failures=10**6),
            tmp_path,
            sleep=lambda _: None,
        )


def test_run_ab_keeps_finished_conditions_and_resumes_the_rest() -> None:
    first = run_ab(CORPUS, Flaky(failures=0), CONDITIONS[:1], repeats=1, model="m")
    assert "aborted" not in first

    aborted = run_ab(
        CORPUS,
        Flaky(failures=10**6),
        CONDITIONS[:2],
        repeats=1,
        model="m",
        previous=first,
        sleep=lambda _: None,
    )

    assert list(aborted["conditions"]) == [CONDITIONS[0].name]  # kept, not re-run
    assert aborted["aborted"]["condition"] == CONDITIONS[1].name
    assert "Aborted at" in render_markdown(aborted, {})

    resumed = run_ab(
        CORPUS, StandIn(), CONDITIONS[:2], repeats=1, model="m", previous=aborted
    )

    assert "aborted" not in resumed
    assert list(resumed["conditions"]) == [CONDITIONS[0].name, CONDITIONS[1].name]


def test_the_table_warns_when_some_tasks_hit_provider_failures() -> None:
    class FailsOnBackup(StandIn):
        def complete(
            self, request: LLMRequest, *, timeout_seconds: float
        ) -> LLMResponse:
            if "backup schedule restore" in request.messages[1].content.lower():
                raise ConnectionError("LLM provider unreachable")
            return super().complete(request, timeout_seconds=timeout_seconds)

    report = run_ab(
        CORPUS,
        FailsOnBackup(),
        CONDITIONS[:1],
        repeats=1,
        model="m",
        sleep=lambda _: None,
    )
    diag = report["conditions"][CONDITIONS[0].name]["diagnostic_metrics_by_run"][0]

    assert diag["infrastructure_failures"] >= 1  # one task, not a run of three
    table = render_markdown(report, {})
    assert "Warning: provider or network failures occurred" in table
    assert CONDITIONS[0].name in table.split("Warning")[1]


def test_provider_failures_record_what_failed(tmp_path: Path) -> None:
    from kasane.evaluation.level0 import _store_records
    from kasane.retrieval import Level1RetrievalService
    from kasane.retrieval.librarian import LibrarianConfig
    from kasane.vault.repository import VaultRepository

    corpus = load_corpus(CORPUS)
    repo = VaultRepository(tmp_path / "v.db")
    _store_records(repo, corpus["records"])
    service = Level1RetrievalService(
        repo,
        llm_provider=Flaky(failures=10**6),
        librarian_config=LibrarianConfig(),
        level2_policy="always",
    )

    result = service.retrieve({**corpus["tasks"][4]["request"], "mode": "thorough"})

    assert result.diagnostics.fallback_reason == "level2_provider_failure"
    assert (
        result.diagnostics.fallback_detail
        == "ConnectionError: LLM provider unreachable"
    )


def test_the_reference_condition_is_extra_and_sends_the_request_field(
    tmp_path: Path,
) -> None:
    from kasane.evaluation.librarian_ab import EXTRA_CONDITIONS

    corpus = load_corpus(CORPUS)
    (reference,) = EXTRA_CONDITIONS
    assert reference.name not in {c.name for c in CONDITIONS}
    assert reference.evidence_detail == "reference"

    report = run_condition(corpus, reference, StandIn(), tmp_path)

    assert report["condition"]["evidence_detail"] == "reference"
    assert (
        "evidence_detail"
        not in run_condition(corpus, CONDITIONS[1], StandIn(), tmp_path / "plain")[
            "condition"
        ]
    )
    # omitted excerpts: facts are also counted over context and claims alone
    assert "critical_fact_retention_claims_only" in report["metrics"]
    answered = [t for t in report["per_task"] if t["diagnostics"]["level"] == 2]
    assert answered


def test_a_plain_run_does_not_grow_the_claims_only_metric(tmp_path: Path) -> None:
    report = run_condition(load_corpus(CORPUS), CONDITIONS[1], StandIn(), tmp_path)

    assert "critical_fact_retention_claims_only" not in report["metrics"]
    assert all(
        "critical_fact_retention_claims_only" not in t for t in report["per_task"]
    )
