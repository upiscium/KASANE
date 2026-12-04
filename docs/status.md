# Status against Issue #3

Issue #3 is the architectural parent. This page maps each of its requirements to the implementation and the evidence behind it, and names the follow-up Issue for every gap. Update it when a gap closes.

Evidence levels: **unit** = automated tests only; **real client** = also exercised through a real MCP client; **doc only** = designed or documented, not implemented; **none** = not started.

## Product goal and retrieval levels

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| Offload the caller's context/reasoning cost; return the smallest sufficient representation, not raw chunks | Partial | unit | Capsule returns bounded excerpts only (`docs/level-0-retrieval.md`); whether caller load actually drops is unmeasured: #71 |
| Level 0: namespace/metadata filtering, FTS, deterministic scoring/truncation, no LLM | Done | unit, real client | `src/kasane/retrieval/`, `evaluation/level0/`; conditions (#42), latency at 10k records measured (#58) |
| Level 1: candidate set, then embedding/reranker, irrelevant candidates dropped before the caller | Done (fakes only) | unit | `semantic_candidates.py`, `rerank.py`, `evaluation/level1/`; only deterministic fake providers exist: #68 |
| Level 2: query decomposition/rewrite, iterative retrieval, contradiction / insufficient-evidence detection, evidence-preserving compression, capsule synthesis | Partial: Plan/Retrieve/Assess, Compose, assembly and wiring implemented and run end to end against real models (qwen3-4b-instruct-2507 and qwen3.8-27b); the A/B settled the task-text and window defaults; run log open | unit; real endpoint (A/B on a synthetic corpus) | `librarian.py`, `level2.py`, `evaluation/caller-load/AB.md`, `docs/level-2-librarian.md`; run log #88. A Level 2 capsule is currently larger than a Level 0 one | `docs/architecture.md` levels table, schema allows level 2; design #67, implementation #72 |
| `auto` escalates from a low level only when needed | Partial | unit | Level 0 to Level 1 to Level 2 implemented in `Level1RetrievalService`; `auto` reaches Level 2 only with Level 1 providers, which the CLI does not configure yet (#82) |
| Librarian boundary: may suggest, never promote/rewrite canonical/alter ACL/invent provenance | Not started | doc only | Boundary stated in #3; to be fixed in the design record: #67 |

## Providers

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| Optional Librarian; Vault Core and Level 0 work without an LLM | Done | unit | No LLM dependency in core |
| Separate `EmbeddingProvider`, `RerankProvider`, `LLMProvider` | Partial | unit | The first two exist as protocols with fakes; `LLMProvider` missing: #67 |
| OpenAI-compatible endpoints as main target, with capability declaration (embeddings, chat_completions, responses, rerank); local and hosted swappable | Not started | none | #68 |

## Context Capsule

| #3 requirement | Status | Evidence | Reference |
| --- | --- | --- | --- |
| `context`, `critical_facts`, `constraints`, `pitfalls`, `unresolved`, `knowledge_refs`, evidence, retrieval level and budget | Done at the contract level | unit | `schemas/context-capsule.schema.json` has `budget` and `retrieval` (mode, level, path, terminal reason); `critical_facts` stays empty until a deterministic rule or Level 2 fills it |
| No unbounded raw top-k chunks | Done | unit | Evidence is capped by `max_evidence_items` and excerpt length |
| Compression keeps negations, numbers, scope, exceptions; claims trace to evidence | Partial | unit | Counter-conditions are rendered as claims linked to knowledge refs (#42); general compression is Level 2: #72 |

## Knowledge representation and storage

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| Provenance, verification, freshness, lifecycle, scope on every record | Done | unit | `docs/vault-core.md` |
| Transactional local store as canonical state; append-only event log | Done | unit | `src/kasane/vault/` |
| Lexical index required for Level 0; vector index derived and rebuildable; vector DB never canonical | Done | unit | Derived indexes rebuilt from the Vault (`index.py`, `semantic_index.py`) |
| OKF as portable import/export representation | Not started | doc only | Preservation boundary documented; no import/export: #70 |

## Namespaces, isolation and trust

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| Namespaces `global/project/research/private` | Done | unit | Logical URIs and scope selectors (`docs/architecture.md`) |
| Per-agent-identity read/write/promotion scopes | Partial | unit | Write scopes and per-writer identity exist (`--write-scope`, `--actor`); promotion is human-only at the top tier (`docs/trust.md`); read scopes are caller-chosen and `private/*` only labels: #69 |
| Tiered trust, corroboration, human approval only at the top tier (parent #40) | Done (acceptance of #40 not re-audited) | unit | `docs/trust.md`, `kasane-admin` |

## Integration and evaluation

| #3 requirement | Status | Evidence | Reference / follow-up |
| --- | --- | --- | --- |
| HTTP/MCP agent integration | Partial | unit; real client for stdio retrieval with `context` (#57) | stdio MCP (#38, #44); Streamable HTTP with annotations (#64); gateway integration (#65). Not verified: Claude Code as client, write tools with a real agent |
| Evaluation: caller context tokens, caller-side triage effort, recall, critical-fact retention, unsupported-claim rate, compression loss, latency, Librarian cost | Partial | unit | Recall/precision/MRR/no-match/size and conditional latency exist (`evaluation/`); the rest are not measured: #71 |
| Planned phases 1-5 (Vault, request, capsule contracts, Level 0, Level 1) | Done | unit | |
| Phase 6 token-budgeted compression, phase 7 Level 2 | Not started | none | #72 |
| Phase 8 OpenAI-compatible adapters | Not started | none | #68 |
| Phase 10 ACL / multi-vault / hardening | Partial | none | #69; multi-vault not planned |

## Non-goals (checked)

Git commit/PR as a Knowledge write path, Vector DB as canonical storage, mandatory LLM, automatic canonical promotion by the Librarian, returning large raw chunks, and model-specific Knowledge schemas are not present in the implementation.

## Open items in other areas

- #40 (trust model) and #3 stay open as parents; this page does not close either.
- Not verified anywhere: write tools with a real agent, `context` values given as arrays through a real agent, Claude Code as an MCP client.
- Retrieval over 10,000 records takes about 0.45 s irrespective of conditions (`evaluation/conditional-latency/`); a separate scalability concern.
