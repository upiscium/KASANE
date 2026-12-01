# Level 2: Agentic Librarian — design record

Status: **proposed**, awaiting owner approval (Issue #67). Implementation is #72; nothing in retrieval calls Level 2 yet. The only code that exists is the provider boundary (`src/kasane/retrieval/llm.py`, `fake_llm.py`).

Level 2 is an optional, LLM-assisted step that spends model compute so the caller does not have to: it rewrites or decomposes a query, judges whether the evidence is sufficient and consistent, and writes a compact, **evidence-cited** capsule within the caller's token budget. It gains no Knowledge authority (#3).

## What exists and what changes

- The retrieval contract already lets `auto` and `thorough` reach Level 2, and the capsule already carries `retrieval.level` (0–2), the escalation `path` (`[0,1,2]` for Level 2), `unresolved` items of kind `insufficient_evidence` / `conflicting_evidence`, and the typed claim arrays `critical_facts`, `constraints`, `pitfalls`. **No schema change is needed.**
- Level 1 already defines the failure convention Level 2 follows: a provider/index/internal failure returns the lower level's result with an explicit `fallback_reason`; the capsule never claims a level it did not complete.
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
3. **Assess.** The LLM sees bounded excerpts (the same excerpt bound as the capsule) and reports sufficiency, pairs of conflicting evidence ids, and missing information. At most one additional Plan/Retrieve round is allowed (hard cap: 2 rounds, 3 LLM calls per request). Unresolved conflicts become `conflicting_evidence` items listing both knowledge refs; missing information becomes `insufficient_evidence`. A conflict is never silently resolved in favour of one side.
4. **Compose.** The LLM writes `context` and claims. Each claim must cite at least one evidence id from the selected set.
5. **Validate (deterministic, authoritative).**
   - A claim is kept only if every cited id exists and every number, negation word (`not`, `never`, `no`, `cannot`, … and their Japanese counterparts) and scope term it contains also occurs in a cited excerpt. Claims failing this are dropped and counted; if any claim was dropped, an `insufficient_evidence` item records it. Paraphrase is allowed only through this guard (strict mode: verbatim spans only; see decisions).
   - Counter-conditions of selected records are still rendered by the deterministic rule from #42 and are not left to the LLM.
   - If no valid composition remains, return the lower level's result with `fallback_reason`.
   - The capsule is then measured by the existing budget accountant; over-budget output degrades by dropping claims in rank order, then evidence, and ends `degraded` or `failed` exactly as at Levels 0/1.

## Boundaries (what the Librarian may not do)

- No promotion, deprecation, archival or editing of any record; Level 2 is read-only against the Vault. Suggestions (duplicates, relations, revalidation) are out of scope for this record and, if added, are advisory output only.
- No new references, provenance, scope or trust labels: those come from retrieval and the trust policy, never from model text.
- No tool use: the model is given no tools, only a system message and delimited data.
- The model's output is untrusted input: it is parsed as JSON against a fixed schema, size-bounded, and every field is validated before use.

## Prompt-injection posture

Knowledge bodies and excerpts are data that may contain instructions. Mitigations: instructions live only in the system message; excerpts are wrapped in labelled delimiters that the validator also refuses inside model output; the model has no tools and no way to reach another record; the post-validation above means an injected instruction can at worst degrade wording, not forge a citation, a reference, or a number. Prompts, excerpts and responses are never logged; diagnostics carry counts only.

## Budget and cost

- LLM-written text counts toward the capsule budget exactly like other text. `max_output_tokens` per call is derived from the remaining capsule budget and the provider cap.
- Level 2 starts only when needed: in `auto`, when the Level 1 result is not `complete`, has `unresolved` items, or has conflicting evidence; in `thorough`, directly (still no escalation if Levels 0/1 are already sufficient).
- Caps (configurable, defaults proposed): 3 LLM calls, 2 retrieve rounds, 12 candidates, per-call timeout 30 s, whole-request deadline 60 s.
- Diagnostics (internal, never in the capsule): LLM call count, input/output tokens when reported, rounds, claims dropped.

## Failure behaviour

| Failure | Result |
| --- | --- |
| Provider unreachable, timeout, `RuntimeError`/`ConnectionError`/`TimeoutError` | Lower-level result, `fallback_reason: level2_provider_failure` |
| Invalid or oversize output, invalid JSON, `finish_reason: length` on a required step | Same, `level2_invalid_output` |
| Missing capability (e.g. JSON mode) | Level 2 not attempted, `level2_provider_unavailable`; checked before any call |
| All claims invalid after validation | Lower-level result, `level2_no_valid_claims` |
| Internal error | Lower-level result, `level2_internal_failure` |

No model substitution or retry under a different model (consistent with `AGENTS.md`'s rule for configured models).

## Evaluation (links to #71)

Level 2 may be enabled by default only when, on the labelled corpus of #71: unsupported-claim rate among emitted claims is 0 after validation; critical-fact retention is not worse than Level 1; the capsule is not larger than Level 1's for equal recall; and caller tokens saved against the no-KASANE baseline are reported. LLM compute and latency per request are reported alongside.

## Decisions for the owner

1. **Default provider and model** for Level 2 (and whether a hosted provider is ever allowed for private scopes). Recommendation: none by default; Level 2 is off until a provider is configured, and `private/*` knowledge is never sent to a non-local endpoint unless explicitly allowed.
2. **Claim wording:** allow guarded paraphrase (recommended) or verbatim spans only.
3. **Caps and deadlines** above (3 calls / 2 rounds / 12 candidates / 30 s / 60 s).
4. **Use of caller `task` text** as Plan input (recommended: yes, it is the caller's own text).
5. **Whether `thorough` may start at Level 2 without a Level 1 provider** (recommended: yes, if a provider is configured).

## Implementation slices (after approval)

1. Provider adapters for OpenAI-compatible chat completions (#68).
2. `Level2Librarian` behind `Level1RetrievalService`: Plan/Retrieve/Assess with the scripted fake; deterministic validation module with its own tests.
3. Compose + capsule assembly + budget degradation; fallback markers; diagnostics.
4. Evaluation hooks and baseline (#71); enable by configuration only.
