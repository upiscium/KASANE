"""The real-documents trial machinery with a scripted provider (#101)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from kasane.evaluation.real_docs import (
    build_records,
    default_questions,
    run_trial,
    summarize,
)
from kasane.retrieval.fake_llm import ScriptedLLMProvider

DOC = """# Worker guide

Intro text that is not a section.

## Draining

A worker in DRAINING state does not receive new jobs. It finishes its active job
first and only then stops. The default drain timeout is unbounded, so a long job
is never cut off merely because an operator asked for development mode.

### Sub-section

A subsection under Draining. It is its own record, so its facts are not buried in
the long section above it and are not lost when that section is cut to the size cap.
It needs a little more text than that, so that it clears the minimum section size.

## Short

Too short to become a record.

## Draining

A second section with the same heading: it must get its own unique reference and
carry enough text to pass the minimum size so that both sections are kept. It
continues for a little while longer so that it is clearly above the threshold.
"""


def docs(tmp_path: Path) -> Path:
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "worker-guide.md").write_text(DOC, encoding="utf-8")
    (folder / "nested").mkdir()
    (folder / "nested" / "ignored.md").write_text("## Skip\n" + "x" * 300)
    return folder


def test_records_are_one_per_long_enough_section_with_unique_refs(
    tmp_path: Path,
) -> None:
    records = build_records(docs(tmp_path), "tsumgi")

    refs = [r["knowledge_ref"] for r in records]
    assert refs == [
        "vault://project/tsumgi/worker-guide/draining",
        "vault://project/tsumgi/worker-guide/sub-section",
        "vault://project/tsumgi/worker-guide/draining-x",
    ]
    assert records[0]["title"] == "Worker guide - Draining"
    assert all(r["status"] == "canonical" for r in records)


def test_the_shipped_questions_are_well_formed() -> None:
    spec = json.loads(default_questions().read_text(encoding="utf-8"))

    ids = [q["id"] for q in spec["questions"]]
    assert len(ids) == len(set(ids)) >= 10
    assert any(not q["expected_files"] and not q["facts"] for q in spec["questions"])
    for q in spec["questions"]:
        assert all(f["needles"] for f in q["facts"])


def test_a_trial_reports_both_levels_claims_and_a_valid_run_log(
    tmp_path: Path,
) -> None:
    questions = tmp_path / "q.json"
    questions.write_text(
        json.dumps(
            {
                "dataset_version": "t",
                "source": "test",
                "questions": [
                    {
                        "id": "q1",
                        "query": "default drain timeout",
                        "task": "I run a worker",
                        "expected_files": ["worker-guide"],
                        "facts": [{"id": "unbounded", "needles": ["unbounded"]}],
                    }
                ],
            }
        )
    )
    provider = ScriptedLLMProvider(
        [
            json.dumps({"rewritten_query": "default drain timeout", "sub_queries": []}),
            json.dumps({"sufficient": True, "conflicts": [], "missing": []}),
            json.dumps(
                {
                    "context": "Drain timeout.",
                    "claims": [
                        {
                            "kind": "critical_fact",
                            "statement": "The default drain timeout is unbounded.",
                            "evidence_ids": ["e1"],
                        }
                    ],
                }
            ),
        ]
    )

    report = run_trial(docs(tmp_path), questions, provider, tmp_path / "work")

    assert report["records"] == 3 and report["questions"] == 1
    assert report["corpus"] == {
        "sections": 4,
        "dropped_short": 1,
        "truncated_at_cap": 0,
    }
    assert report["run_log"] == {"records": 1, "chain_ok": True}
    (l0,) = report["level0"]["per_question"]
    (l2,) = report["level2"]["per_question"]
    assert l0["level"] == 0 and l0["fact_retention"] == 1.0
    assert l2["level"] == 2 and l2["claims_total"] == 1
    assert l2["claims"][0]["statement"] == "The default drain timeout is unbounded."
    assert l2["claims"][0]["cites"][0].startswith("vault://project/tsumgi/worker-guide")
    assert report["level2"]["summary"]["level2_answers"] == 1


def test_summaries_handle_empty_input() -> None:
    summary = summarize([])

    assert summary["fact_retention"] is None and summary["model_claims"] == 0
    assert summary["drift_flag_rate"] is None


def test_a_hit_needs_the_exact_file_segment_not_a_prefix(tmp_path: Path) -> None:
    from kasane.evaluation.real_docs import _entry

    result = SimpleNamespace(
        diagnostics=SimpleNamespace(
            fallback_reason=None, fallback_detail=None, elapsed_ms=1.0, llm_call_count=0
        ),
        artifact={
            "knowledge_refs": [
                {"id": "knowledge-1", "uri": "vault://project/t/host-contract/steps"}
            ],
            "evidence": [],
            "retrieval": {"level": 0},
        },
    )

    question = {"id": "q", "facts": []}
    assert _entry(question, result, ["host-contract"])["expected_file_hit"] is True
    assert _entry(question, result, ["host"])["expected_file_hit"] is False
