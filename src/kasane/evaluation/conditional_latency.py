"""Latency benchmark for Level 0 retrieval over many conditional records (#58).

Builds synthetic canonical Vaults of N records (deterministic for a given
size and seed) and measures end-to-end ``Level0RetrievalService.retrieve``
latency for three scenarios:

- ``unconditional``: every record is unconditional (the baseline);
- ``mixed_no_context``: half the records carry conditions, no request context;
- ``mixed_context``: the same Vault, request carries a matching ``context``.

Run: ``python -m kasane.evaluation.conditional_latency --sizes 1000 10000``.
The first retrieval of a Vault builds the derived lexical index, so
``cold_ms`` includes that build only for the first scenario measured on a
Vault (``unconditional`` and ``mixed_no_context``); for ``mixed_context`` it
is a warm-index first call. Percentiles cover warm runs.
"""

from __future__ import annotations

import argparse
import copy
import json
import platform
import random
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from kasane.evaluation.level0 import TEST_TOKENIZER_ID, _store_records
from kasane.retrieval.service import Level0RetrievalService
from kasane.vault.repository import VaultRepository

VOCABULARY = [f"w{index:03d}" for index in range(200)]
QUERY = "benchmarkmarker"
CONTEXT = {"language": "python", "framework": "flask", "environment": "dev"}

_CONDITIONS: list[tuple[dict[str, Any], list[dict[str, Any]]]] = [
    ({"language": "python"}, []),
    ({"language": {"in": ["python", "go"]}}, [{"environment": {"in": ["prod"]}}]),
    (
        {
            "all_of": [
                {"language": "python"},
                {"any_of": [{"framework": "flask"}, {"framework": "django"}]},
            ]
        },
        [{"environment": "prod"}, {"all_of": [{"ci": True}, {"mode": "dry-run"}]}],
    ),
    ({"framework": "rails"}, []),
    ({}, [{"environment": "dev"}]),
]


def generate_records(
    count: int, *, conditional: bool, seed: int = 0
) -> list[dict[str, Any]]:
    """Deterministic synthetic fixture records (every record matches QUERY)."""

    rng = random.Random(seed)
    records: list[dict[str, Any]] = []
    for index in range(count):
        words = " ".join(rng.choice(VOCABULARY) for _ in range(40))
        record: dict[str, Any] = {
            "knowledge_ref": f"vault://global/bench/rec-{index:06d}",
            "knowledge_type": "guidance",
            "title": f"Benchmark record {index}",
            "body": f"{QUERY} {words}",
            "tags": [],
            "status": "canonical",
        }
        if conditional and index % 2 == 0:
            applies, counters = _CONDITIONS[(index // 2) % len(_CONDITIONS)]
            record["applies_when"] = copy.deepcopy(applies)
            record["counterconditions"] = copy.deepcopy(counters)
        records.append(record)
    return records


def _request(context: dict[str, Any] | None) -> dict[str, Any]:
    request: dict[str, Any] = {
        "schema_version": "0.1",
        "query": QUERY,
        "scope": ["global"],
        "mode": "fast",
        "budget": {"max_tokens": 1800, "max_bytes": 7200, "max_evidence_items": 3},
        "tokenizer": {"id": TEST_TOKENIZER_ID},
        "min_trust": "T3",
    }
    if context is not None:
        request["context"] = context
    return request


def _measure(
    directory: Path,
    name: str,
    records: list[dict[str, Any]],
    contexts: dict[str, dict[str, Any] | None],
    runs: int,
) -> dict[str, Any]:
    repository = VaultRepository(directory / f"{name}.db")
    build_started = time.perf_counter()
    _store_records(repository, records)
    build_s = time.perf_counter() - build_started
    service = Level0RetrievalService(
        repository,
        directory / f"{name}-index.db",
        token_counters={TEST_TOKENIZER_ID: len},
    )
    results: dict[str, Any] = {"build_s": round(build_s, 2)}
    for scenario, context in contexts.items():
        request = _request(context)
        started = time.perf_counter()
        first = service.retrieve(request)  # builds the derived index once
        cold_ms = (time.perf_counter() - started) * 1000
        samples: list[float] = []
        for _ in range(runs):
            started = time.perf_counter()
            service.retrieve(request)
            samples.append((time.perf_counter() - started) * 1000)
        samples.sort()
        results[scenario] = {
            "cold_ms": round(cold_ms, 1),
            "p50_ms": round(statistics.median(samples), 1),
            "p95_ms": round(samples[max(0, int(len(samples) * 0.95) - 1)], 1),
            "selected": first.diagnostics.selected_count,
            "applicability_excluded": first.diagnostics.excluded_applicability_count,
        }
    return results


def run_benchmark(sizes: list[int], runs: int, seed: int = 0) -> dict[str, Any]:
    if runs < 1:
        raise ValueError("runs must be at least 1")
    if any(size < 1 for size in sizes) or len(set(sizes)) != len(sizes):
        raise ValueError("sizes must be unique positive integers")
    report: dict[str, Any] = {
        "schema_version": "conditional-latency-v1",
        "runs": runs,
        "seed": seed,
        "machine": {
            "platform": platform.platform(),
            "python": platform.python_version(),
        },
        "sizes": {},
    }
    with tempfile.TemporaryDirectory(prefix="kasane-bench-") as temp:
        for size in sizes:
            directory = Path(temp) / str(size)
            directory.mkdir()
            baseline = _measure(
                directory,
                "unconditional",
                generate_records(size, conditional=False, seed=seed),
                {"unconditional": None},
                runs,
            )
            mixed = _measure(
                directory,
                "mixed",
                generate_records(size, conditional=True, seed=seed),
                {"mixed_no_context": None, "mixed_context": CONTEXT},
                runs,
            )
            report["sizes"][str(size)] = {
                "build_s": {
                    "unconditional": baseline["build_s"],
                    "mixed": mixed["build_s"],
                },
                "unconditional": baseline["unconditional"],
                "mixed_no_context": mixed["mixed_no_context"],
                "mixed_context": mixed["mixed_context"],
            }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 10000])
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = run_benchmark(args.sizes, args.runs, args.seed)
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")


if __name__ == "__main__":
    main()
