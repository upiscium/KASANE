"""Caller-load evaluation (#71): what the caller reads and keeps.

Level 0/1 evaluation measures recall and capsule size.  The product goal is to
offload the *caller's* context and reasoning cost, so this evaluation adds, per
task on a small labelled corpus (``evaluation/caller-load/corpus.json``):

- **critical-fact retention:** the share of required facts present in the text
  the caller receives (context, claims, evidence excerpts);
- **unsupported-claim rate:** the share of model-written claims (ids starting
  ``l2-``) that carry a drift flag (``kasane.retrieval.drift``); ``None`` while no
  such claims exist (Levels 0 and 1 write none);
- **capsule vs. baseline size:** serialized capsule bytes against the whole
  bodies a naive keyword reader would receive (up to 5 matching records), and
  against the bodies of the selected refs (compression ratio);
- recall of the relevant refs and no-match accuracy.

Run: ``python -m kasane.evaluation.caller_load --level 1 --output report.json``.
Reports contain no timing, so they are reproducible.
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kasane.evaluation.level0 import _store_records
from kasane.retrieval import Level1RetrievalService
from kasane.retrieval.drift import drift_terms
from kasane.retrieval.fake_embeddings import DeterministicEmbeddingProvider
from kasane.retrieval.rerank import DeterministicRerankProvider
from kasane.retrieval.service import Level0RetrievalService
from kasane.vault.repository import VaultRepository

SCHEMA_VERSION = "caller-load-report-v1"
BASELINE_RECORDS = 5
MODEL_CLAIM_PREFIX = "l2-"
CLAIM_FIELDS = ("critical_facts", "constraints", "pitfalls")

Retrieve = Callable[[dict[str, Any]], Any]


def default_root() -> Path:
    return Path(__file__).resolve().parents[3] / "evaluation" / "caller-load"


def load_corpus(path: str | Path) -> dict[str, Any]:
    corpus = json.loads(Path(path).read_text(encoding="utf-8"))
    if corpus.get("schema_version") != "caller-load-corpus-v1":
        raise ValueError("unsupported corpus schema_version")
    return corpus  # type: ignore[no-any-return]


def capsule_text(capsule: dict[str, Any], *, with_evidence: bool = True) -> str:
    """Everything the caller can read: context, claims and evidence excerpts.

    ``with_evidence=False`` leaves the excerpts out (context and claims only): the
    view that stays comparable when a capsule omits excerpts by reference (#106).
    """

    parts: list[str] = [str(capsule.get("context", ""))]
    for field in CLAIM_FIELDS:
        parts.extend(str(c.get("statement", "")) for c in capsule.get(field, []))
    if with_evidence:
        parts.extend(str(e.get("excerpt", "")) for e in capsule.get("evidence", []))
    # A separator no needle contains, so a fact cannot match across two parts.
    return " \u2016 ".join(_normalize(part) for part in parts)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.casefold()).strip()


def fact_retention(facts: list[dict[str, Any]], text: str) -> float | None:
    """Share of facts with at least one needle in ``text`` (``None`` if no facts)."""

    if not facts:
        return None
    haystack = _normalize(text)
    hit = sum(1 for f in facts if any(_normalize(n) in haystack for n in f["needles"]))
    return hit / len(facts)


def claim_drift(capsule: dict[str, Any]) -> tuple[int, int]:
    """(model-written claims, those with a drift flag)."""

    evidence = {e["id"]: e for e in capsule.get("evidence", [])}
    total = flagged = 0
    for field in CLAIM_FIELDS:
        for claim in capsule.get(field, []):
            if not str(claim.get("id", "")).startswith(MODEL_CLAIM_PREFIX):
                continue
            matching = [
                e
                for e in evidence.values()
                if e["id"] in claim.get("evidence_refs", [])
                or e.get("knowledge_ref") in claim.get("knowledge_refs", [])
            ]
            cited = [str(e["excerpt"]) for e in matching if "excerpt" in e]
            total += 1
            # A claim whose cited evidence has its excerpt omitted by reference
            # (#106) cannot be checked against the capsule: counted, never flagged
            # here (the service diagnostics flag against the text the model saw).
            # A claim that cites nothing at all is still checked, and flagged.
            if matching and not cited:
                continue
            if drift_terms(str(claim.get("statement", "")), cited):
                flagged += 1
    return total, flagged


def field_bytes(capsule: dict[str, Any]) -> dict[str, int]:
    """Compact-JSON bytes of each top-level capsule field (where the size goes)."""

    return {
        key: len(
            json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        for key, value in capsule.items()
    }


def baseline_bytes(corpus: dict[str, Any], task: dict[str, Any]) -> int:
    """Bytes a naive keyword reader would be handed: whole bodies, up to 5."""

    terms = {
        t for t in re.findall(r"[a-z0-9]{3,}", task["request"]["query"].casefold())
    }
    total = 0
    count = 0
    for record in sorted(corpus["records"], key=lambda r: r["knowledge_ref"]):
        words = set(
            re.findall(
                r"[a-z0-9]{3,}", f"{record['title']} {record['body']}".casefold()
            )
        )
        if terms & words and count < BASELINE_RECORDS:
            total += len(record["body"].encode("utf-8"))
            count += 1
    return total


def _no_match_correct(
    task: dict[str, Any], capsule: dict[str, Any], refs: list[str]
) -> bool:
    """A no-match task needs a truthful failed capsule, not merely no refs.

    (A failed capsule never carries refs, so ``not refs`` alone could not fail.)
    """

    if task["expected_no_match"]:
        return not refs and capsule.get("status") == "failed"
    return bool(refs)


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def evaluate(
    corpus: dict[str, Any], retrieve: Retrieve, *, diagnostics: bool = False
) -> dict[str, Any]:
    bodies = {
        r["knowledge_ref"]: len(r["body"].encode("utf-8")) for r in corpus["records"]
    }
    per_task: list[dict[str, Any]] = []
    claims_only: list[float | None] = []
    omitted_any = False
    for task in corpus["tasks"]:
        result = retrieve(json.loads(json.dumps(task["request"])))
        capsule = result.artifact
        refs = [k["uri"] for k in capsule.get("knowledge_refs", [])]
        expected = task["expected_relevant_refs"]
        recovered = [r for r in refs if r in expected]
        claims, flagged = claim_drift(capsule)
        omitted_any = omitted_any or any(
            "excerpt" not in e for e in capsule.get("evidence", [])
        )
        claims_only.append(
            fact_retention(
                task["critical_facts"], capsule_text(capsule, with_evidence=False)
            )
        )
        # The compact form the budget accountant measures (budget.accounting_payload).
        capsule_bytes = len(
            json.dumps(
                capsule, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        selected_source = sum(bodies.get(r, 0) for r in refs)
        entry = {
            "task_id": task["task_id"],
            "ambiguous_without_task": bool(task.get("ambiguous_without_task")),
            "status": capsule.get("status"),
            "selected_refs": refs,
            "expected_relevant_refs": expected,
            "recall": len(set(recovered)) / len(expected) if expected else None,
            "no_match_correct": _no_match_correct(task, capsule, refs),
            "critical_fact_retention": fact_retention(
                task["critical_facts"], capsule_text(capsule)
            ),
            "model_claims": claims,
            "drift_flagged_claims": flagged,
            "capsule_bytes": capsule_bytes,
            "selected_source_bytes": selected_source,
            "baseline_bytes": baseline_bytes(corpus, task),
        }
        if diagnostics:
            # Timing, tokens and model behaviour: not reproducible byte for byte,
            # so only the A/B reports carry them (the committed reports do not).
            d = result.diagnostics
            retrieval = capsule.get("retrieval", {})
            entry["diagnostics"] = {
                "level": retrieval.get("level"),
                "path": retrieval.get("path"),
                "fallback_reason": d.fallback_reason,
                "fallback_detail": d.fallback_detail,
                "llm_calls": d.llm_call_count,
                "llm_input_tokens": d.llm_input_tokens,
                "llm_output_tokens": d.llm_output_tokens,
                "elapsed_ms": round(d.elapsed_ms, 1),
                "claims_dropped": d.claims_dropped,
                "drift_flagged": d.claims_drift_flagged,
                "model_claims": claims,
                "capsule_field_bytes": field_bytes(capsule),
            }
        per_task.append(entry)
    if omitted_any:
        # Only reports with excerpts omitted carry this view, so the committed
        # reports are unchanged: facts found in context and claims alone.
        for entry, value in zip(per_task, claims_only, strict=True):
            entry["critical_fact_retention_claims_only"] = value
    with_facts = [t for t in per_task if t["critical_fact_retention"] is not None]
    with_refs = [t for t in per_task if t["recall"] is not None]
    claims = sum(t["model_claims"] for t in per_task)
    flagged = sum(t["drift_flagged_claims"] for t in per_task)
    answered = [t for t in per_task if t["baseline_bytes"] > 0 and t["selected_refs"]]
    report = {
        "schema_version": SCHEMA_VERSION,
        "dataset_version": corpus["dataset_version"],
        "task_count": len(per_task),
        "metrics": {
            "critical_fact_retention": _mean(
                [t["critical_fact_retention"] for t in with_facts]
            ),
            "relevant_recall": _mean([t["recall"] for t in with_refs]),
            "no_match_accuracy": _mean(
                [1.0 if t["no_match_correct"] else 0.0 for t in per_task]
            ),
            **(
                {
                    "critical_fact_retention_claims_only": _mean(
                        [
                            t["critical_fact_retention_claims_only"]
                            for t in per_task
                            if t["critical_fact_retention_claims_only"] is not None
                        ]
                    )
                }
                if omitted_any
                else {}
            ),
            "model_claims": claims,
            "unsupported_claim_rate": round(flagged / claims, 6) if claims else None,
            "mean_capsule_bytes": _mean([float(t["capsule_bytes"]) for t in per_task]),
            "mean_baseline_bytes": _mean(
                [float(t["baseline_bytes"]) for t in answered]
            ),
            "mean_bytes_saved_ratio": _mean(
                [1 - t["capsule_bytes"] / t["baseline_bytes"] for t in answered]
            ),
            "aggregate_compression_ratio": _ratio(
                sum(t["capsule_bytes"] for t in answered if t["selected_source_bytes"]),
                sum(
                    t["selected_source_bytes"]
                    for t in answered
                    if t["selected_source_bytes"]
                ),
            ),
            "mean_compression_ratio": _mean(
                [
                    t["capsule_bytes"] / t["selected_source_bytes"]
                    for t in answered
                    if t["selected_source_bytes"]
                ]
            ),
        },
        "per_task": per_task,
    }
    return report


def level_retriever(
    corpus: dict[str, Any],
    level: int,
    workspace: Path,
    *,
    providers: tuple[Any, Any] | None = None,
    mode: str | None = None,
    semantic_policy: str | None = None,
) -> Retrieve:
    """A retrieval callable over a fresh Vault built from the corpus.

    ``providers`` is an ``(embedding, rerank)`` pair replacing the deterministic
    fakes at Level 1; ``mode`` overrides the request mode (``thorough`` makes
    Level 1 run on every task instead of only when Level 0 asks for it).
    """

    if level not in (0, 1):
        raise ValueError("only Level 0 and Level 1 are available")
    workspace.mkdir(parents=True, exist_ok=True)
    repository = VaultRepository(workspace / "vault.db")
    _store_records(repository, corpus["records"])
    mode = mode or ("fast" if level == 0 else "auto")
    if level == 0:
        level0 = Level0RetrievalService(repository, workspace / "index.db")

        def retrieve0(request: dict[str, Any]) -> Any:
            return level0.retrieve({**request, "mode": mode})

        return retrieve0
    level1 = Level1RetrievalService(
        repository,
        semantic_index_path=workspace / "semantic.db",
        # An explicit provider pair (the real endpoints from the command line):
        # similarity of unrelated text is positive, so Level 1 reorders the lexical
        # candidates only (#103). Without one the deterministic fakes keep "admit".
        semantic_policy=semantic_policy or ("reorder" if providers else "admit"),
        embedding_provider=providers[0]
        if providers
        else DeterministicEmbeddingProvider(),
        rerank_provider=providers[1] if providers else DeterministicRerankProvider(),
    )

    def retrieve1(request: dict[str, Any]) -> Any:
        return level1.retrieve({**request, "mode": mode})

    return retrieve1


def generate_report(
    corpus_path: str | Path,
    level: int,
    workspace: str | Path,
    *,
    providers: tuple[Any, Any] | None = None,
    mode: str | None = None,
    semantic_policy: str | None = None,
) -> dict[str, Any]:
    corpus = load_corpus(corpus_path)
    retrieve = level_retriever(
        corpus,
        level,
        Path(workspace),
        providers=providers,
        mode=mode,
        semantic_policy=semantic_policy,
    )
    # Real providers and non-default modes add timings and fallback reasons:
    # those reports are measurements, not reproducible snapshots.
    report = evaluate(corpus, retrieve, diagnostics=providers is not None)
    report["level"] = level
    if providers is not None or mode is not None:
        report["mode"] = mode or ("fast" if level == 0 else "auto")
    if level == 1 and (providers is not None or semantic_policy is not None):
        report["semantic_policy"] = semantic_policy or (
            "reorder" if providers is not None else "admit"
        )
    if providers is not None:
        report["providers"] = {
            "embedding": f"{providers[0].provider_id} / {providers[0].model_id}",
            "rerank": f"{providers[1].provider_id} / {providers[1].model_id}",
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=default_root() / "corpus.json")
    parser.add_argument("--level", type=int, choices=(0, 1), default=1)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--mode", choices=("fast", "auto", "thorough"))
    parser.add_argument(
        "--semantic-policy",
        choices=("admit", "reorder"),
        help="Level 1: admit semantic hits (default with the fakes) or only reorder "
        "the lexical candidates (default with real providers)",
    )
    parser.add_argument("--embedding-base-url", help="real Level 1 providers (#99)")
    parser.add_argument("--embedding-model")
    parser.add_argument("--embedding-dialect", choices=("openai", "tsumgi"))
    parser.add_argument("--embedding-dimension", type=int)
    parser.add_argument("--rerank-document-bytes", type=int)
    args = parser.parse_args()
    providers = None
    if args.embedding_base_url:
        import os

        from kasane.retrieval.openai_embeddings import level1_providers_from_env

        if not args.embedding_model:
            parser.error("--embedding-base-url needs --embedding-model")
        env = {
            "KASANE_EMBEDDING_BASE_URL": args.embedding_base_url,
            "KASANE_EMBEDDING_MODEL": args.embedding_model,
        }
        # A key or a pinned space id is read from the ambient environment, never
        # from the command line (where it would end up in shell history).
        for name in ("KASANE_EMBEDDING_API_KEY", "KASANE_EMBEDDING_SPACE_ID"):
            if os.environ.get(name):
                env[name] = os.environ[name]
        if args.embedding_dialect:
            env["KASANE_EMBEDDING_DIALECT"] = args.embedding_dialect
        if args.embedding_dimension:
            env["KASANE_EMBEDDING_DIMENSION"] = str(args.embedding_dimension)
        if args.rerank_document_bytes:
            env["KASANE_RERANK_DOCUMENT_BYTES"] = str(args.rerank_document_bytes)
        providers = level1_providers_from_env(env)
    with tempfile.TemporaryDirectory(prefix="kasane-caller-load-") as temp:
        report = generate_report(
            args.corpus,
            args.level,
            temp,
            providers=providers,
            mode=args.mode,
            semantic_policy=args.semantic_policy,
        )
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")


if __name__ == "__main__":
    main()
