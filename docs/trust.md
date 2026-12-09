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

## Web page for the approval queue (Issues #98 and #114)

`kasane-admin web` serves the same queue as `kasane-admin queue` as a web page, with the same two actions as the CLI and nothing more. It is meant to **run all the time** (owner decision, Issue #114: the effort of starting it for every approval outweighs the security a one-time token buys) and is protected by a user name and a password.

```sh
kasane-admin web-password                  # asks for a password twice; sets or changes the login
printf '%s\n' "$PASSWORD" | kasane-admin web-password   # or one line from stdin (never from argv)
kasane-admin web                           # http://127.0.0.1:8765/login
kasane-admin web --port 9100 --session-hours 72   # a non-default port and a 72-hour session (default: 24)
```

- **The login** is one account (default user name `operator`; `--user` chooses another). `web-password` takes the first line of stdin with its line ending removed (so a password cannot end in a newline); on a terminal it asks twice. It is stored as a salted `scrypt` hash (N=2^17, r=8, p=1 by default, 16-byte salt, 32-byte key; the parameters are in the file) in `vault.admin-web.json` beside the Vault (`--credentials PATH` elsewhere), written atomically with mode 0600. The password has at least 12 and at most 256 characters and may not be the user name or one repeated character; it is never taken from the command line, never printed and never logged. There is **no first-visit setup page and no default password**: the page refuses to start without the login file, or with one that other users can read, and says how to create it. Change the password by running `kasane-admin web-password` again, then restart the page (it reads the file at start, and sessions end with the process).
- **Signing in:** a form with a one-use form token (a signed value tied to a short-lived cookie, which is `Secure` under the same rule as the session cookie, so another site cannot sign anyone in), the user name and the password. A wrong user name and a wrong password get the same answer and cost the same time (the hash is always computed). The session is an `HttpOnly`, `SameSite=Strict` cookie (`Secure` over HTTPS or with `--cookie-secure`), a random id held in memory, **24 hours** by default (`--session-hours`), ended by *Sign out* or by a restart.
- **Throttle:** after 5 failed sign-ins from one client address within 5 minutes that address is refused (429, `Retry-After`) until its oldest failure ages out, even with the right password; a success forgives that address. The limit is per address, so a stranger cannot lock the operator out from elsewhere.
- **Hash cap:** at most 2 password hashes (scrypt, about 128 MiB each) run at once. A sign-in that finds both busy waits up to 3 seconds, then gets `503` with `Retry-After: 2`; a 503 is not a failed sign-in and is not counted by the throttle. The wrong-user and wrong-password answers are unchanged and still cost the same.
- **Shows:** every item `kasane-admin queue` shows (the same `TrustService.approval_queue()` call): reference, title, tier, revision, type, the counts of corroborations, independent verifications and successes, the full text, and the event history (who and when). Nothing else is listed.
- **Does:** *Approve* (T2 to `canonical`, optional note) and *Reject* (archives; a reason is required). Both go through the same `TrustService` operator path as `kasane-admin approve` / `reject`, as actor `operator`, and leave the same events (`PROMOTED` / `ARCHIVED` with the same decision metadata). There is no Refine and no way to edit knowledge text (Issue #40). Like the CLI, approving and rejecting stay possible while agent writes are frozen or a writer is blocked; the page shows that state.
- **Applies only to what was shown:** each form carries the revision that was rendered. If the record's content changed in the meantime (a new revision) the action is refused (`changed since it was shown`) and nothing is written; the check lives in `TrustService.approve/reject(expected_revision=...)` and runs on the same read that decides the transition. Signals that do not change the revision are covered by the transition itself: eligibility is re-evaluated at that moment, so a failure reported after the page was rendered makes the item ineligible and the approval is refused, while further positive signals do not stop it.

### Running it as a service

- **Compose** (`deploy/ritsu/compose.yml`, profile `review`; it shares the `kasane-data` volume and carries no RITSU registration labels, because it is not an MCP upstream). Create the login first, then start it:

  ```sh
  docker compose --profile review run --rm kasane-review kasane-admin web-password
  docker compose --profile review up -d kasane-review   # only this service; http://${KASANE_REVIEW_BIND}:${KASANE_REVIEW_PORT}/login
  ```

  The Vault is the one in the same volume (`/data/vault.db`): start the stack or run `kasane-admin init` first (`docs/ritsu.md`); `web-password` only writes the login file beside it and the page opens the existing Vault. `.env` sets the host address it is published on (`KASANE_REVIEW_BIND`, loopback by default; put the address of the interface you want), the port (`KASANE_REVIEW_PORT`, 18200) and the Host name(s) your browser uses (`KASANE_REVIEW_HOST`, comma separated; any other `Host` is refused with 421). Without a login the container exits and restarts until one exists.
- **systemd** (an example, not tested here):

  ```ini
  [Service]
  User=kasane
  Environment=KASANE_VAULT_PATH=/var/lib/kasane/vault.db
  ExecStart=/usr/local/bin/kasane-admin web --host 127.0.0.1 --port 8765
  Restart=on-failure
  NoNewPrivileges=true
  ProtectSystem=strict
  ReadWritePaths=/var/lib/kasane
  ```

  On NixOS the same as `systemd.services.kasane-review` with `serviceConfig.ExecStart`, `User`, `StateDirectory = "kasane"` and `Restart = "on-failure"`.
- **Behind a TLS reverse proxy** (recommended as soon as it leaves the machine): listen on the address the proxy reaches, pass `--allow-non-loopback --allowed-host <the name clients use>`, add `--cookie-secure` (or `KASANE_ADMIN_COOKIE_SECURE=1`; the RITSU compose file reads `KASANE_REVIEW_COOKIE_SECURE` and `KASANE_PROXY_IP` from `.env`), and trust the proxy's `X-Forwarded-For` with `--forwarded-allow-ips <proxy address>` so the throttle sees the real client (otherwise every client looks like the proxy and shares one allowance). The proxy must pass the `Host` header through. `X-Forwarded-For` from any other address is ignored, so the throttle keys on the real peer address; a client that can reach the page directly as well as through the proxy is throttled by its own address in each path.

### Security model

Approving grants the top trust tier, so the page is built so that a web page cannot become a way around the approval rule. What a **standing password page changes** compared with the one-time token it replaced: the secret is chosen by a person, so it can be weak or reused (a random 43-character token could not); the page is reachable all the time, so online guessing is the main risk; a restart no longer revokes anything except the sessions; and the password hash sits in a file that must be kept private. What it does **not** change is below.

- It listens on loopback only unless told otherwise. A non-loopback `--host` is refused unless `--allow-non-loopback` is given, and then `--allowed-host` (the Host name clients use) is required. The page itself speaks plain HTTP: **on a network the password travels unencrypted unless TLS is in front**.
- It answers only for its own Host names (`127.0.0.1:PORT`, `localhost:PORT` by default): a request with another `Host` gets 421 (DNS rebinding).
- Online guessing is limited by the throttle above (at most 5 attempts per 5 minutes per address: about 1,440 a day for one address) and by the 12-character minimum; it is **not** stopped across many addresses (a distributed attacker is not slowed down) and there is no second factor. Use a long password, a password manager, and keep the page off the open internet.
- A stolen login file allows offline guessing against `scrypt` (about 0.3 s and 128 MiB per guess with the default cost, N=2^17, r=8, p=1, the OWASP minimum; a file written by an earlier version keeps its stored cost, N=2^15, until `kasane-admin web-password` is run again, which writes the current default); keep the file private (0600, the data directory only for the service user). The file is not encrypted: **anyone who can read it, the Vault or the process memory is out of scope.**
- Every POST, the sign-in included, needs a CSRF token, a form content type and a body of at most 64 KiB; a cross-origin `Origin` or a cross-site `Sec-Fetch-Site` is refused.
- No JavaScript. The `Content-Security-Policy` is `default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'`, with `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, `Cache-Control: no-store`. (Not `no-referrer`: with it a browser sends `Origin: null` on every same-origin form POST, which the origin check must refuse, so nobody could sign in (#119). `same-origin` keeps the real `Origin` on the page's own POSTs and sends nothing to other sites.)
- Everything that comes from the Vault (title, text, actors, reasons) is agent-authored and is HTML-escaped, never rendered as markup; the page labels the text as something to read, not to follow. Errors say what was refused, never paths or tracebacks.

What it is not: not a multi-user system (one account, one operator identity `operator`), not an audit of who clicked (the event log says `operator`, as with the CLI), no password reset by e-mail (run `kasane-admin web-password` on the host), and not a defence against someone who can already read the login file or the Vault. The owner signed in and approved an item in a real browser after #119 (2026-12-08, reported by the owner); before that the HTML was checked through HTTP clients and an automated test suite (`tests/test_admin_web.py`, `tests/test_admin_auth.py`), including a real socket and a real server process.

## What not to store

`private/<scope>` only *labels* restricted-audience knowledge. KASANE has no
per-caller access control, but a server instance can be limited to chosen scopes
(next section). **Never store secrets, credentials or personal data in KASANE**,
in any namespace. Writes default to all namespaces on that premise (owner
decision, #39).

## Read scopes per server instance (#69)

`kasane-mcp serve --read-scope project/kasane --read-scope global` (any namespace
of the request grammar: `global`, `project/<name>`, `research/<name>`,
`private/<name>`) (or
`KASANE_READ_SCOPES=project/kasane,global`; an empty value is refused, never
"everything") limits what this instance serves. The scopes are server
configuration, the same grammar as a request's `scope`, matched by path
boundary: `project/kasane` covers `vault://project/kasane/...` and not
`vault://project/kasane-evil/...`. Omitted: every scope, `private/*` included
(unchanged).

Guarantees (tests cover Level 0, the provider and LLM calls of Levels 1 and 2, the MCP layer and the intake tools):

- **Retrieval at every level** (0, 1, 2; every mode) reads the Vault through one
  filter: a record outside the scopes is never a candidate, never counted in a
  diagnostic, and never reaches an index, an embedding provider, a reranker or an
  LLM. This holds even if a request's `scope` names it, and even without the
  MCP-level check below.
- A request that names a selector **outside** the scopes (another project,
  `private/*`, a prefix lookalike, `global` when it is not served, or a selector
  *broader* than the allowed one) is **refused as a whole** (`scope refused:`, a
  tool error); it is not narrowed silently. The message names only the caller's
  own selector, never the configured scopes. A request without `scope` gets
  everything the instance serves (or `--default-scope`, which must lie inside the
  read scopes or startup fails).
- **Intake tools** (`--allow-write`) obey the same scopes: a proposal is not
  blocked by, compared with or shown unreadable knowledge, a proposal into an
  unreadable namespace is refused, and corroborate/verify/outcome on an
  unreadable ref get the same refusal whether or not it exists.
- By default a scoped instance uses its own derived lexical index file (named
  after its scopes) so it never rewrites the unscoped one. With an explicit
  `--index` / `KASANE_INDEX_PATH` the operator is responsible for giving each
  instance its own file; two instances with the same scopes share one.

Not guaranteed:

- **No caller identity.** The limit is per *instance*, not per agent: everyone
  who can reach the instance gets the same scopes. Behind a gateway KASANE does
  not see who calls (see the RITSU integration notes); to separate agents, run one
  instance per scope set.
- The Vault file, its derived indexes, the Level 2 run log
  (`KASANE_LIBRARIAN_LOG`) and the admin tools (`kasane-admin`, the web page) are
  **not** covered: anyone who can read those files or run those tools sees
  everything. Scoping is not encryption.
- **Promotion** to canonical is the human approval step (`kasane-admin`, the
  web page); it is not limited by read scopes, and the issue's "promotion scopes"
  are not implemented (the task contract asks for read scopes only).
- Scopes limit what is *served*; they do not stop someone from storing a secret
  in a readable namespace. The rule above (never store secrets) stands.

## Known limits

- Two sessions of the same model can make correlated errors; enable
  `require_distinct_models` once more than one model writes to the Vault.
- Stored text becomes context for future agents. Size bounds, required sources,
  write-scope and read-scope allowlists, and (with #41) trust labels are the mitigations.
- No Refine/send-back action in this version.
