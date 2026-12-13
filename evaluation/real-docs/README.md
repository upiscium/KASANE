# Level 2 on real documents (#101)

Everything else in `evaluation/` uses synthetic corpora. This is a trial on **real text**: the public TSUMGI documentation (`docs/*.md` of https://github.com/upiscium/TSUMGI, a public repository), split into one canonical Vault record per `##` / `###` section (507 sections found, 58 dropped as shorter than 200 characters, 449 records; 8 bodies were cut at 3,500 characters). Nothing private was used or sent: no Vault, no `private/*` scope, no non-public repository. The endpoint is the maintainer's own TSUMGI gateway.

Questions (`questions.json`, 11): written by hand from the documents; every fact is a substring of the source text and was checked with `grep`; one question has no answer in the documents (Kubernetes autoscaling). Several facts occur in many documents on purpose (`recommendation-only` in 8). The questions are mine, not a user's: they test whether specific, checkable facts reach the caller, not what users would ask.

Run: `python -m kasane.evaluation.real_docs --docs-dir <TSUMGI docs> --base-url https://tsumgi.arc.upiscium.dev/v1 --model <name> --output <file>`. Output varies between runs; these reports are measurements. Level 0 runs in `fast`, Level 2 in `thorough` with `level2_policy="always"`, task text on, 512-character window, 30 s deadline. The reports keep every claim the model wrote with its cited records and per-claim drift terms; each run also wrote a hash-chained run log, verified (11 records, chain intact).

## Results (11 questions, one run per model)

| | Level 0 | Level 2, `qwen3-4b-instruct-2507` | Level 2, `qwen3.8-27b` |
| --- | ---: | ---: | ---: |
| Fact retention (needle in the capsule text) | 0.483 | 0.600 | 0.700 |
| Expected document among the refs | 0.909 | 0.727 | 0.909 |
| Mean capsule bytes | 2,780 | 3,641 | 3,260 |
| Mean time per question (service-measured / wall clock) | 0.03 s | 9.4 s / 9.4 s | 22.7 s / 25.8 s |
| Answered by Level 2 | - | 9 of 11 | 10 of 11 |
| Fallbacks to Level 0 | - | 2 `level2_invalid_output` | 1 `level2_deadline` |
| Model claims / with a drift flag | - | 32 / 6 | 33 / 9 |

An earlier 4B run of the same questions gave retention **0.70** (9 answered, 2 invalid output, drift 0.22). Both runs used temperature 0: the output of the small model on real text is **not stable between runs**, so a single run is weak evidence.

A third model, `qwen3.8-flash-next-coder` ([report](report-qwen3.8-flash-next-coder.json); a first run was lost to a network outage and discarded, this is the second), **produced no usable Level 2 answer on any of the 11 questions**: 5 times the response text was empty, 2 times it was cut by the output limit (`level2_invalid_output` x7), and 4 times the 30 s deadline passed (`level2_deadline`). Every question fell back to the Level 0 capsule (retention 0.483, the same as Level 0). It appears to be a model that spends its output budget before writing the answer, so it cannot serve as the Librarian under this request format; this says nothing about its quality for other work, and the cause was not examined further.

## Reading the claims against the source

I read every claim against its cited record (for the verifiable ones by `grep` on the source text). Findings:

1. **4B: 2 of 32 claims were wrong in the same run, both about direction (q01).** It wrote "the first step in transitioning to development mode is to verify the exact configured GPU UUID set" and "the transition is rejected if an existing development or unrelated GPU process is present". Both are steps of the **opposite** transition (development to TSUMGI); the first step of TSUMGI to development is requesting `DRAINING`. The cited record is the right document but the wrong subsection. In the first 4B run a **false absence claim** also appeared ("the request structure does not specify required headers or payloads beyond authentication and capability"; the document does specify required fields).
2. **27B: no claim I could verify was wrong (0 of 33).** Its q03/q04 claims say "the evidence does not specify the request body schema / the error code": true of the evidence it was shown, misleading as an answer, because the record does contain them.
3. **The 512-character window is the main cause of misses.** q03 and q04 (required embedding fields, the 409 error) have retention 0.0 at both levels and for both models: the facts sit beyond the first 512 characters of the section the model sees, so the model either cannot state them or writes an absence claim. Level 0 misses them too (it returns excerpts of the same length).
4. **Drift flags do not catch these errors.** The direction-reversed claims carried **no** flag. The flags that fired were on faithful claims: "Workers that exceed the configured TTL are marked OFFLINE and cannot claim new work" is verbatim from the source and was flagged for `cannot` because the sentence lies beyond the excerpt window. Flags measure "words not in the shown excerpt", not "wrong".
5. **Fact retention overstates quality.** Needle-in-capsule counts a fact as retained when it appears anywhere in the capsule text, including evidence excerpts: in the first 4B run q01 scored 1.0 with the same wrong claims (its needles appeared in an evidence excerpt), in the second run 0.0.
6. **Retrieval can get worse at Level 2.** For q10 (enrollment steps) the 4B capsule held three deployment records instead of the host-contract section Level 0 had found (retention 1.0 to 0.0); the likely cause is the model's query rewrite, which I did not check in the run log. The 4B hit rate is 0.727 against 0.909 for Level 0; the 27B equals Level 0.
7. **No-match (q11) is not answered "no" at either level.** Both return three unrelated records (lexical overlap on "configuration", "kubernetes"); Level 2 wrote true statements from the non-goals sections ("TSUMGI is not a Kubernetes replacement"), which is more useful than empty but is not a clean no-match.
8. **Time:** the 27B averages 22.7 s per question as measured by the service (25.8 s by wall clock) and one question hit the 30 s deadline (q10); the 4B averages 9.4 s. For two 27B questions the wall clock exceeds the service-measured time: q06 by 3.0 s and **q07 by 31.3 s (22.2 s measured, 53.5 s wall)**. The service's own measurement stayed within the 30 s limit; the extra time was spent outside the timed region (before the request starts or after the answer is built, for example while the run-log record was written) and I did not find the cause. It happened while the gateway host's name resolution was failing intermittently, so a host stall is possible but not shown. Treat the 27B timings as a lower bound.

## Notes on the reports

- The two committed reports were produced before two small fixes to the harness (capsule size counted in UTF-8 bytes, a `corpus` block with the section counts). In these reports `capsule_bytes` counts characters, which equals bytes except for the few multi-byte characters in some headings (for example an arrow), so the byte figures above are accurate to within a few bytes; the corpus counts are given in the text above. A new run records both.
- `expected_file_hit` is an exact match on the file part of the reference (`/name/`), not a prefix test.

## Verdict

On real documents Level 2 **raises how many required facts reach the caller** (0.60 to 0.70 against 0.48) but is **not yet reliable enough to recommend beyond opt-in**: the small model makes direction and scope errors that no automatic check flags and is unstable between runs; the large model was faithful here but slow (close to the deadline). The two fixable causes are the 512-character window (with a record-aware choice of excerpt rather than the first characters) and the lack of a check for absence claims. Neither is addressed here.

## Not verified

- No private or user-chosen Vault; one document set (technical documentation, English, well structured); 11 questions written by the same agent that built the harness.
- Two models that worked, one run each (the 4B differs between runs); a third model gave no usable output.
- Only 33 + 32 claims, read by one reader (the agent that ran the trial); an independent reader was not used.
- The 1500-character window and `task` text off were not run on real documents (see `evaluation/caller-load/AB.md` for the synthetic corpus).

## After the query-aware excerpt window (#94)

The model used to see the first 512 characters around the *first* place a query term occurs; it now sees the window that covers the most distinct query terms (`kasane.retrieval.excerpt.best_window`), and the capsule's evidence is that same text (capped at the schema's 512 characters), so a claim traces to text the caller can read. Same questions, one run per model ([4B](report-excerpt-window-qwen3-4b-instruct-2507.json), [27B](report-excerpt-window-qwen3.8-27b.json); no network failures in either):

| | 4B before | 4B after | 27B before | 27B after |
| --- | ---: | ---: | ---: | ---: |
| Fact retention | 0.600 | 0.500 | 0.700 | 0.750 |
| Expected document among the refs | 0.727 | 0.636 | 0.909 | 0.909 |
| Mean capsule bytes | 3,641 | 4,262 | 3,260 | 3,649 |
| Answered by Level 2 | 9 | 9 | 10 | 11 |
| Claims with a drift flag | 6 / 32 | 4 / 28 | 9 / 33 | 2 / 41 |

What changed, read against the source:

- **27B q03 (required embedding fields) is now answered correctly and completely** (`x_tsumgi_input_type`, `x_tsumgi_embedding_space_id`, the `409 embedding_space_mismatch` rule); before, retention was 0.0 and it wrote "the evidence does not specify". This is the case the window was meant to fix.
- **The drift flags became meaningful.** Before, they fired on faithful claims whose sentence lay outside the shown excerpt (27B 9 of 33); now the claim and the capsule evidence are the same text (2 of 41). They are still only a word check.
- **q04 is not fixed**: the 27B still writes "the evidence does not specify the error code" for the question whose window selection does not reach the `409` sentence; the term overlap with the query ("embedding space id") ranks other stretches higher. Absence claims remain a problem.
- **Errors without a flag remain.** The 4B again describes the opposite transition for q01 ("the transition to development mode requires exact GPU UUID validation..." is the development-to-TSUMGI step), and the 27B states for q01 that the *first* step of the TSUMGI-to-development transition is waiting for the active job to finish (it is the fourth; the first is requesting `DRAINING`). Neither carries a drift flag.
- **Size grew** because the capsule now carries up to 512 characters per evidence item instead of 320 (+17% for the 4B, +12% for the 27B here). 4B numbers are noisy between runs (retention 0.50 against 0.60 and 0.70 in earlier runs).

## After shorter `unresolved` notes (#112)

The capsule's note for what the Librarian could not find is now one short item (`missing`, at most 200 characters, each handle cut to 48 characters) instead of one long item per handle ([`docs/level-2-librarian.md`](../../docs/level-2-librarian.md)). The change touches only that note, so the question here is whether anything got worse on real documents. Same 11 questions, `qwen3-4b-instruct-2507`, run once on `main` (`783d8ee`, [before](report-before-shorten-unresolved-qwen3-4b-instruct-2507.json)) and once with the change ([after](report-shorten-unresolved-qwen3-4b-instruct-2507.json)), one after the other, both without provider failures:

| 4B, 11 questions | Before | After |
| --- | ---: | ---: |
| Fact retention | 0.500 | 0.600 |
| Expected document among the refs | 0.636 | 0.636 |
| Answered by Level 2 | 9 | 10 |
| Fallbacks to Level 0 | 2 (`level2_invalid_output`) | 1 (`level2_invalid_output`) |
| Model claims / with a drift flag | 29 / 5 | 33 / 3 |
| Claims that state an absence (text pattern, read by hand) | 1 (q11, true) | 1 (q11, true) |
| Mean capsule bytes | 4,308 | 4,363 |

No regression: the absence claims, the expected-document rate and the retention did not get worse. The differences in retention (0.5 to 0.6), in the answered count (9 to 10) and in the mean bytes (+55; one more question was answered at Level 2, and a Level 2 capsule is larger than the Level 0 one it replaces) are the run-to-run variation of the 4B that this README already notes; they are not an effect of the change. Real-document capsules are dominated by the evidence (about 4 KB), so a saving of 100-250 bytes in `unresolved` is below that noise here.

The same pair of runs with `qwen3.8-27b` ([before](report-before-shorten-unresolved-qwen3.8-27b.json), [after](report-shorten-unresolved-qwen3.8-27b.json); a first attempt of the "after" run was discarded because another job was using the same model on the gateway and every question hit the 30 s deadline): the two runs are identical in everything that matters: fact retention 0.750 and 0.750, expected document 0.909 and 0.909, all 11 questions answered at Level 2 in both, 41 claims with 2 drift flags in both, no absence claim beyond the true one; the mean capsule is 3,649 bytes before and 3,610 after (-39: on these questions the Librarian listed few missing handles).

## After condensing the context (#117)

`condense_context` leaves out context sentences that the claims already say (`evaluation/caller-load/AB.md`, "Context without the claims' repeats"). Same 11 questions, one run per model ([4B](report-condense-context-qwen3-4b-instruct-2507.json), [27B](report-condense-context-qwen3.8-27b.json)); "before" is the committed #112 report for the 27B ([report-shorten-unresolved-qwen3.8-27b.json](report-shorten-unresolved-qwen3.8-27b.json)) and, for the 4B, a run of `main` made the same day.

| | 27B before | 27B after | 4B before (same day) | 4B after |
| --- | ---: | ---: | ---: | ---: |
| Fact retention | 0.750 | 0.750 | 0.500 | 0.600 |
| Expected document among the refs | 0.909 | 0.909 | 0.636 | 0.636 |
| Mean capsule bytes | 3,610 | 3,365 | 4,259 | 4,152 |
| Answered by Level 2 | 11 | 11 | 9 | 10 |
| Model claims / drift-flag rate | 41 / 0.049 | 41 / 0.049 | 29 / 0.172 | 33 / 0.091 |

- **27B: the same answers, 7% smaller.** All 11 per-question retentions are identical, the claims and drift flags are unchanged, and the four absence-style claims ("does not specify ...") are present in both reports. Each question's capsule is 100-370 bytes smaller.
- **4B: not comparable.** The small model's output differs between runs even at temperature 0 (10 answered against 9, 33 claims against 29), so the 0.5 to 0.6 and 4,259 to 4,152 differences are mostly the model, not the change. Nothing in the 4B run shows a regression, and nothing shows a gain either.
- The run log keeps the model's full context; only the capsule's is condensed.

## Final run before GA (0.2.0, 2026-12-13)

One regression run of `qwen3.8-27b` on `main` after #134 (`condense_context` edge cases) and #137 (read scopes), same 11 questions, public TSUMGI docs ([report](report-ga-qwen3.8-27b.json); 449 records, no provider failures, run log chain intact):

| | Level 0 | Level 2 (27B) | 27B after #117 |
| --- | ---: | ---: | ---: |
| Fact retention | 0.483 | 0.750 | 0.750 |
| Expected document among the refs | 0.909 | 0.909 | 0.909 |
| Mean capsule bytes | 2,791 | 3,417 | 3,365 |
| Answered by Level 2 | - | 11 of 11 | 11 of 11 |
| Model claims / drift-flag rate | - | 41 / 0.049 | 41 / 0.049 |
| Mean time per question | 0.03 s | 22.5 s | - |

Nothing got worse: retention, document hit rate, claim count and drift rate are identical to the #117 run. The capsule is 52 bytes larger, and Level 0 is 11 bytes larger, so the small difference is most likely the document set (the TSUMGI docs moved on since the earlier runs), not the code. One run, one model, one reader.

**Still not measured:** a user-chosen or private Vault. The harness never reads a Vault, and sending private knowledge to an endpoint is the owner's decision; this stays an open limitation of the GA release.
