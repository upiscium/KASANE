# Conditional retrieval latency (#58)

Reproduce: `uv run python -m kasane.evaluation.conditional_latency --sizes 1000 10000 --runs 20 --output evaluation/conditional-latency/report.json`

`report.json` holds one run (data generation is deterministic; timings are not). Each record matches the query lexically, so every retrieval loads all N records and evaluates eligibility (scope, freshness, conditions) for each; only the eligible ones are ranked. Half the records in the `mixed` Vault carry conditions (simple, `in`, nested `all_of`/`any_of`, counter-conditions). Machine: see `report.json` (a single Linux machine; numbers are comparative, not absolute). 20 warm runs per scenario; `cold_ms` includes building the derived index only for the first scenario run on a Vault (`unconditional`, `mixed_no_context`); for `mixed_context` it is a warm-index first call, so it is not comparable.

| N | scenario | p50 ms | p95 ms |
| ---: | --- | ---: | ---: |
| 1,000 | unconditional (baseline) | 61.1 | 63.3 |
| 1,000 | mixed, no context | 70.1 | 78.5 |
| 1,000 | mixed, matching context | 71.8 | 75.0 |
| 10,000 | unconditional (baseline) | 440.0 | 674.8 |
| 10,000 | mixed, no context | 451.1 | 525.9 |
| 10,000 | mixed, matching context | 445.7 | 718.6 |

**Conclusion:** at 10,000 records the conditional case (p95 718.6 ms) is within 2x of the unconditional baseline (674.8 ms), and p50 differs by about 1%. The 10k p95 values are noisy (baseline p95 is 1.5x its own p50). No optimization is needed; none was made. Latency is dominated by loading all records and evaluating eligibility, which conditions add little to (per-record validation is cached). Retrieval at 10,000 records takes roughly 0.45 s regardless, which is a separate scalability concern (not conditional-specific).
