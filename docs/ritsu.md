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

- **Decided direction:** RITSU sends its authenticated `client_id` as the request header `X-Ritsu-Client` to upstreams that opt in (RITSU #50, label `ritsu.mcp.identity: header`), and KASANE reads it as the writer actor with `--trusted-identity-header X-Ritsu-Client` (implemented, see [`mcp.md`](mcp.md); needs `--allow-write` and `--model`). One KASANE instance then serves many clients and records each as its own actor. This mode is **not enabled in `deploy/ritsu/compose.yml` yet**: turn it on only once RITSU sends the header, because without it every write is refused.
- **Fallback (works without RITSU #50):** the optional `kasane-writer` service runs under one **fixed** identity from its configuration (`KASANE_WRITER_ACTOR`, `KASANE_WRITER_MODEL`, session = actor). Every RITSU client allowed to use its write tools is, to KASANE, that one writer, and the session is the actor name, so the independence key `(actor, session)` is the same for all of them. Consequence: those clients cannot corroborate each other, and a lone writer cannot lift its own knowledge above the lowest tier by itself. Run one writer service per independent identity (copy the service with another actor, port and endpoint name) if independence matters.
- Reading needs no identity.

## Data, backup and sharing

- The Vault is one SQLite file (WAL) in the named volume `kasane-data`, mounted at `/data` by both services; the derived index is rebuilt from it and can be deleted. Readers and one writer can run at the same time.
- Back up the Vault with `sqlite3 vault.db ".backup <file>"` (not a plain file copy while running); the volume also holds the disposable `index.db`.
- Do not run two writers against the same Vault with the same actor and session; give each writer its own actor.

## Privacy and trust boundaries

- RITSU authenticates and audits clients; KASANE trusts everything that reaches its port. Keep it reachable only from the gateway (loopback mapping, internal network). Bypassing the gateway is not prevented (RITSU lists it as Not Supported).
- `private/*` knowledge is returned to any client allowed to call `kasane_retrieve` that names that scope; KASANE has no read ACL yet (#69). Use separate Vaults or endpoint-level allow rules for restricted audiences.
- Level 2 (when it exists) sends knowledge text to the configured LLM endpoint; judging whether that endpoint is external and whether private knowledge may go there is the operator's responsibility (`level-2-librarian.md`).

## Verification status

- Verified by automated tests: the compose file renders (`docker compose config`), passes a copy of RITSU's compose policy, carries the four labels and loopback ports, enables writes only in the opt-in service; two server instances share one Vault file and a proposal written through one is retrievable through the other; the HTTP transport, `/health` and annotations (`tests/test_mcp_http.py`).
- **Not verified:** building the image and running the containers (no container runtime was available to the author), and registration, catalog fetch and calls through a running RITSU gateway. Do these on the acceptance VM before relying on the stack.
