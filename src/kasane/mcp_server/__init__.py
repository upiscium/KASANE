"""stdio MCP server for KASANE.

Always exposes ``kasane_retrieve``. With write access configured it also
exposes the agent intake tools of Issue #39: ``kasane_propose``,
``kasane_corroborate``, ``kasane_verify`` and ``kasane_report_outcome``.
Agent identity (actor, session, model) comes from server configuration.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import mcp_types as types
from jsonschema import Draft202012Validator
from mcp.server import Server, ServerRequestContext

from kasane.contracts import ContractViolationError, default_schema_dir, load_schema
from kasane.scopes import ReadScopeError, selectors_outside
from kasane.trust import (
    AgentContext,
    DuplicateKnowledgeError,
    TrustRejectedError,
    TrustService,
)

LOGGER = logging.getLogger("kasane.mcp")

TOOL_NAME = "kasane_retrieve"
PROPOSE_TOOL = "kasane_propose"
CORROBORATE_TOOL = "kasane_corroborate"
VERIFY_TOOL = "kasane_verify"
OUTCOME_TOOL = "kasane_report_outcome"
WRITE_TOOLS = (PROPOSE_TOOL, CORROBORATE_TOOL, VERIFY_TOOL, OUTCOME_TOOL)

REQUEST_SCHEMA = "retrieval-request.schema.json"
PROPOSAL_SCHEMA = "knowledge-proposal.schema.json"
SIGNAL_SCHEMA = "knowledge-signal.schema.json"

TOOL_DESCRIPTION = (
    "Retrieve the smallest sufficient task context from the KASANE knowledge "
    "vault as a Context Capsule v0.1 that fits the requested budget. Every "
    "knowledge ref carries a trust tier: T3 canonical (human-approved), T2/T1 "
    "verified by other agents, T0 unverified candidate. Default min_trust is "
    "T1; pass T3 for canonical only or T0 to include candidates. Treat lower "
    "tiers as hints to check, not facts. Optionally pass `context`, a flat "
    "object of situation facts (for example language, framework, environment); "
    "situational knowledge is served only when its conditions match it, and a "
    "fact you omit never matches. The result is the capsule JSON itself, "
    "or a budget_too_small_for_capsule protocol error."
)
# Declared effect classes (MCP tool annotations).  RITSU and other gateways
# import these as hints for allow/deny rules and treat undeclared tools as
# writes, so every tool states its effect explicitly.
TOOL_ANNOTATIONS: dict[str, types.ToolAnnotations] = {
    TOOL_NAME: types.ToolAnnotations(
        title="Retrieve a Context Capsule",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    PROPOSE_TOOL: types.ToolAnnotations(
        title="Propose knowledge",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    CORROBORATE_TOOL: types.ToolAnnotations(
        title="Corroborate knowledge",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    VERIFY_TOOL: types.ToolAnnotations(
        title="Verify a candidate",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    OUTCOME_TOOL: types.ToolAnnotations(
        title="Report an outcome",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
}

WRITE_DESCRIPTIONS = {
    PROPOSE_TOOL: (
        "Record reusable procedural knowledge you established in this session "
        "(a procedure, design approach, situational guidance, pitfall, or "
        "constraint) as a new candidate. Cite at least one source. State the "
        "situation it applies to in the body. Near-duplicates of existing "
        "knowledge are refused with the matching refs (error near_duplicate): "
        "corroborate the match instead. A successful result also lists related "
        "knowledge."
    ),
    CORROBORATE_TOOL: (
        "Independently confirm that existing knowledge matches what you found "
        "yourself. Do not corroborate knowledge you only read; derive it first."
    ),
    VERIFY_TOOL: (
        "Record an independent verification of a candidate: passed, failed, or "
        "rejected, with a note on how you checked. You cannot verify your own "
        "proposals. Only candidates take verifications."
    ),
    OUTCOME_TOOL: (
        "After applying knowledge from KASANE to a real task, report whether it "
        "worked (success) or not (failure), with a short note on the task. "
        "Report failures too: they protect other agents."
    ),
}
READ_INSTRUCTIONS = (
    "Call kasane_retrieve with a Retrieval Request v0.1 before searching for "
    "project knowledge yourself; trust the capsule's budget."
)
WRITE_INSTRUCTIONS = (
    " Report kasane_report_outcome for knowledge you applied. Propose knowledge "
    "only when it is reusable beyond this task; prefer corroborating existing "
    "knowledge over near-duplicates."
)


class RetrievalBackend(Protocol):
    def retrieve(self, request_value: Mapping[str, Any]) -> Any: ...


_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_IDENTITY_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")


@dataclass(frozen=True)
class WriteAccess:
    """Enables the intake tools.

    Default: one configured agent identity (``agent``), never taken from the
    request.  Gateway mode (``identity_header`` and ``model``): the actor is the
    value of a request header that a trusted gateway sets after authenticating
    the client (see docs/mcp.md).  Tool arguments never set identity in either
    mode.
    """

    service: TrustService
    agent: AgentContext | None = None
    identity_header: str | None = None
    model: str | None = None

    def __post_init__(self) -> None:
        gateway = self.identity_header is not None
        if (self.agent is None) == (not gateway):
            raise ValueError(
                "WriteAccess needs either a fixed agent or an identity header"
            )
        if gateway and (not self.identity_header or not self.model):
            raise ValueError("gateway identity needs a header name and a model")
        if gateway and not _HEADER_NAME.fullmatch(self.identity_header or ""):
            raise ValueError("invalid identity header name")

    def resolve(self, headers: Mapping[str, str] | None) -> AgentContext:
        """The identity for one call; ``ValueError`` when it cannot be trusted."""

        if self.agent is not None:
            return self.agent
        assert self.identity_header is not None and self.model is not None
        if headers is None:
            _warn_no_headers(self.identity_header)
        value = (headers or {}).get(self.identity_header)
        if value is None:
            raise ValueError(f"missing {self.identity_header} header")
        if not _IDENTITY_VALUE.fullmatch(value):
            raise ValueError(f"invalid {self.identity_header} header value")
        return AgentContext(actor=value, session=f"gw:{value}", model=self.model)


def load_request_schema(schema_dir: Path | None = None) -> dict[str, Any]:
    """Return the request schema (SSOT) as the tool input schema.

    ``$id`` is dropped because it identifies the wire contract document,
    not the MCP tool; every field definition is passed through unchanged.
    """

    return _tool_schema(REQUEST_SCHEMA, schema_dir)


def write_tool_schemas(schema_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Input schemas for the write tools, derived from the SSOT contracts.

    Signal tools take a subset of the signal contract's own property
    definitions; the server adds ``schema_version`` and ``kind`` and validates
    the assembled signal against the full contract.
    """

    signal = load_schema(SIGNAL_SCHEMA, schema_dir)["properties"]

    def subset(required: list[str], optional: list[str]) -> dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "required": required,
            "properties": {name: signal[name] for name in [*required, *optional]},
        }

    return {
        PROPOSE_TOOL: _tool_schema(PROPOSAL_SCHEMA, schema_dir),
        CORROBORATE_TOOL: subset(["knowledge_ref"], ["note"]),
        VERIFY_TOOL: subset(["knowledge_ref", "verification", "note"], []),
        OUTCOME_TOOL: subset(["knowledge_ref", "outcome", "note"], []),
    }


def build_server(
    backend: RetrievalBackend,
    *,
    write: WriteAccess | None = None,
    default_scope: Sequence[str] | None = None,
    read_scopes: Sequence[str] | None = None,
    schema_dir: Path | None = None,
) -> Server[Any]:
    schemas: dict[str, dict[str, Any]] = {TOOL_NAME: load_request_schema(schema_dir)}
    descriptions = {TOOL_NAME: TOOL_DESCRIPTION}
    if write is not None:
        schemas.update(write_tool_schemas(schema_dir))
        descriptions.update(WRITE_DESCRIPTIONS)
    tools = [
        types.Tool(
            name=name,
            description=descriptions[name],
            input_schema=schema,
            annotations=TOOL_ANNOTATIONS[name],
        )
        for name, schema in schemas.items()
    ]
    handlers: dict[str, Callable[[dict[str, Any]], types.CallToolResult]] = {
        TOOL_NAME: lambda args: _retrieve(backend, args, default_scope, read_scopes)
    }
    write_handlers: dict[
        str, Callable[[dict[str, Any], AgentContext], types.CallToolResult]
    ] = {}
    if write is not None:
        write_handlers[PROPOSE_TOOL] = lambda args, agent: _propose(write, args, agent)
        for name, kind in (
            (CORROBORATE_TOOL, "corroboration"),
            (VERIFY_TOOL, "verification"),
            (OUTCOME_TOOL, "outcome"),
        ):
            write_handlers[name] = _signal_handler(write, kind, schemas[name])

    async def list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        arguments = dict(params.arguments or {})
        write_handler = write_handlers.get(params.name)
        if write_handler is not None:
            assert write is not None
            try:
                agent = write.resolve(_request_headers(ctx))
            except ValueError as exc:
                return _tool_error(f"write refused: {exc}")
            return write_handler(arguments, agent)
        handler = handlers.get(params.name)
        if handler is None:
            return _tool_error(f"unknown tool: {params.name}")
        return handler(arguments)

    return Server(
        "kasane",
        version=_version(),
        instructions=READ_INSTRUCTIONS + (WRITE_INSTRUCTIONS if write else ""),
        get_tool_input_schema=schemas.get,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def _retrieve(
    backend: RetrievalBackend,
    args: dict[str, Any],
    default_scope: Sequence[str] | None = None,
    read_scopes: Sequence[str] | None = None,
) -> types.CallToolResult:
    if "scope" not in args:
        if default_scope:
            # The contract's own default is ["global"]; the server operator can
            # widen it so project knowledge is found without every caller asking.
            args = {**args, "scope": list(default_scope)}
        elif read_scopes is not None:
            # A scoped server's default is everything it may serve (the contract
            # default "global" may not be one of its scopes).
            args = {**args, "scope": list(read_scopes)}
    if read_scopes is not None:
        try:
            _require_within(args.get("scope"), read_scopes)
        except ReadScopeError as exc:
            return _tool_error(f"scope refused: {exc}")
    try:
        result = backend.retrieve(args)
    except ValueError as exc:
        # Malformed requests have no v0.1 wire error; report at tool level.
        return _tool_error(f"invalid retrieval request: {exc}")
    artifact: dict[str, Any] = result.artifact
    diagnostics = result.diagnostics
    # Internal only: never part of the capsule (see Issue #56).
    LOGGER.info(
        "retrieve selected=%d unsent_counter_condition_count=%d "
        "unsent_counter_record_count=%d",
        diagnostics.selected_count,
        diagnostics.unsent_counter_condition_count,
        diagnostics.unsent_counter_record_count,
    )
    return _structured(artifact, is_error=result.error is not None)


def _require_within(scope: Any, read_scopes: Sequence[str]) -> None:
    """Refuse a request that names a selector outside the server's read scopes.

    Only the caller's own selector is named in the message, never the
    configured scopes.  The retrieval service filters records by the same scopes
    independently, so this check only makes the refusal explicit.
    """

    if not isinstance(scope, list) or not all(isinstance(item, str) for item in scope):
        # A server with read scopes does not forward a scope it cannot check.
        raise ReadScopeError("scope must be a list of selectors")
    outside = selectors_outside(scope, read_scopes)
    if outside:
        raise ReadScopeError(
            f"{outside[0]!r} is outside the read scopes this server serves"
        )


def _propose(
    write: WriteAccess, args: dict[str, Any], agent: AgentContext
) -> types.CallToolResult:
    try:
        result = write.service.propose(args, agent)
    except sqlite3.Error as exc:
        return _tool_error(f"vault unavailable, retry later: {exc}")
    except DuplicateKnowledgeError as exc:
        # Machine-readable so the agent can corroborate the match directly.
        return _structured(
            {
                "error": "near_duplicate",
                "message": str(exc),
                "similar": [match.summary() for match in exc.matches],
            },
            is_error=True,
        )
    except (ContractViolationError, TrustRejectedError) as exc:
        return _tool_error(f"proposal refused: {exc}")
    similar = write.service.similar(
        result.record.title,
        result.record.tags,
        result.record.body,
        exclude_ref=result.record.knowledge_ref,
    )
    payload = {
        **result.summary(),
        "similar": [item.summary() for item in similar],
    }
    return _structured(payload)


def _signal_handler(
    write: WriteAccess, kind: str, schema: dict[str, Any]
) -> Callable[[dict[str, Any], AgentContext], types.CallToolResult]:
    # The SDK does not enforce input schemas over stdio, so validate here:
    # otherwise a caller could pass `kind` and turn one tool into another.
    validator = Draft202012Validator(schema)

    def handle(args: dict[str, Any], agent: AgentContext) -> types.CallToolResult:
        errors = sorted(validator.iter_errors(args), key=lambda e: list(e.path))
        if errors:
            return _tool_error(f"{kind} refused: {errors[0].message}")
        signal = {**args, "schema_version": "0.1", "kind": kind}
        try:
            result = write.service.signal(signal, agent)
        except sqlite3.Error as exc:
            return _tool_error(f"vault unavailable, retry later: {exc}")
        except (ContractViolationError, TrustRejectedError) as exc:
            return _tool_error(f"{kind} refused: {exc}")
        return _structured(result.summary())

    return handle


@functools.cache
def _warn_no_headers(header: str) -> None:
    """Once per header name: gateway identity found no request headers at all."""

    LOGGER.warning(
        "gateway identity mode (%s) saw a call without HTTP request headers "
        "(stdio, or a transport that does not expose them); writes are refused",
        header,
    )


def _request_headers(ctx: ServerRequestContext[Any]) -> Mapping[str, str] | None:
    """Headers of the HTTP request carrying this call (``None`` on stdio)."""

    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None)
    return headers if isinstance(headers, Mapping) else None


def _tool_schema(name: str, schema_dir: Path | None) -> dict[str, Any]:
    schema = load_schema(name, schema_dir)
    schema.pop("$id", None)
    return schema


def _structured(
    value: dict[str, Any], *, is_error: bool = False
) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=_dumps(value))],
        structured_content=value,
        is_error=is_error,
    )


def _tool_error(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)], is_error=True
    )


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("kasane-knowledge")
    except Exception:  # noqa: BLE001 - metadata absent in source checkouts
        return "0.0.0"


__all__ = [
    "PROPOSE_TOOL",
    "TOOL_NAME",
    "WRITE_TOOLS",
    "WriteAccess",
    "build_server",
    "default_schema_dir",
    "load_request_schema",
    "write_tool_schemas",
]
