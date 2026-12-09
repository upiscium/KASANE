# Level 2: Agentic Librarian — design record

Status: **approved by the owner** (decisions below, Issue #79), including the task-text question (settled by the A/B in `evaluation/caller-load/`). Implementation is #72 (see "Implementation status" below).

**Implementation status:** slice 1 (Plan / Retrieve / Assess, `librarian.py`), slice 2a (Compose, capsule assembly, fallbacks, wiring: `level2.py`, `Level1RetrievalService`) the OpenAI-compatible provider, the task-text A/B (#85) and the run log with `kasane-admin librarian-log` (#88) are in. Sub-queries use lexical retrieval only for now. A reported conflict does not degrade the capsule: all evidence was delivered, so `status` stays `complete` with `terminal_reason: conflict` and a `conflicting_evidence` item; a conflict hidden because one side did not fit adds an `l2-conflict-hidden` item and marks the capsule `degraded`. With the default policy `needed`, a `thorough` request whose lower-level result is already complete and unresolved-free stays at that level (Level 2 "may" start there, it is not required). Evidence selection: the capsule shows the evidence behind the claims first (in order of first citation) and then the rest by rank; candidates the model did not cite and that do not fit are not counted as lost. `Level1RetrievalService(level2_policy="always")` makes `thorough` requests always go through Level 2 (used by the evaluation); the default `"needed"` runs Level 2 only when the lower level left something unresolved. A reply may carry a code fence or a few stray trailing quote characters; the object itself is still validated strictly.

Level 2 is an optional, LLM-assisted step that spends model compute so the caller does not have to: it rewrites or decomposes a query, judges whether the evidence is sufficient and consistent, and writes a compact, **evidence-cited** capsule within the caller's token budget. It gains no Knowledge authority (#3).

## What exists and what changes

- The retrieval contract already lets `auto` and `thorough` reach Level 2, and the capsule already carries `retrieval.level` (0–2), the escalation `path` (`[0,1,2]` for Level 2), `unresolved` items of kind `insufficient_evidence` / `conflicting_evidence`, and the typed claim arrays `critical_facts`, `constraints`, `pitfalls`. **No schema change is needed.**
- Level 1 already defines the failure convention Level 2 follows: a provider/index/internal failure returns the lower level's result with an explicit `fallback_reason`; the capsule never claims a level it did not complete. The returned capsule keeps the level and path of the result actually returned (for example `[0]` or `[0,1]`), never a Level 2 path; `fallback_reason` is internal diagnostics only (it is not a capsule field), so a caller can tell a fallback happened only by the lower level in `retrieval.level` and `retrieval.path`.
- New: an `LLMProvider` protocol (chat completions, declared capabilities, bounded timeout), parallel to `EmbeddingProvider` and `RerankProvider`, with identity/response validation and a scripted fake.

## Pipeline

```text
request (mode auto|thorough)
  Level 0/1 result  ──sufficient & consistent──▶ return it unchanged
        │ no (auto) / start here (thorough)
        ▼
  1 PLAN     LLM: query → {rewritten_query, sub_queries[≤3]}     (no knowledge text)
  2 RETRIEVE deterministic Level 0/1 per sub-query, eligibility-gated, union bounded
  3 ASSESS   LLM: bounded excerpts → {sufficient, conflicts[], missing[]}; ≤1 extra RETRIEVE round
  4 COMPOSE  LLM: excerpts → {context, claims[] each citing evidence ids}
  5 VALIDATE deterministic: drop uncited/unsupported claims; budget fit; build capsule
        ▼
  capsule level 2, path [0,1,2]   (or the lower-level result + fallback_reason)
```

1. **Plan.** Input is the caller's query and optional `task`/`context` fields, never knowledge text. Output must be a JSON object with at most 3 sub-queries of bounded length. Rewriting only adds search handles; it cannot widen `scope`, `min_trust` or the conditions `context`.
2. **Retrieve.** Every sub-query goes through the existing deterministic path, so scope, lifecycle, freshness, trust floor and conditional eligibility (`docs/conditions.md`) are enforced exactly as for Levels 0/1. The LLM never sees an ineligible record and cannot nominate a reference that retrieval did not return. The candidate union is capped (default 12) and ranked deterministically.
3. **Assess.** The LLM sees bounded excerpts (at most 512 characters each, after the retriever's own bound) and reports sufficiency, pairs of conflicting evidence ids, and missing information. If Assess lists missing information, **one more deterministic retrieval round** runs on those queries (no extra LLM call: the three calls are Plan, Assess and Compose; default caps: 2 retrieval rounds, 3 LLM calls per request; the configuration accepts 1..5 rounds and 2..10 calls so a misconfiguration cannot run away). When retrieval finds no eligible record, Assess is skipped (nothing to judge) and the caller reports insufficient evidence. The extra round is skipped once the deadline has passed. Unresolved conflicts become `conflicting_evidence` items listing both knowledge refs; missing information becomes **one** short `insufficient_evidence` item (`missing`, #112): at most 200 characters, listing the model's search handles each cut to 48 characters at a word boundary with an ellipsis; the signal (the item, `terminal_reason: insufficient_evidence`, the status) is the same as before, only the wording shrinks, and the full handles stay in the run log (`assessment.missing`). A conflict is never silently resolved in favour of one side.
4. **Compose.** The LLM writes `context` and claims. Each claim must cite at least one evidence id from the selected set.
5. **Validate (deterministic).**
   - **Structural rule (hard):** a claim is kept only if it cites at least one evidence id that exists in the selected set. Uncited claims and claims citing unknown ids are dropped and counted; if any claim was dropped, an `insufficient_evidence` item records it.
   - **Wording is free.** The model may paraphrase, merge and reorder; there is no verbatim-span requirement. Instead, the change is **recorded** (see "Run record"): each claim is stored next to the excerpts it cites, together with a deterministic **flag** listing numbers, negation words and scope terms that appear in the claim but not in any cited excerpt. Flagged claims are kept, and the flag is part of the record and of the diagnostics, so a reader can find exactly where wording drifted from the evidence.
   - Counter-conditions of selected records are still rendered by the deterministic rule from #42 and are not left to the LLM.
   - If no valid composition remains, return the lower level's result with `fallback_reason`.
   - The capsule is then measured by the existing budget accountant; over-budget output degrades by dropping claims in rank order, then evidence, and ends `degraded` or `failed` exactly as at Levels 0/1.

## Boundaries (what the Librarian may not do)

- No promotion, deprecation, archival or editing of any record; Level 2 is read-only against the Vault. Suggestions (duplicates, relations, revalidation) are out of scope for this record and, if added, are advisory output only.
- No new references, provenance, scope or trust labels: those come from retrieval and the trust policy, never from model text.
- No tool use: the model is given no tools, only a system message and delimited data.
- The model's output is untrusted input: it is parsed as JSON against a fixed schema, size-bounded, and every field is validated before use.

## Prompt-injection posture

Knowledge bodies and excerpts are data that may contain instructions. Mitigations: instructions live only in the system message; excerpts are wrapped in labelled delimiters that the validator also refuses inside model output; the model has no tools and no way to reach another record; the post-validation above means an injected instruction can at worst change wording (which is recorded and flagged when it drifts from the cited excerpts), not forge a citation or a reference. Prompts, excerpts and responses are never logged; diagnostics carry counts only.

## Privacy and responsibility

Level 2 sends knowledge text to the configured LLM endpoint: query and task text in Plan, excerpts of eligible records in Assess and Compose. **Excerpts may come from `private/*` and other restricted namespaces, and they leave the KASANE process.** The endpoint is configured by the operator (the user), not by KASANE:

- KASANE does not decide whether an endpoint is local or external, and it does not filter private knowledge out of what it sends.
- **The user is responsible for judging whether the configured endpoint is external and whether private knowledge may be sent to it.** Configure Level 2 only with an endpoint you accept receiving the knowledge that retrieval can select; restrict scopes (request `scope`, server default scopes) if some namespaces must never be sent.
- The operator documentation and the startup log state which endpoint and model identity is in use. Level 2 is off until a provider is configured.

## Run record (a change log, like Git history)

Every Level 2 run that reaches the model appends one immutable record to a **separate append-only run log** (kept beside the Vault; never canonical knowledge and never part of the capsule; it cannot be rebuilt, so back it up with the Vault). The point is traceability, not restriction: a reader can reconstruct what the Librarian saw and what it wrote.

A record holds: run id and timestamp; provider id, model id, caps and timeouts in force; the request digest and mode; per round the Plan output (rewritten query, sub-queries) and the candidate refs with their Vault revisions and excerpt hashes; the Assess verdict (conflicts, missing); the composed `context` and each claim with its cited evidence ids, the cited excerpt hashes and its drift flag; claims dropped and why; LLM call count and reported tokens; the outcome (`level2` used, or the `fallback_reason`).

- The caller's request is stored as a digest only, but the model's **rewritten query, sub-queries and `missing` handles** are stored as text; they are derived from the caller's query and task text, so treat the log as containing paraphrases of what callers asked. The log path is the operator's choice (`KASANE_LIBRARIAN_LOG`, `--log`) and is not confined to the Vault directory: keep it on local storage (the lock is `flock`, which is not reliable on NFS) with the same permissions as the Vault.
- Excerpt **text** is not copied into the log (hash and `ref@revision` are enough to fetch it from the Vault); the log therefore does not duplicate private knowledge, but it does contain model-written text derived from it, so it carries the same sensitivity as the Vault and lives beside it.
- Records are linked in a hash chain (each stores the digest of the previous one), so edits or deletions are detectable, similar to Git history. Retention and pruning are an operator decision; pruning is explicit and itself recorded.
- A reader command (`kasane-admin librarian-log`) lists and shows runs and verifies the chain. `list [--limit N]` (newest first), `show RUN_ID`, `verify` (exit 1 on any problem) and `prune --before DATE [--yes]` (dry run unless `--yes`); `--log PATH` overrides the default location. The server writes to `<vault>.librarian-log.jsonl` unless `KASANE_LIBRARIAN_LOG` names another file. A run that never reached the model writes nothing; a failure to write the log never changes the capsule and is reported as `run_log_error` in the diagnostics. The record's run id is `librarian_run_id` in the diagnostics.

## Budget and cost

- LLM-written text counts toward the capsule budget exactly like other text. `max_output_tokens` per call is derived from the remaining capsule budget and the provider cap.
- Level 2 starts only when needed: in `auto`, when the Level 1 result is not `complete`, has `unresolved` items, or has conflicting evidence; in `thorough`, directly (still no escalation if Levels 0/1 are already sufficient).
- Caps (configurable, owner-approved defaults): 3 LLM calls, 2 retrieve rounds, 12 candidates, and a **whole-request deadline of 30 s**; each LLM call's timeout is `min(30 s, remaining time)`, and the remaining time is checked before every step, so no new LLM call or round starts after the deadline. Deterministic work already running (one retrieval round, validation) is not interrupted, so the bound is best-effort by up to one such step. When the deadline is reached the lower level's result is returned with `fallback_reason: level2_deadline`.
- Diagnostics (internal, never in the capsule): LLM call count, input/output tokens when reported, rounds, claims dropped.

## Failure behaviour

| Failure | Result |
| --- | --- |
| Provider unreachable, timeout, `RuntimeError`/`ConnectionError`/`TimeoutError` | Lower-level result, `fallback_reason: level2_provider_failure` |
| Invalid or oversize output, invalid JSON, `finish_reason: length` on a required step | Same, `level2_invalid_output` |
| Missing `chat_completions` capability | Level 2 not attempted, `level2_provider_unavailable`; checked before any call |
| `json_mode` not declared | Level 2 still runs: JSON output is requested in the prompt and always validated by the caller (`validate_llm_response`); only the server-side `response_format` hint is lost |
| Call cap reached before a needed call | Lower-level result, `level2_call_cap` |
| Retrieval found no eligible record | Lower-level result, `level2_no_candidates` |
| The Level 2 capsule does not fit the budget even after degradation | Lower-level result, `level2_budget` |
| Some claims invalid | Not a failure: they are dropped, counted, reported as `insufficient_evidence` (status `degraded`) |
| Internal error | Lower-level result, `level2_internal_failure` |

No model substitution or retry under a different model (consistent with `AGENTS.md`'s rule for configured models).

## Evaluation (links to #71)

Level 2 may be enabled by default only when, on the labelled corpus of #71: the unsupported-claim rate (claims carrying a drift flag) is reported and below the threshold the owner sets; critical-fact retention is not worse than Level 1; the capsule is not larger than Level 1's for equal recall; and caller tokens saved against the no-KASANE baseline are reported. LLM compute and latency per request are reported alongside.

## Decisions

Settled by the owner:

1. **Private knowledge and the endpoint:** the endpoint is the user's configuration; the possibility that private knowledge is sent to it is stated above, and judging whether the endpoint is external and whether private knowledge may be sent rests with the user. KASANE adds no scope filter of its own for this.
2. **Claim wording:** not restricted beyond the structural citation rule; changes are recorded in the run log instead (a change log in the style of Git), with a drift flag per claim.
3. **Caps and deadline:** 3 LLM calls, 2 retrieve rounds, 12 candidates; the whole request is limited to 30 s and each call's timeout is `min(30 s, remaining time)`.
4. **Level 1 provider absent:**
   - `auto` does **not** enter Level 2: the capsule schema fixes the `auto` Level 2 path to `[0,1,2]`, and skipping Level 1 would make the recorded path untrue. The Level 0 result is returned, using the existing diagnostic `level1_provider_unavailable` (the missing piece is the Level 1 provider, not Level 2).
   - `thorough` may start at Level 2 with path `[0,2]` when an LLM provider is configured. Without semantic candidates the candidate coverage is lower; this is recorded in the diagnostics and the run record.
   - Without an LLM provider Level 2 is never attempted (`level2_provider_unavailable`).
5. **Run log retention:** unbounded by default (records are small; the real size per run is measured from the first runs, and the warning thresholds are configurable). A warning is logged at 1 GiB or 100,000 records. The only deletion is the explicit `kasane-admin librarian-log prune --before <date> --yes`, which appends a prune record holding the digest of the last pruned record; the next run record chains from the prune record, so the hash chain stays contiguous and verifiable.

6. **Use of the caller's `task` text as Plan input: enabled by default** (decided after the A/B, Issue #85). On the caller-load corpus with `qwen3-4b-instruct-2507` it lifted fact retention and recall on the ambiguous queries at the default window (retention 0.83 to 1.00, recall 0.67 to 0.92), lowered the drift-flag rate and was not slower; at a 1500-character window it made no difference. The text sent is `task.summary` and `task.repository`. Switch it off with `LibrarianConfig(plan_uses_task=False)` or `KASANE_LEVEL2_PLAN_USES_TASK=0`.
7. **Excerpt window: default stays 512 characters.** 1500 characters doubled retention on long bodies (0.28 to 0.56) but cost about a third more time and 1.7x the input tokens, and raised the drift-flag rate: an opt-in for Vaults with long records (`KASANE_LEVEL2_EXCERPT_CHARS`, 128..4000). Numbers and caveats (one model, 18 tasks): [`evaluation/caller-load/AB.md`](../evaluation/caller-load/AB.md).

Level 2 trims the evidence that no claim cites, aiming at the lower level's capsule size for the same request (#92, measured in bytes; cited evidence and claims are never dropped for size, so it can still be larger: on the caller-load corpus about 1,990 B against 1,510 B, down from 2,560 B; see `evaluation/caller-load/AB.md`).

**Verdict after the second model and the real-document trial (#101): opt-in only.** A second model (`qwen3.8-27b`) was run on all four A/B conditions (retention 0.917 at 1500 characters, `evaluation/caller-load/AB.md`), and Levels 0 and 2 were run on 449 sections of real documentation with 11 hand-written questions (`evaluation/real-docs/README.md`). On real text Level 2 raised fact retention (0.60 with `qwen3-4b-instruct-2507` and 0.70 with `qwen3.8-27b`, against 0.48 for Level 0), but:

- the 4B model wrote claims that were wrong about *direction* (the steps of the opposite transition) and, in one run, a false absence claim, and its output differed between two runs at temperature 0; the drift flags did not catch these and fired on faithful claims whose sentence lay beyond the 512-character excerpt window;
- both models missed facts that sit beyond the first 512 characters of a section (the model then either omits them or writes "the evidence does not specify"), so the window, and how the excerpt is chosen, is the main limit;
- a third model (`qwen3.8-flash-next-coder`) gave no usable answer at all (empty or cut-off responses, deadlines), so not every model on the gateway can serve as the Librarian;
- the 27B was faithful in what could be verified but slow (22.7 s on average, one request over the 30 s limit) and the capsule is still larger than Level 0's (#94).

Open before a general recommendation: a record-aware excerpt (not the first characters), a check for absence claims, the capsule size (#94), and a trial on a Vault of the owner's choice read by someone other than the author of the harness.

## Implementation slices

1. Provider adapter for OpenAI-compatible chat completions (#68, minimal first).
2. A minimal labelled corpus and the caller-load metrics (#71).
3. `Level2Librarian` behind `Level1RetrievalService`: Plan/Retrieve/Assess with the scripted fake; deterministic validation module with its own tests.
4. Compose + capsule assembly + budget degradation; fallback markers; diagnostics; the run log and `kasane-admin librarian-log`.
5. The A/B run for the task-text switch, then the owner's decision; enable by configuration only.

## Excerpt window (#94)

The Librarian sees, per record, the window of at most `excerpt_chars` characters (two of them are the `…` markers where the record is cut) that covers the most distinct query terms (whole words of three characters or more; ties go to more occurrences, then to the earliest; `kasane.retrieval.excerpt`), instead of the first characters around the first hit. The capsule's evidence for a Level 2 answer is the same text (a window longer than the schema's 512 characters is cut to its densest 512 characters for the capsule), so a claim traces to text the caller can read and the drift flags compare like with like. Measured effect (single runs, `evaluation/real-docs/README.md` and `AB.md`): a fact that sat late in a long section is now found (27B, required embedding fields), the 27B's drift-flag rate on real documentation fell from 0.27 to 0.05, and the capsule grew by 5-17% because each evidence item may now carry 512 characters instead of 320. What it does not fix: absence claims for facts the window still misses, errors in direction or order that no word check flags, and the capsule size (#94 is not met: about 2,100 bytes against 1,500 for Level 0; the evidence is 30% and `unresolved` 15% of a Level 2 capsule).

## Evidence by reference (#106)

The request option `evidence_detail: "reference"` makes the Level 2 capsule omit the excerpts of evidence that a claim cites (`assemble_level2`, `_omit_cited_excerpts`); evidence that no claim cites and evidence in a reported conflict keep theirs. The default is unchanged. Why it is opt-in: with the excerpt gone, the claim cannot be checked against text in the capsule, and #101 showed that claims can be wrong where nothing flags them. Drift flags stay available in the diagnostics and the run log (they compare against the text the model saw), not from the capsule. Numbers: `evaluation/caller-load/AB.md`.

## Context without the claims' repeats (#117)

The Compose call writes a `context` and claims, and the context mostly restates the claims. `condense_context` (`level2.py`) removes, deterministically and after the claims that fit the budget are known, every context sentence whose terms the claims already carry: at least 60% of its terms (words cut to five letters, character pairs for Japanese and Chinese) **and** all of its numbers (compared whole, `3.5`), negations, modal and scope words (`only`, `unless`, `except`, `always`, `must`, `may`, `should`, `can`, `all`, `any`, `each`, `every` and similar), and a sentence must negate wherever the claim closest to it does. An ellipsis (`...`, `…`) does not end a sentence. Two accepted limits (#130), both on the side of keeping more: the five-letter stem lets different words that share their first five letters (`private`, `privacy`) count as one term, which can only drop a sentence whose other terms, numbers and negations the claims also carry; and a Japanese or Chinese marker is matched as a substring (`ず` inside `ずっと`), which keeps a sentence the claims may in fact cover. A sentence with something new stays whole; with no claims nothing is removed; a context that was only a repeat becomes `""`. It is a rule in the assembly, not a prompt change (a shorter-claims prompt made things worse, #92). The run log still holds the model's full context. Measured (`evaluation/caller-load/AB.md`): the context fell from 280 to 177 bytes per Level 2 task and the capsule from 1,699 to 1,646 bytes (`reference`; 1,967 to 1,895 by default) with retention and recall unchanged; real documentation with the 27B: the same retention per question and 7% smaller. **The target of #117 (at most Level 0's 1,506 bytes) is not met**: 140 bytes (9%) remain in `reference` mode. Cutting the remaining context by length would close about half of that but loses facts that only the context carried (retention 0.844 to 0.823 at 200 characters), so it was not adopted.
