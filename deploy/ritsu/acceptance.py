#!/usr/bin/env python3
"""Acceptance run for KASANE behind a running RITSU gateway (#100).

Run it from a machine that can reach the gateway, after the stack is registered and
published (docs/ritsu.md, "Acceptance on a running stack").  It uses two RITSU
clients A and B and checks what the tests cannot: that the real gateway sets the
identity header and that KASANE records each client as its own writer.

    # With --direct there is no gateway and no token: the script plays the gateway and
    # sets X-Ritsu-Client for two made-up clients (a check of KASANE alone).
    export RITSU_TOKEN_A=...   # token of client A (never put tokens on the command line)
    export RITSU_TOKEN_B=...   # token of client B
    python deploy/ritsu/acceptance.py \
        --reader-url https://<ritsu-host>/kasane/kasane/ \
        --writer-url https://<ritsu-host>/kasane-writer/kasane-writer/

Client A needs `kasane_retrieve` on the reader and `kasane_propose` and `kasane_verify`
on the writer; client B needs `kasane_corroborate` on the writer.  Every check
prints PASS or FAIL; the exit code is 1 if any check failed.  It writes one test
proposal under a unique reference in the `private/ritsu-acceptance` namespace (the
reference is printed first).  With one corroboration it stays a T0 candidate (two are
needed to become verified) and is not returned by default; archive it afterwards with
`kasane-admin quarantine --ref <ref> --reason "acceptance run" --yes` (dry run without
`--yes`).  Needs the `mcp` package (`pip install mcp`).
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
from typing import Any

import anyio
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

try:  # current releases of the mcp package use httpx2, older ones httpx
    import httpx2 as httpx
except ImportError:  # pragma: no cover - depends on the installed mcp
    import httpx  # type: ignore[no-redef]

RESULTS: list[tuple[str, bool, str]] = []
# --direct: no gateway; the "tokens" below stand for two client ids and the script
# sets the identity header itself, as the gateway would.
DIRECT_IDS = {"direct-a": "acceptance-a", "direct-b": "acceptance-b"}


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def error_text(result: Any) -> str:
    """The text parts of a tool result (a failed call carries its error here)."""

    text = " ".join(getattr(part, "text", "") for part in result.content)
    return text if len(text) <= 200 else text[:200] + "…"


def reason(result: Any) -> str:
    """Why a call failed, for the check's detail (empty on success)."""

    if not result.is_error:
        return ""
    return error_text(result) or "the tool returned an error without text"


def client(url: str, token: str) -> Client:
    if token in DIRECT_IDS:
        headers = {"X-Ritsu-Client": DIRECT_IDS[token]}
    else:
        headers = {"Authorization": f"Bearer {token}"}
    http = httpx.AsyncClient(headers=headers, timeout=30)
    return Client(streamable_http_client(url, http_client=http))


async def tools(url: str, token: str) -> list[str]:
    async with client(url, token) as c:
        return sorted(t.name for t in (await c.list_tools()).tools)


async def call(url: str, token: str, tool: str, args: dict[str, Any]) -> Any:
    async with client(url, token) as c:
        return await c.call_tool(
            tool, args
        )  # a tool error is a result, not an exception


async def run(args: argparse.Namespace) -> None:
    if getattr(args, "direct", False):
        token_a, token_b = "direct-a", "direct-b"
        print(
            "DIRECT mode: no gateway; the script sets X-Ritsu-Client itself. This "
            "checks KASANE (image, ports, identity handling), not RITSU."
        )
    else:
        token_a = os.environ.get("RITSU_TOKEN_A", "")
        token_b = os.environ.get("RITSU_TOKEN_B", "")
    if not token_a or not token_b:
        sys.exit("set RITSU_TOKEN_A and RITSU_TOKEN_B in the environment")
    run_id = (
        f"{int(time.time())}-{secrets.token_hex(4)}"  # unique even within one second
    )
    # A near-duplicate of an earlier run's proposal is refused (similarity >= 0.5), so
    # title and body are random words: every run is a new, distinct proposal.
    ref = f"vault://private/ritsu-acceptance/check-{run_id}"
    print(f"test reference: {ref}")

    names = await tools(args.reader_url, token_a)
    check(
        "reader: client A sees kasane_retrieve", "kasane_retrieve" in names, str(names)
    )

    read = await call(
        args.reader_url,
        token_a,
        "kasane_retrieve",
        {
            "schema_version": "0.1",
            "query": "acceptance",
            "scope": ["global"],
            "mode": "fast",
            "budget": {"max_tokens": 1000, "max_bytes": 4000, "max_evidence_items": 2},
        },
    )
    check(
        "reader: a retrieve call succeeds through the gateway",
        not read.is_error,
        reason(read),
    )

    names_w = await tools(args.writer_url, token_a)
    check(
        "writer: client A sees kasane_propose",
        "kasane_propose" in names_w,
        str(names_w),
    )

    proposal = {
        "schema_version": "0.1",
        "knowledge_ref": ref,
        "knowledge_type": "procedure",
        "title": f"acceptance {secrets.token_hex(3)} {secrets.token_hex(3)}",
        "body": " ".join(
            secrets.token_hex(4) for _ in range(16)
        ),  # no overlap with earlier runs
        "sources": [{"source_type": "session", "handle": "ritsu-acceptance"}],
    }
    written = await call(args.writer_url, token_a, "kasane_propose", proposal)
    check(
        "writer: client A can propose through the gateway",
        not written.is_error,
        reason(written),
    )

    corroborated = await call(
        args.writer_url,
        token_b,
        "kasane_corroborate",
        {"knowledge_ref": ref, "note": "independent confirmation from client B"},
    )
    # A missing key stays None and fails the check below on purpose (fail closed): do
    # not default it to 0, which would hide a change in the server's result shape.
    counted = (corroborated.structured_content or {}).get("corroborations")
    if corroborated.is_error:
        why = reason(corroborated)
    elif counted != 1:
        why = f"corroborations={counted}; 0 means both clients were seen as ONE actor"
    else:
        why = ""
    check(
        "writer: B's corroboration of A's proposal counts (two different actors)",
        not corroborated.is_error and counted == 1,
        why,
    )

    own = await call(
        args.writer_url,
        token_a,
        "kasane_verify",
        {"knowledge_ref": ref, "verification": "passed", "note": "the author"},
    )
    refused = error_text(own)
    self_refused = own.is_error and "self-verification is not allowed" in refused
    check(
        "writer: the author A cannot verify its own proposal",
        self_refused,
        ""
        if self_refused
        else f"not refused as self-verification ({refused or 'no error'}): "
        "if RITSU denied the tool, allow kasane_verify for client A",
    )

    print(
        "\nNow check on the KASANE host that the two writes carry two different "
        "actors (actor = <client_id>, session = gw:<client_id>):\n"
        f"  docker compose exec kasane-writer kasane-admin events --ref {ref}\n"
        "and in RITSU's access log that the writer upstream shows `identity` true "
        "and the reader upstream `identity` false."
    )


def http_url(value: str) -> str:
    if not value.startswith(("http://", "https://")):
        raise argparse.ArgumentTypeError(f"not an http(s) URL: {value!r}")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--reader-url", required=True, type=http_url)
    parser.add_argument("--writer-url", required=True, type=http_url)
    parser.add_argument(
        "--direct",
        action="store_true",
        help="no gateway: send X-Ritsu-Client yourself (tests KASANE only; the upstream "
        "must be reachable from you, for example over an SSH tunnel)",
    )
    anyio.run(run, parser.parse_args())
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
