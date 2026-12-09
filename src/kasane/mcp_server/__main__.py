"""``kasane-mcp`` command line: ``serve`` (stdio MCP) and ``seed-fixture`` (dev)."""

from __future__ import annotations

import argparse
import os
import re
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

import anyio
from mcp.server.stdio import stdio_server

from kasane.mcp_server import WriteAccess, build_server
from kasane.retrieval.librarian import LibrarianConfig
from kasane.retrieval.librarian_log import LibrarianLog, default_log_path
from kasane.retrieval.llm import LLMValidationError
from kasane.retrieval.openai_embeddings import level1_providers_from_env
from kasane.retrieval.openai_llm import llm_provider_from_env
from kasane.retrieval.request import parse_retrieval_request
from kasane.retrieval.service import Level0RetrievalService, Level1RetrievalService
from kasane.scopes import selectors_outside
from kasane.trust import AgentContext, TrustPolicyConfig, TrustService
from kasane.vault.repository import VaultRepository

VAULT_ENV = "KASANE_VAULT_PATH"
INDEX_ENV = "KASANE_INDEX_PATH"
ACTOR_ENV = "KASANE_ACTOR"
MODEL_ENV = "KASANE_MODEL"
SESSION_ENV = "KASANE_SESSION"
SCOPES_ENV = "KASANE_WRITE_SCOPES"
READ_SCOPES_ENV = "KASANE_READ_SCOPES"
DEFAULT_SCOPES_ENV = "KASANE_DEFAULT_SCOPES"
IDENTITY_HEADER_ENV = "KASANE_TRUSTED_IDENTITY_HEADER"
TRANSPORT_ENV = "KASANE_MCP_TRANSPORT"
HOST_ENV = "KASANE_MCP_HOST"
PORT_ENV = "KASANE_MCP_PORT"
DEFAULT_FIXTURE = (
    Path(__file__).resolve().parents[3] / "evaluation/level0/knowledge-fixture.json"
)


def _env_port() -> int:
    raw = os.environ.get(PORT_ENV, "8000")
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise SystemExit(f"kasane-mcp: {PORT_ENV} must be an integer in 1..65535")
    return port


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kasane-mcp", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser(
        "serve", help="run the MCP server (stdio by default, or Streamable HTTP)"
    )
    serve.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=os.environ.get(TRANSPORT_ENV, "stdio"),
        help="stdio (default) or stateless Streamable HTTP at /mcp with /health",
    )
    serve.add_argument(
        "--host",
        default=os.environ.get(HOST_ENV, "127.0.0.1"),
        help="HTTP bind address (default 127.0.0.1; use 0.0.0.0 only in a container)",
    )
    serve.add_argument("--port", type=int, default=_env_port())
    serve.add_argument(
        "--allowed-host",
        action="append",
        dest="allowed_hosts",
        help="accepted Host header (repeatable, e.g. 127.0.0.1:18000); enables "
        "DNS-rebinding protection",
    )
    serve.add_argument("--vault", default=os.environ.get(VAULT_ENV))
    serve.add_argument("--index", default=os.environ.get(INDEX_ENV))
    serve.add_argument(
        "--default-scope",
        action="append",
        dest="default_scopes",
        help="scope used when a retrieve request omits it (repeatable), "
        "e.g. global and project/kasane",
    )
    serve.add_argument(
        "--allow-write",
        action="store_true",
        help="expose propose/corroborate/verify/report_outcome (off by default)",
    )
    serve.add_argument(
        "--trusted-identity-header",
        default=os.environ.get(IDENTITY_HEADER_ENV),
        metavar="NAME",
        help="take the writer actor from this request header (e.g. X-Ritsu-Client) "
        "that a trusted gateway sets; HTTP only, needs --allow-write and --model, "
        "replaces --actor/--session. Only for a port reachable solely from the gateway",
    )
    serve.add_argument("--actor", default=os.environ.get(ACTOR_ENV))
    serve.add_argument("--model", default=os.environ.get(MODEL_ENV))
    serve.add_argument(
        "--session",
        default=os.environ.get(SESSION_ENV),
        help="independence key; defaults to a fresh id per server process",
    )
    serve.add_argument(
        "--read-scope",
        action="append",
        dest="read_scopes",
        help="scope this server may serve (repeatable), e.g. project/kasane or "
        "global; a request cannot widen it; omitted = everything, including "
        "private/* (docs/trust.md)",
    )
    serve.add_argument(
        "--write-scope",
        action="append",
        dest="write_scopes",
        help="allowed namespace for writes (repeatable), e.g. project/kasane",
    )

    seed = commands.add_parser(
        "seed-fixture", help="create a NEW dev Vault from the Level 0 fixture"
    )
    seed.add_argument("--vault", required=True)
    seed.add_argument("--fixture", default=str(DEFAULT_FIXTURE))

    args = parser.parse_args(argv)
    if args.command == "seed-fixture":
        from kasane.evaluation.level0 import seed_fixture_vault

        try:
            count = seed_fixture_vault(args.fixture, args.vault)
        except FileExistsError as exc:
            parser.exit(2, f"kasane-mcp: {exc}\n")
        print(f"seeded {args.vault} with {count} canonical records", file=sys.stderr)
        return 0

    if args.trusted_identity_header and not args.allow_write:
        parser.exit(
            2,
            "kasane-mcp: --trusted-identity-header only matters with --allow-write\n",
        )
    vault = _require_vault(parser, args.vault)
    repository = VaultRepository(vault)
    args.read_scope_values = _read_scopes(parser, args)
    # One policy config for retrieval labels and intake, so T2 means the
    # same thing in capsules and in the approval queue.
    policy = TrustPolicyConfig()
    service = Level0RetrievalService(
        repository,
        args.index,
        trust_policy=policy,
        read_scopes=args.read_scope_values,
    )
    service.rebuild_index()
    write = (
        _write_access(parser, args, repository, policy) if args.allow_write else None
    )
    default_scope = _default_scope(parser, args.default_scopes)
    _require_default_within_read(parser, default_scope, args.read_scope_values)
    backend = _retrieval_backend(parser, service)
    server = build_server(
        backend,
        write=write,
        default_scope=default_scope,
        read_scopes=args.read_scope_values,
    )

    if args.transport == "streamable-http":
        import uvicorn

        from kasane.mcp_server.http import build_http_app, vault_health

        app = build_http_app(
            server,
            vault_health(service),
            host=args.host,
            allowed_hosts=args.allowed_hosts,
        )
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
        return 0

    async def run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream, write_stream, server.create_initialization_options()
            )

    anyio.run(run)
    return 0


def _retrieval_backend(
    parser: argparse.ArgumentParser,
    level0: Level0RetrievalService,
    environ: Mapping[str, str] | None = None,
) -> Level0RetrievalService | Level1RetrievalService:
    """Level 0, or the Level 2 capable service when an LLM endpoint is configured.

    Level 2 is off unless ``KASANE_LLM_BASE_URL`` and ``KASANE_LLM_MODEL`` are
    set (docs/llm-provider.md).  The operator is told at startup where knowledge
    text can be sent; judging whether that endpoint is acceptable is theirs.
    """

    env = os.environ if environ is None else environ
    try:
        provider = llm_provider_from_env(env)
    except LLMValidationError as exc:
        parser.exit(2, f"kasane-mcp: invalid LLM configuration: {exc}\n")
    try:
        level1 = level1_providers_from_env(env)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(2, f"kasane-mcp: invalid embedding configuration: {exc}\n")
    if level1 is not None:
        print(
            f"kasane-mcp: Level 1 enabled with embeddings {level1[0].provider_id}, "
            f"model {level1[0].model_id}, reranker {level1[1].provider_id}; modes "
            "auto/thorough may send knowledge text, including private knowledge, to "
            "these endpoints (docs/embedding-provider.md)",
            file=sys.stderr,
        )
    embedding, reranker = level1 if level1 is not None else (None, None)
    if provider is None:
        if level1 is None:
            return level0
        return Level1RetrievalService(
            level0,
            embedding_provider=embedding,
            rerank_provider=reranker,
            semantic_policy="reorder",
        )
    config = _librarian_config(parser, env)
    print(
        f"kasane-mcp: Level 2 enabled with provider {provider.provider_id}, model "
        f"{provider.model_id}; modes auto/thorough may send knowledge text, including "
        "private knowledge, to this endpoint (docs/level-2-librarian.md)",
        file=sys.stderr,
    )
    log_path = Path(
        env.get("KASANE_LIBRARIAN_LOG")
        or default_log_path(level0.repository.database_path)
    )
    print(
        f"kasane-mcp: every Level 2 run is recorded in {log_path} "
        "(inspect with `kasane-admin librarian-log`)",
        file=sys.stderr,
    )
    return Level1RetrievalService(
        level0,
        embedding_provider=embedding,
        rerank_provider=reranker,
        semantic_policy="reorder",
        llm_provider=provider,
        librarian_config=config,
        librarian_log=LibrarianLog(log_path),
    )


def _librarian_config(
    parser: argparse.ArgumentParser, environ: Mapping[str, str]
) -> LibrarianConfig:
    """Level 2 settings from the environment (defaults: the owner-approved ones)."""

    chars = environ.get("KASANE_LEVEL2_EXCERPT_CHARS")
    try:
        return LibrarianConfig(
            plan_uses_task=environ.get("KASANE_LEVEL2_PLAN_USES_TASK", "1") != "0",
            excerpt_chars=int(chars) if chars else LibrarianConfig().excerpt_chars,
        )
    except ValueError as exc:
        parser.exit(2, f"kasane-mcp: invalid Level 2 setting: {exc}\n")


def _default_scope(
    parser: argparse.ArgumentParser, values: list[str] | None
) -> list[str] | None:
    if values is None and (env := os.environ.get(DEFAULT_SCOPES_ENV)) is not None:
        values = [value.strip() for value in env.split(",") if value.strip()]
        if not values:
            parser.exit(2, f"kasane-mcp: {DEFAULT_SCOPES_ENV} is set but empty\n")
    if not values:
        return None
    probe = {
        "schema_version": "0.1",
        "query": "probe",
        "mode": "fast",
        "scope": values,
        "budget": {"max_tokens": 1, "max_bytes": 1, "max_evidence_items": 1},
    }
    try:
        parse_retrieval_request(probe)  # fail at startup, not on every call
    except ValueError as exc:
        parser.exit(2, f"kasane-mcp: invalid --default-scope: {exc}\n")
    return values


def _read_scopes(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> list[str] | None:
    values: list[str] | None = args.read_scopes
    if values is None and (env := os.environ.get(READ_SCOPES_ENV)) is not None:
        values = [value.strip() for value in env.split(",") if value.strip()]
        if not values:
            # An empty value must not silently mean "everything".
            parser.exit(
                2,
                f"kasane-mcp: {READ_SCOPES_ENV} is set but empty; unset it to serve "
                "every scope or list at least one\n",
            )
    if values is None:
        return None
    probe = {
        "schema_version": "0.1",
        "query": "probe",
        "mode": "fast",
        "scope": values,
        "budget": {"max_tokens": 1, "max_bytes": 1, "max_evidence_items": 1},
    }
    try:
        parse_retrieval_request(probe)  # same grammar as a request selector
    except ValueError as exc:
        parser.exit(2, f"kasane-mcp: invalid --read-scope: {exc}\n")
    return values


def _require_default_within_read(
    parser: argparse.ArgumentParser,
    default_scope: Sequence[str] | None,
    read_scopes: Sequence[str] | None,
) -> None:
    outside = selectors_outside(default_scope or [], read_scopes)
    if outside:
        parser.exit(
            2,
            f"kasane-mcp: --default-scope {outside[0]!r} is outside the --read-scope "
            "values\n",
        )


def _gateway_write_access(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    repository: VaultRepository,
    policy: TrustPolicyConfig,
) -> WriteAccess:
    header = args.trusted_identity_header
    if args.transport != "streamable-http":
        parser.exit(
            2, "kasane-mcp: --trusted-identity-header needs the HTTP transport\n"
        )
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", header):
        parser.exit(2, "kasane-mcp: invalid --trusted-identity-header name\n")
    if not args.model:
        parser.exit(
            2, f"kasane-mcp: --trusted-identity-header needs --model/{MODEL_ENV}\n"
        )
    if args.actor or args.session:
        parser.exit(
            2,
            "kasane-mcp: --actor/--session conflict with --trusted-identity-header: "
            "the actor comes from the gateway header\n",
        )
    scopes = _write_scopes(parser, args)
    return WriteAccess(
        TrustService(
            repository,
            policy,
            write_scopes=scopes,
            read_scopes=args.read_scope_values,
        ),
        identity_header=header,
        model=args.model,
    )


def _write_access(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    repository: VaultRepository,
    policy: TrustPolicyConfig,
) -> WriteAccess:
    if args.trusted_identity_header:
        return _gateway_write_access(parser, args, repository, policy)
    if not args.actor or not args.model:
        parser.exit(
            2,
            f"kasane-mcp: --allow-write needs --actor/{ACTOR_ENV} and "
            f"--model/{MODEL_ENV}: trust is counted per writer identity\n",
        )
    try:
        agent = AgentContext(
            actor=args.actor,
            session=args.session or f"proc-{uuid.uuid4().hex}",
            model=args.model,
        )
    except ValueError as exc:
        parser.exit(2, f"kasane-mcp: {exc}\n")
    scopes = _write_scopes(parser, args)
    return WriteAccess(
        TrustService(
            repository,
            policy,
            write_scopes=scopes,
            read_scopes=args.read_scope_values,
        ),
        agent,
    )


def _write_scopes(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> list[str] | None:
    scopes: list[str] | None = args.write_scopes
    env_scopes = os.environ.get(SCOPES_ENV)
    if scopes is None and env_scopes is not None:
        scopes = [scope.strip() for scope in env_scopes.split(",") if scope.strip()]
        if not scopes:
            # Ambiguous: an empty value must not silently mean "everywhere".
            parser.exit(
                2,
                f"kasane-mcp: {SCOPES_ENV} is set but empty; unset it to allow "
                "all namespaces or list at least one scope\n",
            )
    return scopes


def _require_vault(parser: argparse.ArgumentParser, value: str | None) -> Path:
    if not value:
        parser.exit(2, f"kasane-mcp: set --vault or {VAULT_ENV}\n")
    path = Path(value).expanduser()
    if not path.is_file():
        # VaultRepository would silently create an empty Vault here.
        parser.exit(
            2,
            f"kasane-mcp: Vault DB not found: {path} "
            "(create one, or run `kasane-mcp seed-fixture` for a dev Vault)\n",
        )
    return path


if __name__ == "__main__":
    raise SystemExit(main())
