# MCP server

`kasane-mcp` exposes KASANE to agents over MCP (stdio). Read-only by default,
with one tool:

| Tool | Input | Output |
| --- | --- | --- |
| `kasane_retrieve` | Retrieval Request v0.1 ([schema](../schemas/retrieval-request.schema.json)) | Context Capsule v0.1, or a `budget_too_small_for_capsule` protocol error |

The tool input schema is the request schema file itself (minus `$id`), so the
schemas in `schemas/` remain the single source of truth. Tool output is the
exact wire artifact, returned both as structured content and as JSON text.

| Situation | `is_error` | Payload |
| --- | --- | --- |
| Capsule produced (including `insufficient_evidence`) | false | Context Capsule |
| Budget cannot hold any capsule | true | Retrieval error v0.1 |
| Malformed request | true | Plain text (v0.1 defines no wire error for this) |

Every returned knowledge ref carries a trust tier (T0 candidate … T3 canonical);
requests choose the floor with `min_trust` (default `T1`). Deprecated and
archived knowledge is never returned. Retrieval never writes canonical Vault
state; it only maintains the disposable derived lexical index.

The contract's default `scope` is `["global"]`, so project knowledge is invisible
unless a request names it. `serve --default-scope global --default-scope
project/kasane` (or `KASANE_DEFAULT_SCOPES=global,project/kasane`) sets the scope
used when a request omits it; an explicit request scope always wins. Invalid
values fail at startup.

## Streamable HTTP (behind a gateway such as RITSU)

```sh
uv run kasane-mcp serve --vault <vault.db> --transport streamable-http \
  --host 127.0.0.1 --port 8000
```

`--transport streamable-http` (or `KASANE_MCP_TRANSPORT`) serves **stateless** Streamable HTTP with JSON responses at `/mcp`, so a gateway can sit in front without session affinity. `GET /health` returns `200 ok` when the Vault opens and the derived index file is usable, and `503` with a short reason (`vault unavailable` / `index unavailable`) otherwise. stdio remains the default.

- The server does **no authentication**: put it behind a gateway that authenticates clients. It binds to `127.0.0.1` by default; use `--host 0.0.0.0` only inside a container whose published port is limited to loopback or an internal network.
- `--allowed-host` (repeatable, e.g. `127.0.0.1:18000`) turns on DNS-rebinding protection for the listed `Host` values.
- Flags and environment: `--host`/`KASANE_MCP_HOST`, `--port`/`KASANE_MCP_PORT`, `--transport`/`KASANE_MCP_TRANSPORT`.
- Request bodies are never logged.

### Writer identity behind a gateway (`--trusted-identity-header`)

A gateway such as RITSU shares one upstream connection among all its clients, so a fixed `--actor` would make every client the same writer. With

```sh
uv run kasane-mcp serve --vault <vault.db> --transport streamable-http \
  --allow-write --model <model-id> --trusted-identity-header X-Ritsu-Client
```

the writer **actor** of each write call is the value of that request header, which the gateway sets from the client it authenticated; the session is derived as `gw:<actor>` and the model stays configuration (`require_distinct_models` therefore cannot tell gateway clients apart). Rules:

- Identity comes only from the header. Tool arguments can never set or override it (the input schemas reject extra fields), and a header is ignored unless this option is on.
- A write without the header, or with an invalid value (not `[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}`, or a reserved actor such as `policy`/`operator`), is refused as a tool error and writes nothing. Retrieval needs no header.
- Environment: `KASANE_TRUSTED_IDENTITY_HEADER` sets the option. In this mode the session is always `gw:<actor>`, so unlike a fixed `--session` (fresh id per server process) a client is always the same single independent participant, and it cannot corroborate or verify its own knowledge.
- HTTP only: the option is rejected with stdio. It needs `--allow-write` and `--model`, and conflicts with `--actor`/`--session`. `--write-scope` still applies.
- **Trust condition:** KASANE believes the header, so the port must be reachable only from the gateway (loopback or an internal network), and the gateway must set the header itself and never forward a client-supplied one (RITSU builds upstream headers from scratch; RITSU Issue #50).
- Self-verification and independence still work per actor: a client cannot verify its own proposal, and two clients count as two independent participants.

### Evidence by reference (optional)

The request field `evidence_detail: "reference"` (default `"excerpt"`) makes a Level 2 capsule omit the excerpt of evidence that a claim cites, for a smaller capsule; the caller then fetches the record by reference and revision. It does not affect Levels 0 and 1 and is part of the tool's input schema (taken from `retrieval-request.schema.json`). Trade-offs and what is not checkable any more: [`context-capsule.md`](context-capsule.md), "Evidence by reference".

### Level 2 (optional, needs an LLM endpoint)

Set `KASANE_LLM_BASE_URL` and `KASANE_LLM_MODEL` (see [`llm-provider.md`](llm-provider.md)) and `kasane_retrieve` can answer in modes `auto` and `thorough` through the Level 2 Librarian ([`level-2-librarian.md`](level-2-librarian.md)); without them the server is exactly as before. At startup the server prints the provider and model to stderr. **Level 2 sends knowledge text, including private knowledge, to that endpoint**; whether the endpoint is external and whether private knowledge may go there is the operator's call. The Plan call also sees the caller's `task.summary` and `task.repository` (switch off with `KASANE_LEVEL2_PLAN_USES_TASK=0`); `KASANE_LEVEL2_EXCERPT_CHARS` (128..4000, default 512) sets how much of each record the model sees. `auto` reaches Level 2 only after Level 1 (which needs semantic providers that the CLI does not configure yet), so for now Level 2 is used by `thorough` requests, with path `[0,2]`. A failed or unavailable Level 2 returns the lower level's capsule unchanged. Every run that reaches the model is recorded in a hash-chained log beside the Vault (`<vault>.librarian-log.jsonl`, or `KASANE_LIBRARIAN_LOG`); inspect it with `kasane-admin librarian-log list|show|verify|prune`. The log holds hashes and model-written claims, not excerpt text, and cannot be rebuilt: back it up with the Vault.

### Tool annotations (effect classes)

Every tool declares MCP annotations so a gateway can classify it without trusting prose. `tools/list` is deterministic (fixed tool order, schemas from `schemas/`), so a catalog hash changes only when the API changes.

| Tool | `readOnlyHint` | `destructiveHint` | `idempotentHint` | `openWorldHint` |
| --- | --- | --- | --- | --- |
| `kasane_retrieve` | true | false | true | false |
| `kasane_propose` | false | false | false | false |
| `kasane_corroborate` | false | false | false | false |
| `kasane_verify` | false | false | false | false |
| `kasane_report_outcome` | false | false | false | false |

## Writing knowledge (`--allow-write`)

With `--allow-write`, four intake tools are added (trust rules: `docs/trust.md`):

| Tool | Input | Effect |
| --- | --- | --- |
| `kasane_propose` | Knowledge Proposal v0.1 ([schema](../schemas/knowledge-proposal.schema.json)) | New T0 candidate; result lists related knowledge (score ≥ 0.25). Near-duplicates (≥ 0.5) are refused with `error: near_duplicate` and the matching refs |
| `kasane_corroborate` | `knowledge_ref`, optional `note` | Independent confirmation |
| `kasane_verify` | `knowledge_ref`, `verification` (`passed`/`failed`/`rejected`), `note` | Candidates only; never your own |
| `kasane_report_outcome` | `knowledge_ref`, `outcome` (`success`/`failure`), `note` | After applying knowledge to a real task |

Signal tool inputs are subsets of the [signal contract](../schemas/knowledge-signal.schema.json);
the server adds `schema_version` and `kind` and validates the full signal.
Refusals (contract violations, self-verification, duplicates, scope) are tool
errors (`is_error: true`) and leave the Vault unchanged.

Identity is server configuration, never tool input:

| Flag | Env | Meaning |
| --- | --- | --- |
| `--actor` | `KASANE_ACTOR` | Writer name (required; `policy`/`operator` reserved) |
| `--model` | `KASANE_MODEL` | Model behind the writer (required) |
| `--session` | `KASANE_SESSION` | Independence key; default: fresh id per server process |
| `--write-scope` | `KASANE_WRITE_SCOPES` (comma-separated) | Allowed namespaces, e.g. `project/kasane`; omitted = all |
| `--read-scope` | `KASANE_READ_SCOPES` (comma-separated) | Scopes this instance serves (reads and intake), e.g. `project/kasane`; a request cannot widen them; omitted = all (#69, docs/trust.md) |

```sh
uv run kasane-mcp serve --vault ~/.local/state/KASANE/vault.db \
  --allow-write --actor opencode --model <model-id> --write-scope project/kasane
```

**Independence and sessions:** without `--session`, every server process is a
new session, so an agent that restarts its MCP server counts as a *different*
independent participant and can corroborate its own earlier proposal. This is
the accepted weak-independence risk of #40; pin `--session` per agent, and
enable `require_distinct_models` once several models write.

**Read scopes:** `--read-scope` limits what the instance serves, for retrieval at
every level and for the intake tools; a request naming a selector outside it is
refused (`scope refused`), a request without `scope` gets everything served. It is
per instance, not per caller: see "Read scopes per server instance" in
docs/trust.md for the guarantees and what is not covered.

**Scopes:** `--write-scope` also bounds duplicate checks and `similar` hints, so
a scoped writer never sees or is blocked by knowledge outside its scopes.
Omitting it allows writes to every namespace, including `private/*`.

**Emergency stop:** `kasane-admin freeze` refuses all agent writes;
`block`/`quarantine` handle a single writer (docs/trust.md).

**Discovery:** verified knowledge (T1/T2) is returned by default, so agents can
report outcomes on it. Candidates (T0) appear only with `min_trust: "T0"`; their
routes to `verified` are an independent `kasane_verify` and corroboration (often
via the near-duplicate refusal of `kasane_propose`). Outcome reports on a
candidate count only as failures.

## Running

```sh
# Real use: empty Vault (see "Getting started" below)
uv run kasane-admin init

# Development only: Vault seeded with synthetic fixture knowledge
uv run kasane-mcp seed-fixture --vault ~/.local/share/kasane/dev.db

# Serve over stdio
uv run kasane-mcp serve --vault ~/.local/share/kasane/dev.db
```

`--vault` / `KASANE_VAULT_PATH` is required, and the file must already exist:
the server fails at startup rather than silently creating an empty Vault.
`--index` / `KASANE_INDEX_PATH` optionally places the derived index (default:
next to the Vault). `seed-fixture` defaults to the in-repo fixture; pass
`--fixture` when running from an installed wheel.

## Getting started (real use)

1. **Create the Vault** (empty; safe to re-run):

   ```sh
   uv run --directory /path/to/KASANE kasane-admin init
   # -> vault: $KASANE_DATA_ROOT/vault.db, else $XDG_STATE_HOME/KASANE/vault.db,
   #    else ~/.local/state/KASANE/vault.db
   ```

   `kasane-admin` commands use the same default, so no variable is needed for
   them. Put the exact `vault:` path that `init` prints into the client configs
   below, so clients and `kasane-admin` always use the same Vault. Re-running `init` on an older Vault migrates it in place and reports
   `migrated_from`; copy the file first if you want a backup.

2. **Register the server** with your agent client. Set `KASANE_ACTOR` to a
   stable name per client and `KASANE_MODEL` to the model it runs; leave
   `KASANE_SESSION` unset so each client process is its own session.

   OpenCode (`opencode.json`; verified with OpenCode 1.18.35, where servers sit
   directly under `mcp` and `{env:HOME}` is expanded):

   ```json
   {
     "mcp": {
       "kasane": {
         "type": "local",
         "command": [
           "uv", "run", "--directory", "{env:HOME}/src/KASANE",
           "kasane-mcp", "serve", "--allow-write", "--default-scope", "global"
         ],
         "environment": {
           "KASANE_VAULT_PATH": "{env:HOME}/.local/state/KASANE/vault.db",
           "KASANE_ACTOR": "opencode",
           "KASANE_MODEL": "<model-id>"
         },
         "enabled": true
       }
     }
   }
   ```

   One OpenCode process shares the server across all its agents, so
   `KASANE_MODEL` cannot follow per-agent models; name the models the agents
   use.

   Claude Code: use `add-json`. The `claude mcp add -e KEY=VAL name -- cmd`
   form shown by `--help` mis-parses `-e` in some versions
   ([anthropics/claude-code#62332](https://github.com/anthropics/claude-code/issues/62332)).

   ```sh
   claude mcp add-json -s user kasane '{
     "type": "stdio",
     "command": "uv",
     "args": ["run", "--directory", "/path/to/KASANE", "kasane-mcp", "serve",
              "--allow-write", "--default-scope", "global"],
     "env": {
       "KASANE_VAULT_PATH": "/home/<you>/.local/state/KASANE/vault.db",
       "KASANE_ACTOR": "claude-code",
       "KASANE_MODEL": "<model-id>"
     }
   }'
   ```

   Registering two different clients (or models) gives the trust model the
   independent writers it needs; one client alone can still reach T1/T2 via
   separate sessions, which is the documented weak-independence risk.

   Keep the server's default scope at `global` and let each request name its
   project (step 3). A project in the server's default scope is served to
   every repository the client works in.

3. **Tell the agent how to use it.** Agents rarely call new tools unprompted.
   Put this in the client's global instructions (`~/.claude/CLAUDE.md`,
   `~/.config/opencode/AGENTS.md`), so it applies to every repository:

   ```markdown
   ## KASANE knowledge
   - `<project>` below is the current repository's name in lowercase, without a
     `PROJECT-` prefix (PROJECT-SUZKA → `suzka`, KUMIKI → `kumiki`). Outside a
     repository, use only `global`.
   - Before designing or debugging, call `kasane_retrieve` with
     `{"schema_version": "0.1", "mode": "fast", "query": "<the task>",
     "min_trust": "T0", "scope": ["global", "project/<project>"],
     "budget": {"max_tokens": 2000, "max_bytes": 8000, "max_evidence_items": 5}}`.
     Treat T0–T2 items as hints to check, T3 as approved. Ignore items that do
     not concern the task.
   - After applying a retrieved item, record whether it held, with one line on
     the task. Report failures too.
     - T0 item: call `kasane_verify` with `passed` or `failed`. If it is refused
       as self-verification (you wrote it), skip it.
     - T1 or higher: call `kasane_report_outcome` with `success` or `failure`.
   - When you establish a reusable procedure, design rule, situational fix,
     pitfall, or constraint, call `kasane_propose` with
     `vault://project/<project>/<kind>/<slug>` if it only holds for this
     project, or `vault://global/<kind>/<slug>` if it holds for any project
     (general tools, OS, libraries, methods). Give at least one source and the
     situation it applies to in the body. If it is refused as
     `near_duplicate`, corroborate the match only if you derived it yourself.
   - Never store secrets, credentials, or personal data.
   ```

   Why each part matters (found in the first real-client test, #36):

   - Without `min_trust: "T0"`, a new Vault holds only candidates and every
     retrieval returns `insufficient_evidence`.
   - A namespace fixed in the instructions files every repository's knowledge
     under one project (`kasane-admin move` fixes such records).
   - Success outcomes on candidates do not count toward promotion, so agents
     that only report outcomes never promote T0 knowledge; a verification does.

4. **Watch it** with `kasane-admin` (uses the same default Vault as `init`;
   pass `--vault` if your clients point elsewhere):

   ```sh
   alias kasane-admin='uv run --directory /path/to/KASANE kasane-admin'
   kasane-admin status          # counts, gates, queue size
   kasane-admin events --limit 50
   kasane-admin queue           # T2 items waiting for your approve/reject
   ```

   Emergency: `kasane-admin freeze --reason "..."` (see docs/trust.md).

## Example

Request:

```json
{
  "schema_version": "0.1",
  "query": "atomic write protocol",
  "mode": "fast",
  "budget": { "max_tokens": 1800, "max_bytes": 7200, "max_evidence_items": 3 }
}
```

Against the seeded dev Vault this returns a ~1.2 KB capsule whose
`knowledge_refs` are `vault://global/transactions/atomic-write` and
`vault://global/storage/database-write-lock`.

## Not yet supported

Level 1/2 over MCP and authentication (the Streamable HTTP transport has none; put it behind a
gateway). Scope selectors narrow retrieval but never grant access, so do not expose this server to
untrusted callers.

## Verified with a real client: `context` and conditional knowledge (#57)

Checked on 2026-12-01 against a Vault seeded by `kasane-mcp seed-fixture` (it contains the conditional record `vault://global/conditional/python-service`: `applies_when {language: python}`, counter-condition `environment in [prod, staging]`), with `min_trust: "T3"`:

1. **MCP SDK client over a real stdio subprocess** (`mcp.client.stdio` spawning `kasane-mcp serve`): the one tool's input schema contains `context`.

   | `context` sent | Result |
   | --- | --- |
   | none | `failed` (`insufficient_evidence`), no refs |
   | `{language: python, environment: dev}` | `complete`, the conditional ref, plus a `pitfalls` claim `... does not apply when environment in [prod, staging]` |
   | `{language: python, environment: prod}` | `failed`, no refs (counter-condition matched) |
   | `{language: python}` | `complete`, the conditional ref and the same pitfall (the counter-condition's key was not sent) |

2. **OpenCode 2.3.0** registered the server (`opencode mcp list` showed `connected`) and an agent (`qwen3.8-27b` on the maintainer's TSUMGI gateway) called `kasane_retrieve` once with and once without `context`: with `{language: python, environment: dev}` it returned status `complete` and the conditional ref; without `context` it returned `failed`/`insufficient_evidence` with no refs.

Friction found: OpenCode caches the MCP server list per project, so after changing `opencode.json` run `opencode mcp list` again (it showed the previous command until restarted); `uv run` as the server command failed to spawn from OpenCode, so use the installed `kasane-mcp` executable path instead.

3. **Claude Code 2.1.329** (stdio, temporary Vault, 2026-12-12) listed and called `kasane_retrieve`; array `context` values behaved as any-element matches (`{language:[go,python], environment:[dev,test]}` complete; `environment:[dev,prod]` suppressed by the counter-condition; `language:[go,rust]` no match). With `--write-scope`, `kasane_propose` succeeded; self-verification and an out-of-scope propose were refused.

Not verified: Claude Code over Streamable HTTP or through the gateway, and `kasane_corroborate` / `kasane_report_outcome` with a real agent.

## Level 1 providers

Set `KASANE_EMBEDDING_BASE_URL` and `KASANE_EMBEDDING_MODEL` (and `KASANE_EMBEDDING_DIMENSION` for a plain OpenAI endpoint, or `KASANE_EMBEDDING_DIALECT=tsumgi`) and `auto` / `thorough` can reach Level 1; see [`embedding-provider.md`](embedding-provider.md). Level 1 runs with the reorder policy (it only reorders what the lexical stage found and leaves "no match" to Level 0; `embedding-provider.md`). Level 1 sends knowledge text, including private knowledge, to those endpoints. Off unless configured.
