# Trust lifecycle

KASANE stores agent-authored procedural knowledge. Agents write it and earn
trust for it; a human approves only the top tier. Decision record: Issue #40.

## Tiers

| Tier | Vault status | Reached when | Decided by |
| --- | --- | --- | --- |
| T0 | `candidate` | Proposed with at least one source | Agent |
| T1 | `verified` | 2 independent corroborations, or 1 independent `passed` verification; no failures | Policy |
| T2 | `verified`, approval-eligible | 2 independent `success` outcomes; no failures | Policy |
| T3 | `canonical` | Human Approve of a T2 item | Human |

Thresholds live in `TrustPolicyConfig` and are not part of the wire contract.

- **Independence** is counted per distinct `(actor, session)`; the author of the
  current content never counts for its own corroboration, verification, or
  success. `require_distinct_models=True` counts distinct models instead,
  excluding the author's model.
- Verification and lifecycle events bump the record revision but do not reset
  counts; a content change or demotion does.
- **Failures** (failure outcomes, failed/rejected verifications) are counted by
  distinct `(actor, session)`. Any failure blocks advancement (strict for now;
  a success/failure ratio rule is planned once real data exists).
  - Candidate: two failures archive it.
  - Verified: two failures **demote it to candidate** (`DEMOTED`); the recorded
    verification is cleared and a fresh trial starts. If the same content fails
    a second trial, it is archived.
  - Canonical: one failure emits `REVALIDATION_REQUESTED` (still served); two
    deprecate it.
- **Counting window** for each trial starts at the latest content change or
  demotion, whichever is later.
- The reserved actors `policy` and `operator` are never counted as independent.
- The policy (`kasane.trust.policy.evaluate`) is a pure function of status and
  events. It never sets `canonical`.

## Retrieval

`kasane_retrieve` returns knowledge at or above the request's `min_trust`
(default `T1`), each ref labeled with its tier. Trust only breaks ties in
ranking. Candidates (T0) are opt-in per request so unverified text does not
enter other agents' context by default (#41).

## Contracts

- `schemas/knowledge-proposal.schema.json` — what an agent submits. `knowledge_type`
  is one of `procedure`, `design`, `guidance`, `pitfall`, `constraint`. Body is
  capped at 4,000 characters / 12,000 UTF-8 bytes and grows only if operation
  shows the cap is too tight. Optional situation conditions (`applies_when`, `counterconditions`) are
  accepted and validated on write (#42, [`conditions.md`](conditions.md)).
- `schemas/knowledge-signal.schema.json` — `corroboration`, `verification`
  (candidates only), or `outcome`.

Agent identity (`actor`, `session`, `model`) comes from server configuration,
never from these payloads. It is declared, not authenticated: suitable for a
single-owner self-hosted Vault, not a security boundary.

Behind a gateway the actor may instead come from a request header that the gateway
sets after authenticating its client (`--trusted-identity-header`, see
[`mcp.md`](mcp.md)). The identity is then only as strong as that gateway: KASANE
believes the header, so the port must be reachable only from the gateway, and
`block`, `quarantine --actor` and the audit by actor depend on the gateway keeping a
stable client-to-name mapping (a client re-registered under a new name is a new
writer to KASANE).

## Duplicates

A proposal whose lexical similarity (Jaccard over words and CJK bigrams of
title, tags and body prefix) to any live knowledge is ≥ 0.5 is refused with the
matching refs, so the agent corroborates instead. Retired (deprecated/archived)
knowledge never blocks, and only knowledge inside the writer's scopes is
compared or disclosed. The check is advisory, not transactional: two concurrent
near-duplicate proposals can both be created. Because out-of-scope knowledge
is never disclosed, a writer scoped to `project/a` can create a near-duplicate of
`project/b` knowledge. The threshold is tentative: paraphrases measured 0.58
(Japanese) and 0.78 (English); same-topic but different advice measured 0.27.

## Operator tools (`kasane-admin`)

Humans act only at the top tier, in emergencies, and for maintenance (`move`).
All commands take `--vault` (or `KASANE_VAULT_PATH`) and `--json`.

| Command | Effect |
| --- | --- |
| `status` | Write gates, knowledge counts by status, approval queue size |
| `queue` | T2 items with counts, contributing writers, and an excerpt |
| `approve REF [--note]` | T2 → `canonical` (`PROMOTED`, `actor=operator`) |
| `reject REF --reason` | T2 → `archived` (queue items only) |
| `events [--actor] [--ref] [--since] [--limit]` | Audit the event log |
| `web [--host] [--port] [--allow-non-loopback --allowed-host H]` | The approval queue as a web page (below) |
| `reconcile` | Re-apply the policy everywhere; lists changed and skipped refs |
| `freeze` / `unfreeze --reason` | Refuse / allow **all** agent writes |
| `block` / `unblock WRITER --reason` | Refuse / allow one writer identity |
| `quarantine (--actor W [--since T] \| --ref R…) --reason [--yes]` | Archive knowledge whose current content W authored (canonical goes via deprecated) and the given refs; lists live knowledge W vouched for, for review. Dry run unless `--yes` |
| `move FROM TO --reason [--yes]` | Relocate live knowledge to another namespace or path with its history; FROM is archived (canonical goes via deprecated). Dry run unless `--yes` |

Emergency procedure: `freeze` → `block` the writer → `quarantine --actor` (dry
run, then `--yes`) → review the vouched list (corroborations, verifications or
successes by that writer still count toward other records' trust) → `unfreeze`.
`block` matches the writer's configured `actor` name only. Identity is declared,
not authenticated, so a writer that controls its own server configuration can
return under another name: keep the Vault frozen until that configuration is
fixed.

Freeze, block, quarantine and move are recorded in an append-only
`operator_actions` log (Vault schema v4; `MOVE` since v5). Gates are checked
when a write starts, not inside its transaction, so a write already in flight
when `freeze` lands may still commit.
Operator actions (approve, reject, quarantine, reconcile, move) are allowed
while frozen.

Moving knowledge (Issue #49): events are append-only and keyed by ref, so a
record cannot be renamed in place. `move` copies the record and every event to
the new ref in one transaction. Each copy keeps its actor, timestamp, revision,
type and agent metadata and adds `moved_from`, so the moved record has the same
tier, author and independence as before: its author still cannot verify or
count for it. The old ref is archived with `decision: move` and `moved_to`, and
one `MOVE` action is logged. Use it to fix the namespace of knowledge stored
under the wrong project, or to lift project knowledge that holds anywhere into
`global`.

Notes on `move`:

- The old ref does not redirect. An agent still holding it gets a refusal
  (archived) and has to retrieve again.
- Copies keep their original timestamps but get new positions in the event
  log, so `events` (newest first by log position) lists them as recent and they
  can push older entries past `--limit`. Use `--since` or a larger `--limit`
  when auditing a writer after a move.
- `moved_from` lists every hop, oldest first.
- The first `kasane-admin` run of this version migrates the Vault to schema
  v5, and older KASANE code refuses a v5 Vault. Update the checkout that the
  MCP clients run before using `move` on a shared Vault.

## Web page for the approval queue (Issue #98)

`kasane-admin web` serves the same queue as `kasane-admin queue` as a web page, with the same two actions as the CLI and nothing more.

```sh
kasane-admin web                       # http://127.0.0.1:8765/login
kasane-admin web --port 9100
```

It prints a random token to the terminal **once** (standard error, never logged); open the printed address and enter it. The token is valid until the process stops.

- **Shows:** every item `kasane-admin queue` shows (the same `TrustService.approval_queue()` call): reference, title, tier, revision, type, the counts of corroborations, independent verifications and successes, the full text, and the event history (who and when). Nothing else is listed.
- **Does:** *Approve* (T2 to `canonical`, optional note) and *Reject* (archives; a reason is required). Both go through the same `TrustService` operator path as `kasane-admin approve` / `reject`, as actor `operator`, and leave the same events (`PROMOTED` / `ARCHIVED` with the same decision metadata). There is no Refine and no way to edit knowledge text (Issue #40). Like the CLI, approving and rejecting stay possible while agent writes are frozen or a writer is blocked; the page shows that state.
- **Applies only to what was shown:** each form carries the revision that was rendered. If the record's content changed in the meantime (a new revision) the action is refused (`changed since it was shown`) and nothing is written; the check lives in `TrustService.approve/reject(expected_revision=...)` and runs on the same read that decides the transition. Signals that do not change the revision are covered by the transition itself: eligibility is re-evaluated at that moment, so a failure reported after the page was rendered makes the item ineligible and the approval is refused, while further positive signals do not stop it.

Security model. Approving grants the top trust tier, so the page is built so that a web page cannot become a way around the approval rule:

- It listens on loopback only. A non-loopback `--host` is refused unless `--allow-non-loopback` is given, and then `--allowed-host` (the Host name clients use) is required; put TLS in front, the page itself speaks plain HTTP.
- It answers only for its own Host names (`127.0.0.1:PORT`, `localhost:PORT` by default): a request with another `Host` gets 421 (DNS rebinding).
- The token is exchanged for an `HttpOnly`, `SameSite=Strict` session cookie (random id, held in memory, 8 hours, gone when the process stops); the token is compared in constant time; five wrong tokens lock the login for a minute.
- Every POST needs the session's CSRF token, a form content type and a body of at most 64 KiB; a cross-origin `Origin` or a cross-site `Sec-Fetch-Site` is refused.
- No JavaScript. The `Content-Security-Policy` is `default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'`, with `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`.
- Everything that comes from the Vault (title, text, actors, reasons) is agent-authored and is HTML-escaped, never rendered as markup; the page labels the text as something to read, not to follow. Errors say what was refused, never paths or tracebacks.

What it is not: not a multi-user system (one shared token, one operator identity), not an audit of who clicked (the event log says `operator`, as with the CLI), not a defence against someone who can read the terminal where the token was printed or the Vault file itself, and not meant to be exposed on a network without TLS and its own access control in front. Not verified with a real browser (none was available when it was written): the HTML was checked through HTTP clients and an automated test suite (`tests/test_admin_web.py`), including a real socket.

## What not to store

`private/<scope>` only *labels* restricted-audience knowledge; KASANE has no
access control yet, and scope selectors narrow retrieval but never authorize.
**Never store secrets, credentials or personal data in KASANE**, in any
namespace. Writes default to all namespaces on that premise (owner decision,
#39).

## Known limits

- Two sessions of the same model can make correlated errors; enable
  `require_distinct_models` once more than one model writes to the Vault.
- Stored text becomes context for future agents. Size bounds, required sources,
  write-scope allowlists, and (with #41) trust labels are the mitigations.
- No Refine/send-back action in this version.
