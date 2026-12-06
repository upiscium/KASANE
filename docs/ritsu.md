# Using KASANE through RITSU

[RITSU](https://github.com/upiscium/RITSU) is an MCP gateway: it registers upstream MCP servers, publishes each at `https://<ritsu-host>/<name>/<endpoint>/`, authenticates clients with tokens, and enforces per-client, per-tool allow/deny (unset means deny). KASANE is such an upstream. This page is the integration contract; the transport and tool declarations are in [`mcp.md`](mcp.md).

## What RITSU requires of an upstream, and what KASANE provides

| RITSU requirement | KASANE |
| --- | --- |
| Streamable HTTP (stdio is out of scope) | `kasane-mcp serve --transport streamable-http`, stateless, `/mcp` |
| Health endpoint | `GET /health` (200 / 503 with a short reason) |
| Capability fetch via `initialize` and `tools/list` | Standard; `tools/list` is deterministic |
| Tool annotations as effect hints (undeclared tools count as writes) | Every tool declares them (table below) |
| Declaration by compose labels | `ritsu.mcp.enable`, `.name`, `.endpoint`, `.upstream` in `deploy/ritsu/compose.yml` |
| Compose policy (no privileged, `cap_add`, devices, docker.sock; bind mounts and build context inside the stack) | Passed; checked by `tests/test_ritsu_stack.py` with a copy of RITSU's rules |
| No client authentication in the upstream | KASANE has none; bind it to loopback and let RITSU authenticate |

## Setting up the stack

```sh
deploy/ritsu/prepare-stack.sh /opt/stacks/kasane   # copies the stack files and the source
cd /opt/stacks/kasane
cp .env.example .env                               # no secrets in it; adjust ports and scopes
docker compose build
docker compose run --rm kasane kasane-admin init   # create the empty Vault in the data volume (once)
docker compose up -d                               # read-only server
docker compose --profile write up -d               # optional writer (see below)
```

Then list the stack in RITSU's `managed_stacks` and register the candidates in the RITSU admin UI. RITSU fetches the catalog at registration; to refresh after a KASANE update, re-fetch there.

Ports bind to `127.0.0.1` only; `--allowed-host 127.0.0.1:<port>` turns on DNS-rebinding protection for the gateway's `Host` header.

## Tools, effect classes and a recommended allow/deny matrix

| Tool | Effect | `readOnlyHint` | Reached by default |
| --- | --- | --- | --- |
| `kasane_retrieve` | read | true | every KASANE endpoint |
| `kasane_propose` | write (new T0 candidate) | false | writer endpoint only |
| `kasane_corroborate` | write (signal) | false | writer endpoint only |
| `kasane_verify` | write (signal, candidates only) | false | writer endpoint only |
| `kasane_report_outcome` | write (signal) | false | writer endpoint only |

Recommended RITSU rules (RITSU is default-deny; add exactly these):

| Client kind | `kasane` | `kasane-writer` |
| --- | --- | --- |
| Agents that only need knowledge | allow `kasane_retrieve` | none |
| Agents that also learn | allow `kasane_retrieve` | allow `kasane_propose`, `kasane_corroborate`, `kasane_report_outcome` |
| A reviewing agent | allow `kasane_retrieve` | additionally `kasane_verify` (it must not be the author) |

Approval of canonical knowledge is human-only and stays in `kasane-admin`; no tool exposes it.

## Who is the writer? (identity)

Behind a gateway every client shares one upstream connection, and KASANE's trust model counts **distinct writer identities** (actor and session): independent corroboration, verification by someone other than the author. Identity therefore must never be taken from tool arguments (a client could invent names to corroborate itself).

- **How it works (RITSU #50, enabled for `kasane-writer`):** the writer's compose labels declare `ritsu.mcp.identity: "header"`; RITSU then sends its authenticated `client_id` as the request header `X-Ritsu-Client` to that upstream only (never the token or its id, and never anything the client sent under `X-Ritsu-*`). The writer runs with `--allow-write --model <model-id> --trusted-identity-header X-Ritsu-Client` and records each write under that actor (session `gw:<actor>`; see [`mcp.md`](mcp.md)). One writer instance serves many clients and records each as its own actor. Writes without the header are refused.
- **Trust condition:** KASANE trusts the header only because nothing but the gateway can reach the port. The loopback mapping (`127.0.0.1:<port>`) keeps remote hosts out, **not** other local users or containers on the host: any process that can open that port can forge `X-Ritsu-Client` and impersonate any client, including a reviewer, which defeats the independence rule. Keep the host to the gateway and its stacks, never change the binding to a wider address (Docker publishing can bypass host firewalls), and do not rely on this for hostile local users. Bypassing the gateway is not prevented (RITSU lists it as Not Supported).
- **Consequences to know:** the model is one configured value for every client of the writer, so `require_distinct_models` cannot tell gateway clients apart. Actors are the RITSU client ids as they are; renaming a client splits its history, and a client named like a reserved actor (`policy`, `operator`) is refused. The read-only `kasane` endpoint is reachable on its own port without the gateway, so the `private/*` note below applies to anyone who can reach it.
- **Reading needs no identity**; the read-only `kasane` endpoint does not take the header and has no write tools.
- **Alternative without the header (fixed identity):** run the writer with `--actor <name> --session <name>` instead of `--trusted-identity-header` (the two conflict). Every RITSU client allowed to use its write tools is then that one writer, so they cannot corroborate each other; run one writer service per independent identity if independence matters.

## Data, backup and sharing

- The Vault is one SQLite file (WAL) in the named volume `kasane-data`, mounted at `/data` by both services; the derived index is rebuilt from it and can be deleted. Readers and one writer can run at the same time.
- Back up the Vault with `sqlite3 vault.db ".backup <file>"` (not a plain file copy while running); the volume also holds the disposable `index.db`.
- In header mode the session is `gw:<actor>`, so one client written through two writer instances is the same `(actor, session)` in both; that is the same writer, not two independent ones. With the fixed-identity alternative, do not run two writers against the same Vault with the same actor and session; give each writer its own actor.

## Privacy and trust boundaries

- RITSU authenticates and audits clients; KASANE trusts everything that reaches its port. Keep it reachable only from the gateway (loopback mapping, internal network). Bypassing the gateway is not prevented (RITSU lists it as Not Supported).
- `private/*` knowledge is returned to any client allowed to call `kasane_retrieve` that names that scope; KASANE has no read ACL yet (#69). Use separate Vaults or endpoint-level allow rules for restricted audiences.
- Level 2 (when it exists) sends knowledge text to the configured LLM endpoint; judging whether that endpoint is external and whether private knowledge may go there is the operator's responsibility (`level-2-librarian.md`).

## Re-running the end-to-end check

The check done on 2026-12-06 (below) was manual. `deploy/ritsu/acceptance.py` repeats the part that can be scripted; `prepare-stack.sh` copies it into the stack directory. Run it after changing the stack, the gateway or KASANE, from any machine that reaches the gateway; tokens go in the environment, never on the command line:

```sh
export RITSU_TOKEN_A=... RITSU_TOKEN_B=...      # two RITSU clients, A and B
python acceptance.py \
    --reader-url https://<ritsu-host>/kasane/kasane/ \
    --writer-url https://<ritsu-host>/kasane-writer/kasane-writer/
```

Client A needs `kasane_retrieve` on `kasane` and `kasane_propose` and `kasane_verify` on `kasane-writer`; client B needs `kasane_corroborate` on `kasane-writer`. The six checks must all print PASS: the reader lists and answers `kasane_retrieve`; A can propose; **B's corroboration of A's proposal counts (`corroborations` is 1: the two clients are two different actors)**; A cannot verify its own proposal. If both clients are seen as one actor the corroboration check fails with `corroborations=0`.

`--direct` replaces the gateway: the script sets `X-Ritsu-Client` itself for two made-up clients (`acceptance-a`, `acceptance-b`), needs no tokens, and reaches the two upstream ports directly (for example over an SSH tunnel with the same local port numbers, because of `--allowed-host`). It checks KASANE, the image and the ports, **not RITSU**.

Notes: the client id is determined by the token (one RITSU client, however many tokens it has, is one actor), so A and B must be two clients. The script writes one test proposal in `private/ritsu-acceptance` (its reference is printed first, a unique one per run); it stays a T0 candidate and is not returned by default. Archive it with `docker compose exec kasane-writer kasane-admin quarantine --ref <ref> --reason "acceptance run" --yes` (a dry run without `--yes`). Then `docker compose exec kasane-writer kasane-admin events --ref <ref>` must show actor `<id of A>` for the proposal and `<id of B>` for the corroboration (sessions `gw:<id>`). The script cannot check the trust boundary: confirm separately that the writer port is not reachable from another host.

## Verification status

- Verified by automated tests: the compose file renders (`docker compose config`), passes a copy of RITSU's compose policy, carries the labels (literal values) and loopback ports, enables writes only in the opt-in service, which takes its actor from the gateway header; two server instances share one Vault file and a proposal written through one is retrievable through the other; the HTTP transport, `/health` and annotations (`tests/test_mcp_http.py`).
- **Verified end to end on a RITSU acceptance VM (2026-12-06, #100; RITSU main at commit `cb72780`, single manual run):** the image builds from the prepared stack; `kasane-admin init` creates the Vault; `/health` answers and the containers are healthy; both candidates register in the admin UI and the tools are approved; through the gateway, `kasane_retrieve` (read-only endpoint) and `kasane_propose` / `kasane_corroborate` (writer endpoint) succeed; with two RITSU clients the KASANE event log records the **gateway client ids** as actors (one client creates, the other corroborates); a client that sends its own `X-Ritsu-Client` (or any `X-Ritsu-*`) is still recorded under its own id; a tool without an allow rule is refused by RITSU (`no_allow`); the read-only endpoint cannot write (`unpublished`). Found and fixed: variables in `ritsu.mcp.*` labels made RITSU reject the candidates ("variables are not expanded").
- **Re-checked on a clean Docker host without RITSU (2026-12-07, #100, `acceptance.py --direct` over an SSH tunnel, single run, merged stack):** the image builds from `prepare-stack.sh` output (64.5 MB), `kasane-admin init` creates the Vault, both services are healthy and `/health` answers; the six checks pass, twice in a row (a second run is a new, independent proposal); `kasane-admin events` shows the proposal under actor `acceptance-a` and the corroboration under `acceptance-b`; the writer port is not reachable from another host (loopback only); a write without the identity header is refused (`write refused: missing X-Ritsu-Client header`); the read-only endpoint lists only `kasane_retrieve`. The stack, its volume, network and image were removed afterwards. This does not repeat the gateway part (registration, `no_allow`, client-supplied `X-Ritsu-*` ignored), which was checked on 2026-12-06 above.
- **Not verified:** Claude Code (or another agent product) as the client; behaviour under load; the stack on the production RITSU host.
