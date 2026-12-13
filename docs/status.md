# Status against Issue #3

Issue #3 is the architectural parent. This page maps each of its requirements to the implementation and the evidence behind it, and names the follow-up Issue for every gap. Update it when a gap closes.

Evidence levels: **unit** = automated tests only; **real client** = also exercised through a real MCP client; **doc only** = designed or documented, not implemented; **none** = not started.

## Product goal and retrieval levels

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| Offload the caller's context/reasoning cost; return the smallest sufficient representation, not raw chunks | Partial | unit; real endpoint (synthetic corpus) | Capsule returns bounded excerpts only (`docs/level-0-retrieval.md`). Measured on the caller-load corpus (19 records, 18 tasks, synthetic; `evaluation/caller-load/`): a Level 0 capsule is about 1.5 KB. Level 2 is about 2.0 KB (down from 2.6 KB with #92), still about 30% larger: #94. Measured in bytes, not tokens, on synthetic data only |
| Level 0: namespace/metadata filtering, FTS, deterministic scoring/truncation, no LLM | Done | unit, real client | `src/kasane/retrieval/`, `evaluation/level0/`; conditions (#42), latency at 10k records measured (#58) |
| Level 1: candidate set, then embedding/reranker, irrelevant candidates dropped before the caller | Done; with a real provider the reorder policy matched or beat Level 0 on the synthetic corpus in one run (#99, #103) | unit; real endpoint (caller-load corpus) | `semantic_candidates.py`, `rerank.py`, `openai_embeddings.py`, `evaluation/level1/`, `evaluation/caller-load/README.md` ("Level 1 with a real provider", "reorder policy"). Real embeddings give unrelated text a positive similarity, so admitting semantic hits made Level 1 worse than Level 0 and never answer "no match" (#99); with `semantic_policy="reorder"` (only reorder Level 0's candidates, task text in the rerank query) TSUMGI `dual-notes-v1` gives retention 0.844, recall 0.979, no-match 1.00 against 0.823 / 0.958 / 1.00 for Level 0 in `thorough` mode. One embedding model, synthetic corpus, 18 tasks, one run |
| Level 2: query decomposition/rewrite, iterative retrieval, contradiction / insufficient-evidence detection, evidence-preserving compression, capsule synthesis | Done (opt-in); **not recommended beyond opt-in** (#101) | unit; real endpoint (synthetic corpus, two models; 449 real documentation sections, two models) | `librarian.py`, `level2.py`, `librarian_log.py`, `docs/level-2-librarian.md` (verdict), `evaluation/caller-load/AB.md`, `evaluation/real-docs/README.md`. Plan/Retrieve/Assess/Compose, structural citation rule, drift flags, fallbacks to the lower level, hash-chained run log (#88). Synthetic corpus: retention 0.865-0.917 against 0.823 for Level 0. Real documentation: 0.60 (4B) and 0.70 (27B) against 0.48, but the 4B made direction errors that no check flagged, the window of 512 characters hides facts, the 27B is slow, and drift flags fire on faithful claims. The excerpt window now covers the most query terms and the capsule evidence equals what the model saw (#94: 27B drift rate 0.27 to 0.05, one fact found that was missed); the capsule is still larger than Level 0's (about 2,100 B against 1,500 B). Optional `evidence_detail: reference` (#106) omits the excerpts of cited evidence: 1,817 B against 2,085 B with retention and recall unchanged on the synthetic corpus; shorter `unresolved` notes (#112) and a `context` without the claims' repeats (#117) bring it to 1,646 B (1,895 B by default), still 9% above Level 0's 1,506 B (the rest is claims, `unresolved` and cited evidence); the owner accepted this as the relaxed target of #117, the rest is #127; the claim can then not be checked against text in the capsule. Capsule size: the remaining gap (1,646 B vs 1,506 B) was accepted and #127 closed as not planned (2026-12-12). Open: absence-claim check, direction/order errors that no check flags, a trial on a user-chosen Vault. One reader, one document set, 11 questions |
| `auto` escalates from a low level only when needed | Done (not exercised end to end with real providers) | unit | Level 0 to Level 1 to Level 2 in `Level1RetrievalService`; the MCP server enables Level 1 from `KASANE_EMBEDDING_*` and Level 2 from `KASANE_LLM_*` (#82, #73). `auto` reaching Level 2 through real Level 1 and LLM endpoints together has not been run |
| Librarian boundary: may suggest, never promote/rewrite canonical/alter ACL/invent provenance | Done by construction | unit | `docs/level-2-librarian.md` "Boundaries": Level 2 only writes capsule text, never touches the Vault; every claim must cite evidence (structural rule) and is drift-flagged; each run is recorded. The Librarian is constructed with an LLM provider and a retrieval callable only, never a repository; no test asserts that absence of a write path |

## Providers

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| Optional Librarian; Vault Core and Level 0 work without an LLM | Done | unit | No LLM dependency in core |
| Separate `EmbeddingProvider`, `RerankProvider`, `LLMProvider` | Done | unit | Three protocols (`embeddings.py`, `rerank.py`, `llm.py`) with deterministic fakes and OpenAI-compatible adapters |
| OpenAI-compatible endpoints as main target, with capability declaration (embeddings, chat_completions, responses, rerank); local and hosted swappable | Partial | unit; real endpoint (TSUMGI: chat, embeddings) | `openai_llm.py`, `openai_embeddings.py`, `http_json.py`, `docs/llm-provider.md`, `docs/embedding-provider.md`: chat completions, embeddings (plain and TSUMGI dialect), embedding-based rerank and a declared native `/rerank`; capabilities are checked before Level 1 uses a provider. **Not implemented:** the `responses` API (reserved name only). **Not verified:** a real API key, a native rerank endpoint, a local Ollama-style endpoint |

## Context Capsule

| #3 requirement | Status | Evidence | Reference |
| --- | --- | --- | --- |
| `context`, `critical_facts`, `constraints`, `pitfalls`, `unresolved`, `knowledge_refs`, evidence, retrieval level and budget | Done | unit | `schemas/context-capsule.schema.json` has `budget` and `retrieval` (mode, level, path, terminal reason); Level 2 fills `context` and the claim fields (`critical_facts`, `constraints`, `pitfalls`, each claim citing evidence); Level 0 and 1 leave `critical_facts` empty except for rendered counter-conditions |
| No unbounded raw top-k chunks | Done | unit | Evidence is capped by `max_evidence_items` and excerpt length |
| Compression keeps negations, numbers, scope, exceptions; claims trace to evidence | Partial | unit; real endpoint (synthetic corpus) | Counter-conditions are rendered as claims linked to knowledge refs (#42). Level 2 claims must cite evidence and carry a drift flag listing the numbers, negations or scope words that occur in the claim but in none of its cited excerpts (`drift.py`; a flag, not a verdict). Critical-fact retention is measured (0.865, one model, 18 synthetic tasks); not measured on real knowledge |

## Knowledge representation and storage

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| Provenance, verification, freshness, lifecycle, scope on every record | Done | unit | `docs/vault-core.md` |
| Transactional local store as canonical state; append-only event log | Done | unit | `src/kasane/vault/` |
| Lexical index required for Level 0; vector index derived and rebuildable; vector DB never canonical | Done | unit | Derived indexes rebuilt from the Vault (`index.py`, `semantic_index.py`) |
| OKF as portable import/export representation | Decided: not pursued for now (#70, 2026-12-09; merged as #136, a documentation-only change) | doc only | Preservation boundary documented in `docs/vault-core.md`, with the decision, the reasons and what a future Task must specify (format and version, export, import into a fresh Vault, a verified round trip); no import/export code or command exists (`okf` is only a `source_type` label). Reopen on a concrete interchange need |

## Namespaces, isolation and trust

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| Namespaces `global/project/research/private` | Done | unit | Logical URIs and scope selectors (`docs/architecture.md`) |
| Per-agent-identity read/write/promotion scopes | Partial | unit | Write scopes and per-writer identity exist (`--write-scope`, `--actor`); promotion is human-only at the top tier (`docs/trust.md`); Read scopes (#69, #137): `--read-scope` / `KASANE_READ_SCOPES` limit what one server **instance** serves, at Level 0, 1 and 2 (a record outside never reaches an index, embedding provider, reranker or LLM) and in the intake tools; a request naming a selector outside them is refused whole (`docs/trust.md` "Read scopes per server instance", `src/kasane/scopes.py`, `tests/test_read_scopes.py`). **Not implemented:** read scopes per calling agent (the limit is per instance, so separating agents means one instance per scope set) and promotion scopes (promotion stays the human approval step and is not limited by read scopes). Not covered: the Vault file, derived indexes, the Level 2 run log and `kasane-admin`. **Not verified:** a scoped instance with a real MCP client or behind the RITSU gateway |
| Tiered trust, corroboration, human approval only at the top tier (parent #40) | Done (acceptance of #40 not re-audited) | unit | `docs/trust.md`, `kasane-admin` |

## Integration and evaluation

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| HTTP/MCP agent integration | Partial | unit; real client for stdio retrieval with `context` (#57) | stdio MCP (#38, #44); Streamable HTTP with annotations and `/health` (#64); RITSU gateway stack and compose file (#65, `docs/ritsu.md`, `deploy/ritsu/`); image build, registration in a running RITSU, read and write calls through the gateway and the gateway-set client identity (`X-Ritsu-Client`, RITSU #50) verified on an acceptance VM (#100, 2026-12-06), and the merged stack re-checked on a clean Docker host with `deploy/ritsu/acceptance.py --direct` (2026-12-07). Claude Code 2.1.329 (stdio, temp Vault, 2026-12-12) called `kasane_retrieve`, `kasane_propose` (self-verify and out-of-scope writes refused) and array `context` values (any-element semantics as in `docs/conditions.md`); a single loopback process on the synthetic fixture held about 70 rps with no errors (p95 766 ms at concurrency 50), and 130 concurrent proposals raised no sqlite errors. **Not verified:** Claude Code over HTTP or the gateway, `kasane_corroborate` / `kasane_report_outcome` with a real agent, Level 1/2 under load, a soak (the production RITSU stack was set up by the owner, 2026-12-13, without a recorded acceptance run) |
| Evaluation: caller context tokens, caller-side triage effort, recall, critical-fact retention, unsupported-claim rate, compression loss, latency, Librarian cost | Partial | unit; real endpoint (synthetic corpus) | Recall/precision/MRR/no-match/size and conditional latency (`evaluation/`); caller-load metrics (#71): critical-fact retention, recall, drift-flag rate (a proxy for unsupported claims), capsule bytes; A/B (#85): time, LLM calls and tokens per run. **Not measured:** caller-side triage effort and caller context in real tokens, any of it on real (non-synthetic) knowledge |
| Planned phases 1-5 (Vault, request, capsule contracts, Level 0, Level 1) | Done | unit | |
| Phase 6 token-budgeted compression, phase 7 Level 2 | Done (Level 2 opt-in) | unit; real endpoint | Budget degradation in capsule assembly (`level2.py`); Level 2 as above |
| Phase 8 OpenAI-compatible adapters | Done except `responses` | unit; real endpoint (smoke) | See Providers |
| Phase 10 ACL / multi-vault / hardening | Partial | unit | Per-instance read scopes (#69, #137); per-agent read/promotion scopes not implemented; multi-vault not planned |

## Non-goals (checked)

Git commit/PR as a Knowledge write path, Vector DB as canonical storage, mandatory LLM, automatic canonical promotion by the Librarian, returning large raw chunks, and model-specific Knowledge schemas are not present in the implementation.

## Open items in other areas

- #40 (trust model) and #3 stay open as parents; this page does not close either (the owner decides).
- Level 1 reranks with embedding cosine similarity (`EmbeddingReranker`), which is the path in use on TSUMGI. The native `/rerank` adapter exists but is checked against a mock only (2026-12-12): no endpoint serves it, and it stays a feature request (#138), not a gap. Not verified anywhere: evaluation on a user-chosen or private Vault (public TSUMGI documents only; final run 2026-12-13 in `evaluation/real-docs/README.md`). The owner reported the production RITSU stack as set up on 2026-12-13 (no acceptance output recorded).
- Retrieval over 10,000 records takes about 0.45 s irrespective of conditions (`evaluation/conditional-latency/`); a separate scalability concern.

## Audit of #40 (trust model)

Each item of the Issue's decisions and work breakdown against the implementation (audited 2026-12-05; evidence level: unit, plus real-client retrieval for #57):

| #40 item | Status | Where |
| --- | --- | --- |
| Tiers T0-T3 mapped onto Vault statuses; only T3 (`canonical`) needs a human | Done | `docs/trust.md`, `kasane.trust.policy` (a pure function that never sets `canonical`) |
| Independence counted per `(actor, session)`; author never counts for their own content; `model` recorded, cross-model independence configurable | Done | `TrustPolicyConfig` (`require_distinct_models`) |
| Corroboration instead of semantic dedup in core; `kasane_propose` returns similar knowledge | Done | `kasane_propose` lists related knowledge (score >= 0.25) and near duplicates (>= 0.5) |
| Demotion and archive rules | Done, **differs from the Issue text** | Issue: below canonical two unresolved failures archive. Implemented: a verified record is demoted to candidate after two failures and archived after a second failed trial (`docs/trust.md`); canonical behaves as specified (1 failure: revalidation requested, 2: deprecated) |
| Human actions: Approve, Reject, audit and emergency stop; no Refine | Done | `kasane-admin approve / reject / events / freeze / unfreeze / block / quarantine / queue / reconcile`; no refine action exists |
| Review queue shows every T2 candidate and nothing else | Done (CLI) | `kasane-admin queue` |
| Web review UI | Done (#98, #114, #118, #119, #122, #123): `kasane-admin web`, a standing service with a user name and password login (salted scrypt hash, N=2^17, in a file beside the Vault, set with `kasane-admin web-password`; an older file keeps its parameters until the password is set again), dark theme, `Referrer-Policy: same-origin` (a browser sends `Origin: null` under `no-referrer`), `Secure` login cookie behind TLS, server-rendered, no JavaScript, CSRF + Host check + per-address sign-in throttle, approve and reject only; compose profile `review` | `docs/trust.md` "Web page for the approval queue", `src/kasane/admin_web.py`, `src/kasane/admin_auth.py`, `tests/test_admin_web.py`, `tests/test_admin_auth.py`. Running on the Vault host behind the LAN proxy with TLS; the owner signed in and approved an item in a real browser after #119 (2026-12-08, reported by the owner). Follow-ups closed (unit evidence; not re-checked in a real browser): #128 (#135: at most 2 concurrent password hashes; a sign-in that finds both busy waits up to 3 s, then gets 503 with `Retry-After`, not counted by the throttle; `tests/test_admin_web.py`), #129 (#133: the RITSU compose file reads `KASANE_REVIEW_COOKIE_SECURE` and `KASANE_PROXY_IP` from `.env`, and `kasane-admin web` accepts `KASANE_ADMIN_COOKIE_SECURE=1`; `tests/test_ritsu_stack.py`, `tests/test_admin.py`; not run on the production host), #130 (#134, Level 2 `condense_context`: an ellipsis no longer ends a sentence, modal words and negation polarity are compared; two limits accepted on the keep-more side, five-letter stem collisions and substring matching of Japanese/Chinese markers, see `docs/level-2-librarian.md`; `tests/test_level2.py`) |
| #39 agent intake and signals | Done | `kasane_propose`, `kasane_corroborate`, `kasane_verify`, `kasane_report_outcome` |
| #41 trust-labelled retrieval, `min_trust` | Done | `docs/trust.md` "Retrieval" |
| #42 conditional retrieval | Done | `docs/conditions.md`, `kasane-admin conditions-audit` |
| Default Vault data path under `KASANE_*` | Done | `KASANE_DATA_ROOT` (`src/kasane/vault/config.py`) |
| Known weaknesses stated (declared identity, repetition is not correctness, shared model, prompt-injection persistence) | Done in docs; **not mitigated beyond what the Issue lists** | `docs/trust.md`; behind a gateway the actor can come from a gateway-set header (`--trusted-identity-header`), not verified against a real RITSU |

Result: every item of #40 is implemented (the Web review UI since #98); one rule (demotion below canonical) intentionally differs from the Issue's wording and is documented. Closing #40 is the owner's decision.
