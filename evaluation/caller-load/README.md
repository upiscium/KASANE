# Caller-load evaluation (#71)

Issue #3's top goal is to offload the **caller's** context and reasoning cost. The Level 0/1 evaluations (`evaluation/level0`, `evaluation/level1`) measure recall, precision and capsule size; this one measures what the caller actually receives and keeps. It is also the corpus for the Level 2 A/B on the `task` text ([`docs/level-2-librarian.md`](../../docs/level-2-librarian.md), decision 6).

Reproduce: `uv run python -m kasane.evaluation.caller_load --level 0 --output evaluation/caller-load/report-level0.json` (and `--level 1`). Reports contain no timings, so they are byte-reproducible.

## Corpus (`corpus.json`)

Synthetic: 19 canonical records and 18 tasks. Short records carry several checkable facts (numbers, negations, exceptions); three long runbooks bury 3-4 critical facts in filler text, so excerpt-bounded retrieval can lose them. Cases: ambiguous queries that only the `task` text disambiguates (`ambiguous_without_task`), a conflicting pair (`conflicting_evidence`), a conditional record with and without a matching `context`, two no-match tasks. Every task lists `critical_facts`, each with `needles` (any one, case-insensitive substring of the capsule text counts).

## Metrics

| Metric | Definition |
| --- | --- |
| `critical_fact_retention` | Mean over tasks that have facts of the share of facts found in the capsule text (context + claims + evidence excerpts) |
| `relevant_recall` | Mean share of expected refs among the selected refs |
| `no_match_accuracy` | Share of tasks answered correctly: a no-match task needs a `failed` capsule with no refs; any other task needs at least one ref |
| `unsupported_claim_rate` | Share of **model-written** claims (ids starting `l2-`) with a drift flag (`kasane.retrieval.drift`: numbers, negations, scope words in the claim but in none of its cited excerpts). `null` until Level 2 writes claims |
| `mean_capsule_bytes` | Serialized capsule size in the compact form the budget accountant measures (no spaces, UTF-8) |
| `mean_baseline_bytes` | Whole bodies a naive keyword reader would receive for the **query alone** (up to 5 matching records; it deliberately ignores the `task` text, a conservative baseline), over tasks that select something |
| `mean_bytes_saved_ratio` | Mean of `1 - capsule / baseline` per task |
| `mean_compression_ratio` | Mean over tasks of `capsule bytes / bodies of the selected refs` (per-task, so short records weigh as much as long ones) |
| `aggregate_compression_ratio` | `sum(capsule bytes) / sum(selected body bytes)` over the same tasks |

Reading the numbers: for short records the capsule envelope (schema fields, labels, provenance) is larger than the text it carries, so `mean_bytes_saved_ratio` is negative; the saving shows only for long bodies (t16-t18). The corpus is small and synthetic: use it to compare variants (levels, the task-text switch), not as an absolute quality claim.

## Baselines (deterministic fake providers)

| Metric | Level 0 | Level 1 |
| --- | ---: | ---: |
| `critical_fact_retention` | 0.822917 | 0.78125 |
| `relevant_recall` | 0.958333 | 0.916667 |
| `no_match_accuracy` | 1.0 | 1.0 |
| `mean_capsule_bytes` | 1505.5 | 1531.8 |
| `aggregate_compression_ratio` | 0.974 | 0.762 |

The long runbooks (t16-t18) retain only 25-33% of their critical facts at Level 0 because the capsule carries bounded excerpts; that is the gap Level 2's evidence-preserving compression targets. `report-level0.json` and `report-level1.json` hold the per-task detail; a test fails if they drift from the code.

## Level 1 with a real provider (#99)

The baselines above use deterministic fake providers. [`level1-real-tsumgi-dual-notes-v1.json`](level1-real-tsumgi-dual-notes-v1.json) is the same corpus at Level 1 with the TSUMGI embedding space `dual-notes-v1` (1024 dimensions, `KASANE_RERANK_DOCUMENT_BYTES=300` because of the gateway's 128-token item limit, embedding-based cosine rerank), mode `thorough` so that Level 1 runs on every task. It is a **measurement** (it carries timings and the provider identity), not a reproducible snapshot; reproduce with `python -m kasane.evaluation.caller_load --level 1 --mode thorough --embedding-base-url <url> --embedding-model dual-notes-v1 --embedding-dialect tsumgi --rerank-document-bytes 300 --output <file>`.

| Condition (same corpus, 18 tasks) | Fact retention | Recall | No-match accuracy | Mean capsule bytes |
| --- | ---: | ---: | ---: | ---: |
| Level 0 (committed) | 0.823 | 0.958 | 1.00 | 1,506 |
| Level 1, fake providers, `auto` (committed) | 0.781 | 0.917 | 1.00 | 1,532 |
| Level 1, fake providers, `thorough` | 0.656 | 0.792 | 1.00 | 1,569 |
| **Level 1, real provider, `thorough`** | **0.766** | **0.792** | **0.89** | 1,987 |

All 18 tasks reached Level 1 (no fallback); mean time 4.0 s per task.

Reading it:

- **Level 1 with the real provider is not better than Level 0 on this corpus**: retention 0.77 against 0.82, recall 0.79 against 0.96, and the capsule is a third larger. It is better than the fake providers in the same mode (0.66 / 0.79).
- **It never answers "no match".** The two no-match tasks (t14, t15) each returned three refs (no-match accuracy 0.89). The design drops a semantic hit with a score of zero ("not evidence"); a real embedding gives unrelated text a positive cosine (0.4 to 0.7 here), so nothing is ever dropped and the capsule always holds the top three records.
- **A single cutoff does not separate the cases.** Per task, the best relevant score and the best irrelevant score overlap (t01: relevant 0.531, irrelevant up to 0.705; t16: 0.395 against 0.561; t17: 0.488 against 0.639; t10: 0.619 against 0.634). A global minimum score would lose relevant records or keep irrelevant ones.
- Level 0 stays the better default on this corpus; `auto` only reaches Level 1 when Level 0 asks for it, which is why the committed `auto` numbers are closer to Level 0.

Caveats: 18 tasks, synthetic, one embedding model, rerank documents cut to 300 bytes (the shortened text can hide the discriminating sentence in the long runbooks t16-t18), one run (the provider is deterministic, so repeats would not estimate variance). What would change the picture and was not tried: a native rerank model (a cross-encoder scores relevance, not similarity), a larger rerank document, a task-specific threshold, using Level 1 only to reorder Level 0 candidates (never to add or keep unrelated ones).
