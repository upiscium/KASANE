"""Streamable HTTP transport for ``kasane-mcp`` (RITSU upstream contract, #64).

Stateless JSON responses at ``/mcp`` plus ``GET /health``.  The gateway in
front authenticates clients, so this app has no authentication of its own and
binds to loopback unless a host is given explicitly.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from mcp.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from kasane.retrieval.service import Level0RetrievalService

HEALTH_PATH = "/health"
MCP_PATH = "/mcp"

HealthCheck = Callable[[], str | None]


def vault_health(service: Level0RetrievalService) -> HealthCheck:
    """A cheap check: the Vault opens and the derived index file is usable.

    Returns ``None`` when healthy, otherwise a short reason (never record
    contents or paths of knowledge).
    """

    def check() -> str | None:
        try:
            service.repository.ping()
        except (sqlite3.Error, OSError):
            return "vault unavailable"
        try:
            connection = sqlite3.connect(service.index.database_path, timeout=5.0)
            try:
                connection.execute("SELECT 1").fetchone()
            finally:
                connection.close()
        except (sqlite3.Error, OSError):
            return "index unavailable"
        return None

    return check


def build_http_app(
    server: Server[Any],
    health: HealthCheck,
    *,
    host: str = "127.0.0.1",
    allowed_hosts: list[str] | None = None,
) -> Starlette:
    """The ASGI app: stateless Streamable HTTP at ``/mcp`` and ``/health``."""

    async def health_endpoint(request: Request) -> PlainTextResponse:
        reason = health()
        if reason is None:
            return PlainTextResponse("ok")
        return PlainTextResponse(reason, status_code=503)

    security = None
    if allowed_hosts:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[],
        )
    return server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=True,
        stateless_http=True,
        host=host,
        transport_security=security,
        custom_starlette_routes=[
            Route(HEALTH_PATH, endpoint=health_endpoint, methods=["GET"])
        ],
    )
