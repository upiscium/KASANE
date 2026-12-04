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


def test_the_table_warns_when_the_provider_failed(tmp_path: Path) -> None:
    class Down:
        provider_id = "test:down"
        model_id = "down-1"
        capabilities = frozenset({CAPABILITY_CHAT})

        def complete(
            self, request: LLMRequest, *, timeout_seconds: float
        ) -> LLMResponse:
            raise ConnectionError("LLM provider unreachable")

    report = run_ab(CORPUS, Down(), CONDITIONS[:1], repeats=1, model="down-1")
    diag = report["conditions"][CONDITIONS[0].name]["diagnostic_metrics_by_run"][0]

    assert diag["infrastructure_failures"] > 0 and diag["level2_rate"] == 0.0
    table = render_markdown(report, {})
    assert "Warning: provider or network failures occurred" in table
    assert CONDITIONS[0].name in table.split("Warning")[1]
