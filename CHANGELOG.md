# Changelog

KASANE has no earlier releases. This entry describes the first general-availability
release; the per-Issue record is in `git log`, and the requirement-by-requirement
status is in [`docs/status.md`](docs/status.md).

## 0.2.0 (GA)

### Added

- **Vault Core:** transactional local store as the canonical state, append-only
  event log, provenance, verification, freshness, lifecycle and scope on every
  record (`docs/vault-core.md`).
- **Retrieval:** Level 0 deterministic lexical retrieval; Level 1 embedding
  candidate set with embedding-cosine rerank (native `/rerank` adapter included,
  checked against a mock only); Level 2 opt-in Librarian with evidence-cited
  claims and drift flags. Conditional retrieval with `context` (`docs/conditions.md`).
- **Context Capsule:** token-budgeted capsule contract with degradation under
  budget (`docs/context-capsule.md`, `schemas/`).
- **Trust lifecycle:** tiers T0-T3, corroboration, demotion and archive rules,
  human approval only at the top tier (`docs/trust.md`).
- **Operator tools:** `kasane-admin` CLI (approve, reject, queue, events,
  freeze, quarantine, and more) and a password-protected review web page.
- **Agent integration:** `kasane-mcp` over stdio and Streamable HTTP, a RITSU
  gateway stack (`docs/ritsu.md`, `deploy/ritsu/`), per-writer identity,
  write scopes, and per-instance read scopes (`--read-scope`).
- **Providers:** OpenAI-compatible LLM, embedding and rerank adapters.
- **Evaluation:** recall, precision, MRR, caller-load and A/B harnesses
  (`evaluation/`).

### Known limitations

- Not verified: evaluation on a user-chosen or private Vault. Real-text
  evaluation used the public TSUMGI documents only (one set, 11 questions).
- The RITSU stack on the production host was set up by the owner
  (reported 2026-12-13); no acceptance output is recorded here.
- Claude Code was verified as an MCP client over stdio only.
- Read scopes are per server instance, not per calling agent; promotion scopes
  do not exist. Multi-vault is not planned.
- OKF import/export is not implemented (decision recorded in `docs/vault-core.md`).
- Native `/rerank` has not met a real reranker model (#138).
- Level 2 capsules are about 140 B larger than Level 0's in the reference
  evaluation (#127, accepted).
