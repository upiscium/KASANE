"""A/B evaluation of the Level 2 Librarian (#85).

Settles the open design question (docs/level-2-librarian.md, decision 6): does
the Plan call do better with the caller's ``task`` text?  A second axis, the
excerpt window the model sees, is varied at the same time because it decides
whether facts buried in long records survive.  Every condition runs the same
corpus (``evaluation/caller-load``) through ``Level1RetrievalService`` in
``thorough`` mode with ``level2_policy="always"`` and the same provider.

Model output is not byte-reproducible (and timings never are), so these reports
are measurements, not snapshots: the runner records the model, the settings and
the number of repeats, and tests only cover the machinery with a scripted provider.

Run: ``python -m kasane.evaluation.librarian_ab --base-url URL --model NAME``.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kasane.evaluation.caller_load import (
    default_root,
    evaluate,
    load_corpus,
)
from kasane.evaluation.level0 import _store_records
from kasane.retrieval import Level1RetrievalService
from kasane.retrieval.librarian import LibrarianConfig
from kasane.retrieval.llm import LLMProvider
from kasane.retrieval.openai_llm import OpenAICompatibleLLM
from kasane.vault.repository import VaultRepository

SCHEMA_VERSION = "librarian-ab-v1"
LONG_BODY_PREFIXES = ("t16", "t17", "t18")
# Fallbacks caused by the provider or the network, not by what the model wrote:
# any of these makes a condition's numbers unreliable as a comparison.
INFRASTRUCTURE_FALLBACKS = frozenset(
    {"level2_provider_failure", "level2_deadline", "level2_provider_unavailable"}
)


@dataclass(frozen=True)
class Condition:
    name: str
    plan_uses_task: bool
    excerpt_chars: int
    # "reference" omits the excerpts of evidence a claim cites (#106); the default
    # leaves requests, and so the existing reports, exactly as they were.
    evidence_detail: str = "excerpt"


CONDITIONS = (
    Condition("task-off-512", False, 512),
    Condition("task-on-512", True, 512),
    Condition("task-off-1500", False, 1500),
    Condition("task-on-1500", True, 1500),
)

# Not run by default: measured on request (`--conditions task-on-512-reference`).
EXTRA_CONDITIONS = (Condition("task-on-512-reference", True, 512, "reference"),)

ProviderFactory = Callable[[], LLMProvider]

RETRY_ATTEMPTS = 4
RETRY_DELAY_SECONDS = 15.0
ABORT_AFTER_CONSECUTIVE_FAILURES = 3


class ProviderUnavailable(RuntimeError):
    """The provider kept failing: the rest of the condition would be noise."""


def run_condition(
    corpus: dict[str, Any],
    condition: Condition,
    provider: LLMProvider,
    workspace: Path,
    *,
    sleep: Callable[[float], None] = time.sleep,
    retry_delay: float = RETRY_DELAY_SECONDS,
) -> dict[str, Any]:
    """One pass over the corpus under ``condition``.

    A task whose Level 2 failed because the provider did (``level2_provider_failure``)
    is retried a few times after a pause: a network blip must not decide a
    comparison.  Failures that persist abort the condition
    (:class:`ProviderUnavailable`) instead of recording noise.
    """

    workspace.mkdir(parents=True, exist_ok=True)
    repository = VaultRepository(workspace / "vault.db")
    _store_records(repository, corpus["records"])
    service = Level1RetrievalService(
        repository,
        llm_provider=provider,
        librarian_config=LibrarianConfig(
            plan_uses_task=condition.plan_uses_task,
            excerpt_chars=condition.excerpt_chars,
        ),
        level2_policy="always",
    )

    retries = 0
    consecutive = 0
    extra: dict[str, Any] = (
        {"evidence_detail": condition.evidence_detail}
        if condition.evidence_detail != "excerpt"
        else {}
    )

    def retrieve(request: dict[str, Any]) -> Any:
        nonlocal retries, consecutive
        result = service.retrieve({**request, "mode": "thorough", **extra})
        for _ in range(RETRY_ATTEMPTS - 1):
            if result.diagnostics.fallback_reason != "level2_provider_failure":
                break
            retries += 1
            sleep(retry_delay)
            result = service.retrieve({**request, "mode": "thorough", **extra})
        if result.diagnostics.fallback_reason == "level2_provider_failure":
            consecutive += 1
            if consecutive >= ABORT_AFTER_CONSECUTIVE_FAILURES:
                raise ProviderUnavailable(
                    f"{consecutive} tasks in a row failed after {RETRY_ATTEMPTS} "
                    f"attempts each ({result.diagnostics.fallback_detail})"
                )
        else:
            consecutive = 0
        return result

    report = evaluate(corpus, retrieve, diagnostics=True)
    report["infrastructure_retries"] = retries
    report["condition"] = {
        "name": condition.name,
        "plan_uses_task": condition.plan_uses_task,
        "excerpt_chars": condition.excerpt_chars,
        **extra,
    }
    report["diagnostic_metrics"] = diagnostic_metrics(report["per_task"])
    report["subsets"] = subset_metrics(report["per_task"])
    return report


def diagnostic_metrics(per_task: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Level 2 behaviour: how often it ran, why it fell back, what it cost."""

    rows = [t["diagnostics"] for t in per_task]
    fallbacks: dict[str, int] = {}
    for row in rows:
        if row["fallback_reason"]:
            fallbacks[row["fallback_reason"]] = (
                fallbacks.get(row["fallback_reason"], 0) + 1
            )
    elapsed = sorted(row["elapsed_ms"] for row in rows)
    claims = sum(row["model_claims"] for row in rows)
    flagged = sum(row["drift_flagged"] for row in rows)
    count = len(rows) or 1
    infrastructure = sum(
        count
        for reason, count in fallbacks.items()
        if reason in INFRASTRUCTURE_FALLBACKS
    )
    return {
        "infrastructure_failures": infrastructure,
        "level2_rate": round(sum(1 for r in rows if r["level"] == 2) / count, 6),
        "fallbacks": dict(sorted(fallbacks.items())),
        "mean_llm_calls": round(sum(r["llm_calls"] for r in rows) / count, 3),
        "mean_input_tokens": round(sum(r["llm_input_tokens"] for r in rows) / count, 1),
        "mean_output_tokens": round(
            sum(r["llm_output_tokens"] for r in rows) / count, 1
        ),
        "mean_elapsed_ms": round(statistics.fmean(elapsed), 1) if elapsed else None,
        "p95_elapsed_ms": elapsed[math.ceil(len(elapsed) * 0.95) - 1]
        if elapsed
        else None,
        "model_claims": claims,
        "drift_flagged_claims": flagged,
        "drift_flag_rate": round(flagged / claims, 6) if claims else None,
        "claims_dropped": sum(r["claims_dropped"] for r in rows),
    }


def subset_metrics(per_task: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Retention and recall where the two axes should matter."""

    subsets = {
        "ambiguous_without_task": lambda t: bool(t["ambiguous_without_task"]),
        "long_body": lambda t: t["task_id"].startswith(LONG_BODY_PREFIXES),
        "other": lambda t: (
            not t["ambiguous_without_task"]
            and not t["task_id"].startswith(LONG_BODY_PREFIXES)
        ),
    }
    result: dict[str, Any] = {}
    for name, keep in subsets.items():
        rows = [t for t in per_task if keep(t)]
        retention = [
            t["critical_fact_retention"]
            for t in rows
            if t["critical_fact_retention"] is not None
        ]
        recall = [t["recall"] for t in rows if t["recall"] is not None]
        result[name] = {
            "tasks": len(rows),
            "critical_fact_retention": _mean(retention),
            "relevant_recall": _mean(recall),
        }
    return result


def _mean(values: Sequence[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def run_ab(
    corpus_path: str | Path,
    provider: LLMProvider,
    conditions: Sequence[Condition] = CONDITIONS,
    repeats: int = 1,
    *,
    model: str = "",
    endpoint: str = "",
    previous: dict[str, Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    retry_delay: float = RETRY_DELAY_SECONDS,
) -> dict[str, Any]:
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    corpus = load_corpus(corpus_path)
    report: dict[str, Any] = previous or {
        "schema_version": SCHEMA_VERSION,
        "dataset_version": corpus["dataset_version"],
        "model": model,
        "endpoint": endpoint,
        "repeats": repeats,
        "caveat": "model output and timings vary between runs; these are measurements, not snapshots",
        "conditions": {},
    }
    report.pop("aborted", None)
    for condition in conditions:
        done = report["conditions"].get(condition.name)
        if done and not any(
            d["infrastructure_failures"] for d in done["diagnostic_metrics_by_run"]
        ):
            continue  # already measured cleanly (resume)
        runs: list[dict[str, Any]] = []
        try:
            for _ in range(repeats):
                with tempfile.TemporaryDirectory(prefix="kasane-ab-") as temp:
                    runs.append(
                        run_condition(
                            corpus,
                            condition,
                            provider,
                            Path(temp),
                            sleep=sleep,
                            retry_delay=retry_delay,
                        )
                    )
        except ProviderUnavailable as error:
            report["aborted"] = {"condition": condition.name, "reason": str(error)}
            break
        report["conditions"][condition.name] = {
            "condition": runs[0]["condition"],
            "metrics_by_run": [r["metrics"] for r in runs],
            "diagnostic_metrics_by_run": [r["diagnostic_metrics"] for r in runs],
            "subsets_by_run": [r["subsets"] for r in runs],
            "per_task_first_run": runs[0]["per_task"],
            "infrastructure_retries": sum(r["infrastructure_retries"] for r in runs),
        }
    return report


def render_markdown(
    report: dict[str, Any], baselines: dict[str, dict[str, Any]]
) -> str:
    """A comparison table (means over repeats) with the Level 0/1 baselines."""

    def mean(values: Sequence[Any]) -> float | None:
        numbers = [v for v in values if v is not None]
        return round(sum(numbers) / len(numbers), 3) if numbers else None

    lines = [
        f"# Level 2 A/B: task text and excerpt window (model `{report['model']}`)",
        "",
        (
            f"Corpus `{report['dataset_version']}`, {report['repeats']} run(s) per "
            "condition; means over runs. Model output and timings vary between runs."
        ),
        "",
        "| Condition | Fact retention | Recall | Drift-flag rate | Level 2 rate | Mean time (s) | p95 time (s) | Tokens in/out | Fallbacks |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for name, level in baselines.items():
        m = level["metrics"]
        lines.append(
            f"| {name} (baseline) | {m['critical_fact_retention']} | {m['relevant_recall']} "
            "| - | - | - | - | - | - |"
        )
    for name, cond in report["conditions"].items():
        metrics = cond["metrics_by_run"]
        diag = cond["diagnostic_metrics_by_run"]
        fallbacks: dict[str, int] = {}
        for d in diag:
            for reason, count in d["fallbacks"].items():
                fallbacks[reason] = fallbacks.get(reason, 0) + count
        mean_ms = mean([d["mean_elapsed_ms"] for d in diag])
        p95_ms = mean([d["p95_elapsed_ms"] for d in diag])
        lines.append(
            f"| {name} | {mean([m['critical_fact_retention'] for m in metrics])} "
            f"| {mean([m['relevant_recall'] for m in metrics])} "
            f"| {mean([d['drift_flag_rate'] for d in diag])} "
            f"| {mean([d['level2_rate'] for d in diag])} "
            f"| {round(mean_ms / 1000, 1) if mean_ms is not None else '-'} "
            f"| {round(p95_ms / 1000, 1) if p95_ms is not None else '-'} "
            f"| {mean([d['mean_input_tokens'] for d in diag])}/"
            f"{mean([d['mean_output_tokens'] for d in diag])} "
            f"| {fallbacks or '-'} |"
        )
    if "aborted" in report:
        lines += [
            "",
            (
                f"**Aborted at `{report['aborted']['condition']}`: "
                f"{report['aborted']['reason']}.** "
                "Re-run with `--resume` to measure the remaining conditions."
            ),
        ]
    unreliable = [
        (
            name,
            sum(
                d["infrastructure_failures"] for d in cond["diagnostic_metrics_by_run"]
            ),
        )
        for name, cond in report["conditions"].items()
    ]
    unreliable = [(name, n) for name, n in unreliable if n]
    if unreliable:
        lines += [
            "",
            "**Warning: provider or network failures occurred; these conditions are "
            "not comparable until re-run:** "
            + ", ".join(f"{name} ({n} task runs)" for name, n in unreliable),
        ]
    lines += ["", "## Where the axes should matter (fact retention / recall)", ""]
    lines += [
        "| Condition | Ambiguous queries (t01-t04) | Long bodies (t16-t18) | Others |",
        "| --- | --- | --- | --- |",
    ]
    for name, cond in report["conditions"].items():
        cells = []
        for subset in ("ambiguous_without_task", "long_body", "other"):
            ret = mean(
                [s[subset]["critical_fact_retention"] for s in cond["subsets_by_run"]]
            )
            rec = mean([s[subset]["relevant_recall"] for s in cond["subsets_by_run"]])
            cells.append(f"{ret} / {rec}")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def _load_baselines(root: Path) -> dict[str, dict[str, Any]]:
    baselines: dict[str, dict[str, Any]] = {}
    for level in (0, 1):
        path = root / f"report-level{level}.json"
        if path.exists():
            baselines[f"Level {level}"] = json.loads(path.read_text(encoding="utf-8"))
    return baselines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--json-mode", action="store_true", help="send response_format")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument(
        "--conditions",
        nargs="+",
        choices=[c.name for c in (*CONDITIONS, *EXTRA_CONDITIONS)],
        default=None,
    )
    parser.add_argument("--corpus", type=Path, default=default_root() / "corpus.json")
    parser.add_argument("--output", type=Path, required=True, help="JSON report")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="load --output if it exists and measure only the missing conditions",
    )
    parser.add_argument("--markdown", type=Path, help="comparison table")
    args = parser.parse_args()
    provider = OpenAICompatibleLLM(args.base_url, args.model, json_mode=args.json_mode)
    default_names = {c.name for c in CONDITIONS}
    chosen = [
        c
        for c in (*CONDITIONS, *EXTRA_CONDITIONS)
        if (
            c.name in default_names
            if args.conditions is None
            else c.name in args.conditions
        )
    ]
    previous = None
    if args.resume and args.output.exists():
        previous = json.loads(args.output.read_text(encoding="utf-8"))
    report = run_ab(
        args.corpus,
        provider,
        chosen,
        args.repeats,
        model=args.model,
        endpoint=args.base_url,
        previous=previous,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if args.markdown:
        args.markdown.write_text(
            render_markdown(report, _load_baselines(default_root())), encoding="utf-8"
        )
    print(render_markdown(report, _load_baselines(default_root())), end="")
    if "aborted" in report:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
