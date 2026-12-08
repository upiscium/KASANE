# Level 2 A/B: task text and excerpt window (#85)

Question (docs/level-2-librarian.md, decision 6): should the Plan call see the caller's `task` text, and how much of each record should the model see? Corpus `caller-load-1` (19 records, 18 tasks, see [`README.md`](README.md)), mode `thorough`, `level2_policy="always"`, OpenAI-compatible endpoint without `response_format`, temperature 0, one run per condition (two earlier runs of the same condition gave identical numbers). Raw reports: [`ab-qwen3-4b-instruct-2507.json`](ab-qwen3-4b-instruct-2507.json) / [`.md`](ab-qwen3-4b-instruct-2507.md) and [`ab-qwen3.8-27b.json`](ab-qwen3.8-27b.json) / [`.md`](ab-qwen3.8-27b.md). Regenerate with `python -m kasane.evaluation.librarian_ab` (output varies a little between runs; timings always do).

## Results

`qwen3-4b-instruct-2507` (all four conditions):

| Condition | Fact retention | Recall | Drift-flag rate | Mean / p95 time | Capsule bytes | Fallbacks |
| --- | ---: | ---: | ---: | --- | ---: | --- |
| Level 0 (baseline) | 0.823 | 0.958 | - | - | 1,506 | - |
| Level 1 (baseline) | 0.781 | 0.917 | - | - | - | - |
| task off, 512 chars | 0.823 | 0.917 | 0.118 | 6.7 s / 10.2 s | 2,692 | 1 insufficient, 1 invalid output |
| **task on, 512 chars** | **0.865** | **0.979** | **0.065** | **5.5 s / 9.2 s** | 2,502 | 1 insufficient, 2 invalid output |
| task off, 1500 chars | 0.875 | 0.958 | 0.152 | 9.0 s / 13.7 s | 2,962 | 1 invalid output, 2 no valid claims |
| task on, 1500 chars | 0.875 | 0.958 | 0.175 | 7.3 s / 11.5 s | 2,686 | 2 invalid output, 2 no valid claims |

`qwen3.8-27b` (512-character window only):

| Condition | Fact retention | Recall | Drift-flag rate | Mean / p95 time | Capsule bytes | Fallbacks |
| --- | ---: | ---: | ---: | --- | ---: | --- |
| task off, 512 chars | 0.865 | 0.958 | 0.000 | 16.3 s / 30.1 s | 2,488 | 2 deadline, 2 no valid claims |
| task on, 512 chars | 0.865 | 0.958 | 0.000 | 16.4 s / 30.1 s | 2,463 | 2 deadline, 2 no valid claims |

Subsets (fact retention / recall):

| Condition | Ambiguous queries (t01-t04) | Long bodies (t16-t18) | Others |
| --- | --- | --- | --- |
| 4B task off, 512 | 0.833 / 0.667 | 0.278 / 1.0 | 1.0 / 1.0 |
| 4B task on, 512 | 1.000 / 0.917 | 0.278 / 1.0 | 1.0 / 1.0 |
| 4B task off, 1500 | 0.833 / 0.833 | 0.556 / 1.0 | 1.0 / 1.0 |
| 4B task on, 1500 | 0.833 / 0.833 | 0.556 / 1.0 | 1.0 / 1.0 |
| 27B task off, 512 | 1.000 / 0.833 | 0.278 / 1.0 | 1.0 / 1.0 |
| 27B task on, 512 | 1.000 / 0.833 | 0.278 / 1.0 | 1.0 / 1.0 |

"No match" accuracy is 1.0 in every condition (after the fix that keeps a truthful no-match when Level 2 would only find records through a rewritten query).

## Reading

- **Task text:** with the small model at the default window it lifted the ambiguous queries (retention 0.83 to 1.00, recall 0.67 to 0.92), lowered the drift-flag rate and was not slower. At 1500 characters it made no difference for the small model, and none for the large one (which already disambiguates). It never hurt retention or recall. **Adopted by default** (owner decision).
- **Window:** 1500 characters doubled retention on long bodies (0.28 to 0.56) for the small model, at about a third more time, 1.7x the input tokens and a higher drift-flag rate. **Default stays 512**; 1500 is an opt-in.
- **Speed:** the 27B model is about 3x slower and hit the 30 s whole-request deadline on the two long-body tasks (falling back to Level 0 truthfully). The small model fits the deadline comfortably (p95 about 10 s).
- **Capsule size:** a Level 2 capsule is larger than a Level 0 one on this corpus (about 2.5 KB against 1.5 KB) because it carries claims and evidence excerpts. Level 2 improves retention and disambiguation, **not** caller size, yet; shrinking the capsule (for example evidence by reference when a claim already carries the fact) is open.
- **Fallbacks:** the small model sometimes answers in prose instead of JSON (`response is not a JSON object`, 1-2 tasks per condition); the large one never did.

## Caveats

18 tasks, one run per condition: one task is 0.05, so differences of 0.02-0.04 are one or two tasks. Two models, one corpus, synthetic data. Temperature 0 makes repeated runs nearly identical, so repeats do not estimate variance. The 27B model was not run at 1500 characters. Runs interrupted by a DNS failure on the model host were discarded and re-run (the runner now retries provider failures, aborts a condition on a persistent outage and warns in the table); the `level2_deadline` entries for the 27B model are slowness, not an outage, but the table's warning also flags them.

## Capsule size follow-up (#92)

Where the bytes go (`qwen3-4b-instruct-2507`, task on, 512 chars; mean over the tasks answered by Level 2; `capsule_field_bytes` in the A/B diagnostics): Level 2 showed about 3 evidence items per task against 1.9 for Level 0, so **evidence (1,060 B against 654 B) and `knowledge_refs`, not the claims, were the largest part of the difference**; claims and `context` add about 550 B, `unresolved` about 170 B.

Change: the capsule is trimmed to the size of the lower level's capsule for the same request by dropping evidence that no claim cites (from the end); cited evidence and claims are never dropped for size. Same model and condition, before and after (one run each, [`ab-capsule-ceiling-qwen3-4b-instruct-2507.json`](ab-capsule-ceiling-qwen3-4b-instruct-2507.json)):

| | Mean capsule bytes | Fact retention | Recall | Drift-flag rate |
| --- | ---: | ---: | ---: | ---: |
| Level 0 (baseline) | 1,506 | 0.823 | 0.958 | - |
| Level 2 before | 2,556 | 0.865 | 0.979 | 0.065 |
| Level 2 after | 1,994 | 0.865 | 0.979 | 0.094 |

Retention and recall did not move; the drift-flag rate differs by one or two claims (single run, 18 tasks). The capsule is still about 30% larger than Level 0: claims, `context` and `unresolved` are the remaining difference. A prompt asking for shorter claims was tried and **rejected**: it lowered retention (0.844) and raised the drift-flag rate (0.19) while the capsule grew (more, shorter claims).

## Second model at the 1500-character window (#101)

The `qwen3.8-27b` runs above covered only the 512-character window. The two 1500-character conditions were added later ([`ab-qwen3.8-27b-1500.json`](ab-qwen3.8-27b-1500.json) / [`.md`](ab-qwen3.8-27b-1500.md); the first attempt aborted on a network outage and was re-run; no infrastructure failures in the reported run). Note that these runs use the capsule trimming of #92, the 512-character 27B rows above predate it (capsule bytes are not comparable between them).

| Condition (27B) | Fact retention | Recall | Drift-flag rate | Mean / p95 time | Capsule bytes | Fallbacks |
| --- | ---: | ---: | ---: | --- | ---: | --- |
| task off, 512 (earlier run) | 0.865 | 0.958 | 0.000 | 16.3 s / 30.1 s | 2,488 | 2 deadline, 2 no valid claims |
| task on, 512 (earlier run) | 0.865 | 0.958 | 0.000 | 16.4 s / 30.1 s | 2,463 | 2 deadline, 2 no valid claims |
| task off, 1500 | 0.917 | 0.958 | 0.045 | 16.7 s / 28.6 s | 2,416 | 1 insufficient, 1 no valid claims |
| task on, 1500 | 0.917 | 0.958 | 0.045 | 16.1 s / 24.0 s | 2,326 | 1 insufficient, 1 no valid claims |

Long bodies (t16-t18) reach retention 0.556 at 1500 characters, the same as the 4B model; the `task` text again makes no difference for the 27B. The window helps (0.865 to 0.917) and no task hit the deadline this time, but the p95 time (24-29 s) is close to the 30 s limit, and one run per condition cannot separate that from queueing on the gateway.

## Query-aware excerpt window (#94)

[`ab-excerpt-window-qwen3-4b-instruct-2507.json`](ab-excerpt-window-qwen3-4b-instruct-2507.json) / [`.md`](ab-excerpt-window-qwen3-4b-instruct-2507.md): `task-on-512` with the window that covers the most query terms and with the capsule evidence equal to the text the model saw (no network failures). Same model and condition, single runs:

| | Mean capsule bytes | Fact retention | Recall | Drift-flag rate | Level 2 rate |
| --- | ---: | ---: | ---: | ---: | ---: |
| Level 0 (baseline) | 1,506 | 0.823 | 0.958 | - | - |
| Level 2 after #92 (trim uncited evidence) | 1,994 | 0.865 | 0.979 | 0.094 | 0.833 |
| Level 2 with the query-aware window | 2,098 | 0.844 | 0.979 | 0.029 | 0.889 |

The synthetic records are short, so the window rarely differs from the first characters; the capsule grew by about 100 bytes because each evidence item may now be up to 512 characters (before: 320), retention moved by one task's worth (0.021) in the wrong direction, within the noise of one run per condition, and the drift-flag rate fell. Where the window matters is long records: see `evaluation/real-docs/README.md`. Per Level 2 task the capsule is about 2,130 bytes: evidence 611, `unresolved` 305, `context` 287, claims 430, `budget` 219 (a fixed part), `knowledge_refs` 179; claims average 2.4 per task, so a cap on their number would remove little.

## Evidence by reference (#106)

[`ab-evidence-reference-qwen3-4b-instruct-2507.json`](ab-evidence-reference-qwen3-4b-instruct-2507.json) / [`.md`](ab-evidence-reference-qwen3-4b-instruct-2507.md): `qwen3-4b-instruct-2507`, task on, 512-character window, the same code and corpus, the two conditions run one after the other (`--conditions task-on-512 task-on-512-reference`), no provider failures, single run each. In `reference` mode the capsule omits the excerpt of evidence that a model-written claim cites (request option `evidence_detail: "reference"`, [`docs/context-capsule.md`](../../docs/context-capsule.md)).

| | Mean capsule bytes | Fact retention | Retention over context and claims only | Recall | Drift-flag rate | Level 2 rate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Level 0 (baseline) | 1,506 | 0.823 | - | 0.958 | - | - |
| Level 2, excerpts (default) | 2,085 | 0.844 | - | 0.979 | 0.029 | 0.889 |
| **Level 2, evidence by reference** | **1,817** | **0.844** | **0.844** | **0.979** | 0.029 | 0.889 |

- **The acceptance criterion of #106 is partly met:** retention (0.844 against 0.823) and recall (0.979 against 0.958) hold, but the capsule is **1,817 bytes against 1,506 for Level 0: not met** (-13% against the default, still 21% above Level 0).
- Retention does not change because every needle of this corpus is already in the context or the claims (the third column, added for this comparison, counts them without evidence excerpts): the synthetic facts are restated by the claims. On real documents the facts are less often restated (`evaluation/real-docs/README.md`), so this says little about what a caller would keep there.
- Drift flags are computed by the service against the text the model saw, so they are identical in both modes; they cannot be recomputed from a reference capsule.
- Where the rest goes (mean over the 16 tasks answered at Level 2, reference mode, from `capsule_field_bytes`): `unresolved` 305, `context` 279, claims 343, `budget` 219 (fixed; Level 0 has it too), `knowledge_refs` 186, evidence 302 (identifiers and provenance handles; no excerpt left on cited items), `retrieval` 80. The evidence and references together are about 370 bytes smaller than Level 0's. The largest remainder is `unresolved`: the model's "missing" search phrases become `No eligible evidence found for: ...` items of 180 to 290 bytes each, up to three per task (checked on t05, t08, t09). The next levers are a cap or a shorter form for those items and for `context`, which restates the claims; neither is done here.
- Uncited evidence keeps its excerpt in this mode on purpose (it is the only content for that record); in this run it costs little, because the lower-level size ceiling already trims uncited evidence.

## Shorter `unresolved` notes (#112)

[`ab-shorten-unresolved-qwen3-4b-instruct-2507.json`](ab-shorten-unresolved-qwen3-4b-instruct-2507.json) / [`.md`](ab-shorten-unresolved-qwen3-4b-instruct-2507.md): `qwen3-4b-instruct-2507`, task on, 512-character window, both conditions (default and `evidence_detail: reference`), measured with the new code. The "before" numbers come from a run of the same two conditions on `main` (commit `783d8ee`) one after the other with the same command; both runs have no provider failures and the model output was identical in the two runs (claims, context and evidence have the same size in both), so the whole difference is the `unresolved` field.

What changed: the model's "missing information" handles used to become one `insufficient_evidence` item each (`missing-1`..`missing-3`, 180-290 bytes each); they now become **one** item `missing` of at most 200 characters, each handle cut to 48 characters at a word boundary with an ellipsis. The signal (the item, `terminal_reason: insufficient_evidence`, `status`) is unchanged; the full handles stay in the run log.

| | Mean capsule bytes | Fact retention | Recall | `unresolved` per Level 2 task |
| --- | ---: | ---: | ---: | ---: |
| Level 0 (baseline) | 1,506 | 0.823 | 0.958 | 76 |
| Level 2, default, before | 2,085 | 0.844 | 0.979 | 306 |
| Level 2, default, **after** | **1,967** | 0.844 | 0.979 | **177** |
| Level 2, `reference`, before | 1,817 | 0.844 | 0.979 | 306 |
| Level 2, `reference`, **after** | **1,699** | 0.844 | 0.979 | **177** |

- **The acceptance criterion of #112 is not met:** retention and recall hold, but the capsule is **1,699 bytes against 1,506 for Level 0** in the best case (`reference`): 193 bytes (13%) larger. The default mode is 1,967 bytes (31% larger).
- The saving is concentrated where the model listed several handles (t01: 668 to 267 bytes, t03: 634 to 276, t10: 566 to 267). What is left of `unresolved` is mostly the fixed shell of the item (about 105 bytes of JSON structure) plus the note; shortening it further would save at most about 90 bytes on average, not the 193 needed.
- What remains of the gap per Level 2 task (reference mode): `context` 280, claims 425 (critical facts, constraints and pitfalls together), `unresolved` 173, evidence 302. The `context` restates the claims; shortening or dropping it is option 2 of #112 and has not been decided.

## Context without the claims' repeats (#117)

[`ab-condense-context-qwen3-4b-instruct-2507.json`](ab-condense-context-qwen3-4b-instruct-2507.json) / [`.md`](ab-condense-context-qwen3-4b-instruct-2507.md): `qwen3-4b-instruct-2507`, task on, 512-character window, default and `evidence_detail: reference`, measured with the new code. "Before" is the same two conditions on `main` (commit `227300b`, i.e. #112) run the same day with the same command; it reproduced the #112 numbers exactly (1,967 and 1,699 bytes), so the gateway and the model behaved the same.

What changed (`condense_context` in `level2.py`, deterministic, no prompt change): a sentence of the Librarian's `context` is left out when at least 60% of its terms already occur in the claims the capsule carries **and** every number, negation and scope word (`only`, `unless`, `except`, `always`, `must`, `may`, `all`, `any`, `each`, `every`) in it occurs there too; numbers are compared whole (`3.5`, `02:00`); any sentence with something new stays whole; with no claims the context is untouched; a context that only repeats the claims becomes `""` (the schema allows it; `status: failed` already has an empty context). Terms are words cut to five letters (so rotate/rotated/rotation meet), whole numbers, and character pairs for Japanese and Chinese.

| | Mean capsule bytes | Fact retention | Recall | `context` per Level 2 task |
| --- | ---: | ---: | ---: | ---: |
| Level 0 (baseline) | 1,506 | 0.823 | 0.958 | - |
| Level 2, default, before | 1,967 | 0.844 | 0.979 | 280 |
| Level 2, default, **after** | **1,895** | 0.844 | 0.979 | **177** |
| Level 2, `reference`, before | 1,699 | 0.844 | 0.979 | 280 |
| Level 2, `reference`, **after** | **1,646** | 0.844 | 0.979 | **177** |

- **The acceptance criterion of #117 is not met:** retention and recall hold, but the capsule is **1,646 bytes against 1,506 for Level 0** in the best case (`reference`): 140 bytes (9%) larger, down from 193 (13%). The default mode is 1,895 bytes (26% larger, down from 31%).
- `context` fell by 103 bytes per Level 2 task, but the capsule by only 53 (`reference`) and 72 (default): `byte_ceiling` trims the evidence nobody cites until the capsule is no larger than Level 0, so a smaller context lets more of that padding stay (the `evidence` field went from 302 to 334 bytes in `reference` mode). The padding is not needed by the claims; what the ceiling cannot trim is what remains: claims 425, `unresolved` 173, cited evidence, the fixed shell.
- **Why not cut more.** Dropping the whole context would save about 170 more bytes but loses facts that only the context carried: in the 18-task corpus the retention fell from 0.844 to 0.823 (reference) once the remaining context was cut to 200 characters (t10: the backup schedule sits in the context, the claims do not carry it), and to 0.781 at 120 characters. Lowering the share to 0.5 saved about 35 bytes more in the same corpus (no retention change) but is judged too loose for real text: it would drop sentences whose new words are few but meaningful. These variants were single runs; they are not committed.
- Run to run: the model's output is identical between runs at temperature 0 on this gateway (same token counts), so the before/after comparison is exact for this corpus, which is small (18 tasks, 16 answered by Level 2).
