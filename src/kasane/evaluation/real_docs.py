"""A trial of Levels 0 and 2 on real documents instead of a synthetic corpus (#101).

The corpus is a directory of Markdown documents (here: the public TSUMGI
``docs/``), split into one Vault record per ``##`` section.  Hand-written
questions with checkable facts (``evaluation/real-docs/questions.json``) run
through Level 0 and through the Level 2 Librarian; the report keeps every claim
the model wrote, with its drift flag and cited records, so a person can read
them against the source.  Only documents that are fine to send to the endpoint
may be used: the caller chooses the directory, and nothing is read from a Vault.

Model output and timings are not reproducible: this is a measurement.

Run: ``python -m kasane.evaluation.real_docs --docs-dir DIR --base-url URL
--model NAME --output report.json``.
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from kasane.evaluation.caller_load import (
    capsule_text,
    claim_drift,
    fact_retention,
)
from kasane.evaluation.level0 import _store_records
from kasane.retrieval import Level1RetrievalService
from kasane.retrieval.drift import drift_terms
from kasane.retrieval.librarian import LibrarianConfig
from kasane.retrieval.librarian_log import LibrarianLog
from kasane.retrieval.llm import LLMProvider
from kasane.retrieval.openai_llm import OpenAICompatibleLLM
from kasane.retrieval.service import Level0RetrievalService
from kasane.vault.repository import VaultRepository

SCHEMA_VERSION = "real-docs-report-v1"
MIN_SECTION_CHARS = 200
MAX_BODY_CHARS = 3500
REQUEST_BUDGET = {"max_tokens": 1800, "max_bytes": 7200, "max_evidence_items": 3}


def default_questions() -> Path:
    return Path(__file__).resolve().parents[3] / "evaluation/real-docs/questions.json"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-") or "section"


def build_records(docs_dir: Path, project: str) -> list[dict[str, Any]]:
    """One canonical record per ``##`` / ``###`` section of every top-level ``*.md`` file.

    A ``###`` section is its own record, so a fact under a subheading is not
    buried (and cut off) inside the long section above it.
    """

    records: list[dict[str, Any]] = []
    for path in sorted(docs_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        title_match = re.search(r"^# (.+)$", text, re.MULTILINE)
        title = title_match.group(1).strip() if title_match else path.stem
        parts = re.split(r"^#{2,3} (.+)$", text, flags=re.MULTILINE)
        used: set[str] = set()
        # parts = [preamble, heading1, body1, heading2, body2, ...]
        for heading, body in zip(parts[1::2], parts[2::2], strict=True):
            body = body.strip()
            if len(body) < MIN_SECTION_CHARS:
                continue
            slug = _slug(heading)
            while slug in used:
                slug += "-x"
            used.add(slug)
            records.append(
                {
                    "knowledge_ref": f"vault://project/{project}/{_slug(path.stem)}/{slug}",
                    "knowledge_type": "guidance",
                    "title": f"{title} - {heading.strip()}",
                    "body": body[:MAX_BODY_CHARS],
                    "tags": [],
                    "status": "canonical",
                }
            )
    return records


def corpus_stats(docs_dir: Path) -> dict[str, int]:
    """How many sections were found, dropped as too short, and cut at the size cap."""

    total = dropped = truncated = 0
    for path in sorted(docs_dir.glob("*.md")):
        parts = re.split(
            r"^#{2,3} (.+)$", path.read_text(encoding="utf-8"), flags=re.MULTILINE
        )
        for body in parts[2::2]:
            total += 1
            body = body.strip()
            if len(body) < MIN_SECTION_CHARS:
                dropped += 1
            elif len(body) > MAX_BODY_CHARS:
                truncated += 1
    return {"sections": total, "dropped_short": dropped, "truncated_at_cap": truncated}


def _request(question: dict[str, Any], mode: str, project: str) -> dict[str, Any]:
    return {
        "schema_version": "0.1",
        "query": question["query"],
        "scope": ["global", f"project/{project}"],
        "mode": mode,
        "budget": dict(REQUEST_BUDGET),
        "min_trust": "T3",
        "task": {"summary": question["task"]},
    }


def _entry(
    question: dict[str, Any], result: Any, expected_prefixes: Sequence[str]
) -> dict[str, Any]:
    capsule = result.artifact
    refs = [k["uri"] for k in capsule.get("knowledge_refs", [])]
    expected = [r for r in refs if any(f"/{name}/" in r for name in expected_prefixes)]
    claims, flagged = claim_drift(capsule)
    uri_of = {k["id"]: k["uri"] for k in capsule.get("knowledge_refs", [])}
    excerpt_of = {
        e["id"]: str(e.get("excerpt", "")) for e in capsule.get("evidence", [])
    }
    written = []
    for field in ("critical_facts", "constraints", "pitfalls"):
        for claim in capsule.get(field, []):
            if str(claim.get("id", "")).startswith("l2-"):
                written.append(
                    {
                        "kind": field,
                        "statement": claim["statement"],
                        "cites": [
                            uri_of[r]
                            for r in claim.get("knowledge_refs", [])
                            if r in uri_of
                        ],
                        "drift": sorted(
                            drift_terms(
                                str(claim["statement"]),
                                [
                                    excerpt_of[e]
                                    for e in claim.get("evidence_refs", [])
                                    if e in excerpt_of
                                ],
                            )
                        ),
                    }
                )
    d = result.diagnostics
    return {
        "question_id": question["id"],
        "level": capsule.get("retrieval", {}).get("level"),
        "status": capsule.get("status"),
        "refs": refs,
        "expected_file_hit": bool(expected) if expected_prefixes else not refs,
        "fact_retention": fact_retention(question["facts"], capsule_text(capsule)),
        "capsule_bytes": len(
            json.dumps(
                capsule, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ),
        "fallback_reason": d.fallback_reason,
        "fallback_detail": d.fallback_detail,
        "elapsed_ms": round(d.elapsed_ms, 1),
        "llm_calls": d.llm_call_count,
        "claims": written,
        "claims_drift_flagged": flagged,
        "claims_total": claims,
    }


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def summarize(entries: list[dict[str, Any]]) -> dict[str, Any]:
    with_facts = [e for e in entries if e["fact_retention"] is not None]
    claims = sum(e["claims_total"] for e in entries)
    flagged = sum(e["claims_drift_flagged"] for e in entries)
    return {
        "fact_retention": _mean([e["fact_retention"] for e in with_facts]),
        "expected_file_hit_rate": _mean(
            [1.0 if e["expected_file_hit"] else 0.0 for e in entries]
        ),
        "mean_capsule_bytes": _mean([float(e["capsule_bytes"]) for e in entries]),
        "mean_elapsed_ms": _mean([e["elapsed_ms"] for e in entries]),
        "level2_answers": sum(1 for e in entries if e["level"] == 2),
        "fallbacks": {
            reason: sum(1 for e in entries if e["fallback_reason"] == reason)
            for reason in sorted(
                {e["fallback_reason"] for e in entries if e["fallback_reason"]}
            )
        },
        "model_claims": claims,
        "drift_flag_rate": round(flagged / claims, 6) if claims else None,
    }


def run_trial(
    docs_dir: Path,
    questions_path: Path,
    provider: LLMProvider,
    workspace: Path,
    *,
    project: str = "tsumgi",
    plan_uses_task: bool = True,
    excerpt_chars: int = 512,
) -> dict[str, Any]:
    spec = json.loads(questions_path.read_text(encoding="utf-8"))
    records = build_records(docs_dir, project)
    workspace.mkdir(parents=True, exist_ok=True)
    repository = VaultRepository(workspace / "vault.db")
    _store_records(repository, records)
    level0 = Level0RetrievalService(repository, workspace / "index.db")
    level2 = Level1RetrievalService(
        repository,
        llm_provider=provider,
        librarian_config=LibrarianConfig(
            plan_uses_task=plan_uses_task, excerpt_chars=excerpt_chars
        ),
        level2_policy="always",
        librarian_log=LibrarianLog(workspace / "run.librarian-log.jsonl"),
    )
    entries0: list[dict[str, Any]] = []
    entries2: list[dict[str, Any]] = []
    for question in spec["questions"]:
        prefixes = [_slug(name) for name in question["expected_files"]]
        entries0.append(
            _entry(
                question, level0.retrieve(_request(question, "fast", project)), prefixes
            )
        )
        started = time.monotonic()
        result = level2.retrieve(_request(question, "thorough", project))
        entry = _entry(question, result, prefixes)
        entry["wall_ms"] = round((time.monotonic() - started) * 1000, 1)
        entries2.append(entry)
    verify = LibrarianLog(workspace / "run.librarian-log.jsonl").verify()
    return {
        "schema_version": SCHEMA_VERSION,
        "dataset_version": spec["dataset_version"],
        "source": spec["source"],
        "records": len(records),
        "corpus": corpus_stats(docs_dir),
        "questions": len(spec["questions"]),
        "provider": f"{provider.provider_id} / {provider.model_id}",
        "settings": {"plan_uses_task": plan_uses_task, "excerpt_chars": excerpt_chars},
        "run_log": {"records": verify.records, "chain_ok": verify.ok},
        "level0": {"summary": summarize(entries0), "per_question": entries0},
        "level2": {"summary": summarize(entries2), "per_question": entries2},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs-dir", type=Path, required=True)
    parser.add_argument("--questions", type=Path, default=default_questions())
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--project", default="tsumgi")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    provider = OpenAICompatibleLLM(args.base_url, args.model, json_mode=False)
    with tempfile.TemporaryDirectory(prefix="kasane-real-docs-") as temp:
        report = run_trial(
            args.docs_dir, args.questions, provider, Path(temp), project=args.project
        )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {k: report[k] for k in ("records", "questions", "provider", "run_log")}
        )
    )
    for level in ("level0", "level2"):
        print(level, json.dumps(report[level]["summary"]))


if __name__ == "__main__":
    main()
