"""``kasane-admin``: the operator's tools (approval queue, audit, emergency stop).

Humans act here only at the top tier (approve/reject T2 items), in
emergencies (freeze, block, quarantine) and for maintenance (move). See
docs/trust.md and Issue #40.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kasane.admin_auth import (
    DEFAULT_USER,
    default_credentials_path,
    make_credentials,
    write_credentials,
)
from kasane.conditions import InvalidConditionError, validate_conditions
from kasane.retrieval.librarian_log import LibrarianLog, default_log_path
from kasane.trust import (
    OPERATOR_ACTOR,
    TrustPolicyConfig,
    TrustRejectedError,
    TrustService,
)
from kasane.trust.service import parse_since
from kasane.vault.errors import VaultError
from kasane.vault.models import KnowledgeStatus
from kasane.vault.repository import VaultRepository

VAULT_ENV = "KASANE_VAULT_PATH"
EXCERPT_CHARS = 160


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            payload = _init(parser, args)
        elif args.command == "web":
            from kasane.admin_web import run_web

            return run_web(
                TrustService(
                    VaultRepository(_require_vault(parser, args.vault)),
                    TrustPolicyConfig(),
                ),
                host=args.host,
                port=args.port,
                allow_non_loopback=args.allow_non_loopback,
                allowed_hosts=args.allowed_hosts,
                credentials_path=args.credentials,
                session_hours=args.session_hours,
                cookie_secure=args.cookie_secure,
                forwarded_allow_ips=args.forwarded_allow_ips,
            )
        elif args.command == "web-password":
            payload = _web_password(parser, args)
        elif args.command == "librarian-log":
            payload, code = _librarian_log(args)
            _emit(payload, as_json=args.json)
            return code
        else:
            service = TrustService(
                VaultRepository(_require_vault(parser, args.vault)), TrustPolicyConfig()
            )
            payload = _dispatch(service, args)
            if args.command == "conditions-audit":
                _emit(payload, as_json=args.json)
                return 1 if payload else 0
    except (TrustRejectedError, VaultError, ValueError, sqlite3.Error, OSError) as exc:
        # Operator input errors and refusals: a message, never a traceback.
        parser.exit(1, f"kasane-admin: {exc}\n")
    _emit(payload, as_json=args.json)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kasane-admin", description=__doc__)
    parser.add_argument("--vault", default=os.environ.get(VAULT_ENV))
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "init",
        help="create an empty Vault (default: $KASANE_DATA_ROOT or "
        "~/.local/state/KASANE/vault.db); safe to re-run",
    )
    sub.add_parser("status", help="write gates, counts by status, queue size")
    sub.add_parser("queue", help="T2 items awaiting human approval")
    web_password = sub.add_parser(
        "web-password",
        help="set or change the login of the approval web page (reads the password "
        "from the terminal, or one line from stdin; never from the command line)",
    )
    web_password.add_argument(
        "--user", default=DEFAULT_USER, help=f"user name (default: {DEFAULT_USER})"
    )
    web_password.add_argument(
        "--credentials",
        metavar="PATH",
        help="login file (default: beside the Vault, vault.admin-web.json)",
    )
    web = sub.add_parser(
        "web",
        help="a web page for the approval queue (approve / reject), meant to run "
        "as a standing service; sign in with the login set by web-password; "
        "loopback only by default",
    )
    web.add_argument(
        "--credentials",
        metavar="PATH",
        help="login file (default: beside the Vault, vault.admin-web.json)",
    )
    web.add_argument(
        "--session-hours",
        type=float,
        default=24.0,
        help="how long a sign-in lasts (default: 24)",
    )
    web.add_argument(
        "--cookie-secure",
        action="store_true",
        # A compose file cannot switch a flag on and off, so the environment
        # variable KASANE_ADMIN_COOKIE_SECURE=1 (or true/yes/on) does the same.
        default=os.environ.get("KASANE_ADMIN_COOKIE_SECURE", "").strip().lower()
        in {"1", "true", "yes", "on"},
        help="mark the session cookie Secure (use behind a TLS reverse proxy); "
        "also set by KASANE_ADMIN_COOKIE_SECURE=1",
    )
    web.add_argument(
        "--forwarded-allow-ips",
        metavar="IPS",
        help="trust X-Forwarded-For from these proxy addresses (comma separated) so "
        "the sign-in throttle sees the real client address",
    )
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="listen on a non-loopback address (needs --allowed-host; put TLS in front)",
    )
    web.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        dest="allowed_hosts",
        metavar="HOST[:PORT]",
        help="Host header value the page answers for (repeatable; comma separated "
        "values are accepted)",
    )
    log = sub.add_parser(
        "librarian-log",
        help="inspect the Level 2 run log: list, show, verify, prune",
    )
    log.add_argument("--log", help="path of the run log (default: beside the Vault)")
    log_sub = log.add_subparsers(dest="log_command", required=True)
    listing = log_sub.add_parser("list", help="most recent records first")
    listing.add_argument("--limit", type=int, default=20)
    log_sub.add_parser("show", help="one run in full").add_argument("run_id")
    log_sub.add_parser(
        "verify", help="check digests and the chain (exit 1 on any problem)"
    )
    prune = log_sub.add_parser(
        "prune", help="drop records older than a date (dry run unless --yes)"
    )
    prune.add_argument("--before", required=True, help="ISO date or timestamp (UTC)")
    prune.add_argument("--yes", action="store_true", help="apply the prune")
    sub.add_parser(
        "conditions-audit",
        help="list stored records whose applies_when/counterconditions are malformed "
        "(read-only; exits 1 when any is found)",
    )

    approve = sub.add_parser("approve", help="promote a T2 item to canonical")
    approve.add_argument("ref")
    approve.add_argument("--note")

    reject = sub.add_parser("reject", help="decline a T2 item (archives it)")
    reject.add_argument("ref")
    reject.add_argument("--reason", required=True)

    events = sub.add_parser("events", help="audit the event log")
    events.add_argument("--actor")
    events.add_argument("--ref")
    events.add_argument("--since", help="ISO 8601 with timezone")
    events.add_argument("--limit", type=int, default=200)

    sub.add_parser("reconcile", help="re-apply the trust policy to every record")

    for name, text in (
        ("freeze", "refuse all agent writes"),
        ("unfreeze", "allow writes"),
    ):
        gate = sub.add_parser(name, help=text)
        gate.add_argument("--reason", required=True)
    for name, text in (
        ("block", "refuse writes from one writer"),
        ("unblock", "lift a block"),
    ):
        gate = sub.add_parser(name, help=text)
        gate.add_argument("writer")
        gate.add_argument("--reason", required=True)

    quarantine = sub.add_parser(
        "quarantine", help="archive what a writer authored (dry run unless --yes)"
    )
    quarantine.add_argument("--actor")
    quarantine.add_argument("--since", help="ISO 8601 with timezone")
    quarantine.add_argument("--ref", action="append", default=[], dest="refs")
    quarantine.add_argument("--reason", required=True)
    quarantine.add_argument("--yes", action="store_true", help="apply the plan")

    move = sub.add_parser(
        "move",
        help="relocate live knowledge to another ref with its history "
        "(dry run unless --yes)",
    )
    move.add_argument("source", metavar="from-ref")
    move.add_argument("target", metavar="to-ref")
    move.add_argument("--reason", required=True)
    move.add_argument("--yes", action="store_true", help="apply the move")
    return parser


def _dispatch(service: TrustService, args: argparse.Namespace) -> Any:
    command = args.command
    if command == "status":
        return _status(service)
    if command == "conditions-audit":
        return _conditions_audit(service)
    if command == "queue":
        return [_queue_item(service, result) for result in service.approval_queue()]
    if command == "approve":
        return service.approve(args.ref, note=args.note).summary()
    if command == "reject":
        return service.reject(args.ref, reason=args.reason).summary()
    if command == "events":
        return _events(service, args)
    if command == "reconcile":
        result = service.reconcile()
        return {"changed": result.changed, "skipped": result.skipped}
    if command == "freeze":
        service.freeze(reason=args.reason)
        return _status(service)
    if command == "unfreeze":
        service.unfreeze(reason=args.reason)
        return _status(service)
    if command == "block":
        service.block(args.writer, reason=args.reason)
        return _status(service)
    if command == "unblock":
        service.unblock(args.writer, reason=args.reason)
        return _status(service)
    if command == "quarantine":
        plan = service.quarantine(
            reason=args.reason,
            actor=args.actor,
            since=args.since,
            refs=args.refs,
            apply=args.yes,
        )
        return {
            "applied": plan.applied,
            "targets": plan.targets,
            "archived": plan.archived,
            "failed": plan.failed,
            "vouched_for_review": plan.vouched,
        }
    if command == "move":
        return service.move(
            args.source, args.target, reason=args.reason, apply=args.yes
        ).summary()
    raise AssertionError(command)  # pragma: no cover - argparse restricts choices


def _read_new_password() -> str:
    """The password from the terminal (asked twice) or one line of stdin.

    Never from ``argv`` (it would sit in the process list and the shell history).
    """

    if sys.stdin.isatty():
        first = getpass.getpass("New password: ")
        if first != getpass.getpass("Repeat the password: "):
            raise ValueError("the two entries differ; nothing was changed")
        return first
    return sys.stdin.readline().rstrip("\r\n")


def _web_password(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> dict[str, Any]:
    path = (
        Path(args.credentials).expanduser()
        if args.credentials
        else default_credentials_path(_require_vault(parser, args.vault))
    )
    replaced = path.exists()
    credentials = make_credentials(args.user, _read_new_password())
    write_credentials(path, credentials)
    return {"credentials": str(path), "user": args.user, "replaced": replaced}


def _init(parser: argparse.ArgumentParser, args: argparse.Namespace) -> dict[str, Any]:
    path = _vault_path(args.vault)
    if path.exists() and not path.is_file():
        parser.exit(1, f"kasane-admin: not a file: {path}\n")
    before = _schema_version_of(path) if path.is_file() else None
    if before == 0 and _has_tables(path):
        # An unversioned SQLite file with tables is someone else's database.
        parser.exit(1, f"kasane-admin: not a KASANE Vault: {path}\n")
    repository = VaultRepository(path)  # creates, or migrates an existing Vault
    after = repository.current_schema_version()
    payload: dict[str, Any] = {
        "vault": str(repository.database_path),
        "created": before is None,
        "schema_version": after,
        "knowledge": len(repository.list_knowledge()),
    }
    if before is not None and before != after:
        payload["migrated_from"] = before
    return payload


def _schema_version_of(path: Path) -> int:
    """Read the schema version without migrating (0 for an unversioned file)."""

    with _read_only(path) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _has_tables(path: Path) -> bool:
    with _read_only(path) as connection:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1"
        ).fetchone()
        return row is not None


@contextmanager
def _read_only(path: Path) -> Iterator[sqlite3.Connection]:
    # as_uri() percent-encodes '#', '?' and '%', which a raw f"file:{path}"
    # URI would treat as fragment/query and silently open another file.
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        yield connection
    finally:
        connection.close()


def _vault_path(value: str | None) -> Path:
    from kasane.vault.config import default_database_path

    return Path(value).expanduser() if value else default_database_path()


def _librarian_log(args: argparse.Namespace) -> tuple[Any, int]:
    path = Path(args.log) if args.log else default_log_path(_vault_path(args.vault))
    log = LibrarianLog(path)
    command = args.log_command
    if command == "verify":
        result = log.verify()
        return (
            {
                "ok": result.ok,
                "records": result.records,
                "head_digest": result.head_digest,
                "problems": list(result.problems),
            },
            0 if result.ok else 1,
        )
    if command == "show":
        for record in log.records():
            if record.get("run_id") == args.run_id:
                return record, 0
        raise ValueError(f"no run {args.run_id} in {path}")
    if command == "prune":
        try:
            before = datetime.fromisoformat(args.before)
        except ValueError as error:
            raise ValueError(f"--before is not an ISO date: {args.before}") from error
        if before.tzinfo is None:
            before = before.replace(tzinfo=UTC)
        pruned = log.prune(before, apply=args.yes)
        return (
            {
                "selected": pruned.selected,
                "applied": pruned.applied,
                "through_seq": pruned.through_seq,
            },
            0,
        )
    records = log.records()
    rows = [_log_row(r) for r in reversed(records)][: max(1, args.limit)]
    return rows, 0


def _log_row(record: dict[str, Any]) -> dict[str, Any]:
    outcome = record.get("outcome") or {}
    claims = (record.get("composition") or {}).get("claims", [])
    return {
        "seq": record["seq"],
        "at": record["at"],
        "kind": record.get("kind"),
        "run_id": record.get("run_id", "-"),
        "result": outcome.get("fallback_reason") or outcome.get("result", "-"),
        "level": outcome.get("level"),
        "llm_calls": (record.get("llm") or {}).get("calls"),
        "claims": len(claims),
        "model": record.get("model_id", "-"),
        "pruned": record.get("pruned_count"),
    }


def _conditions_audit(service: TrustService) -> list[dict[str, Any]]:
    """Records whose stored conditions violate the grammar (read-only)."""

    findings: list[dict[str, Any]] = []
    for ref, status, applies_json, counter_json in service.repository.condition_rows():
        try:
            validate_conditions(json.loads(applies_json), json.loads(counter_json))
            reason = None
        except InvalidConditionError as error:
            reason = str(error)
        except (TypeError, ValueError):
            reason = "stored conditions are not parseable JSON"
        if reason is not None:
            findings.append({"knowledge_ref": ref, "status": status, "reason": reason})
    return findings


def _status(service: TrustService) -> dict[str, Any]:
    controls = service.repository.write_controls()
    counts = {status.value: 0 for status in KnowledgeStatus}
    for record in service.repository.list_knowledge():
        counts[record.status.value] += 1
    return {
        "frozen": controls.frozen,
        "blocked_writers": sorted(controls.blocked_actors),
        "knowledge": counts,
        "approval_queue": len(service.approval_queue()),
    }


def _queue_item(service: TrustService, result: Any) -> dict[str, Any]:
    record = result.record
    events = service.repository.list_events(record.knowledge_ref)
    contributors = sorted(
        {event.actor for event in events if event.actor != OPERATOR_ACTOR}
    )
    return {
        **result.summary(),
        "title": record.title,
        "knowledge_type": record.knowledge_type,
        "excerpt": _excerpt(record.body),
        "actors": contributors,
    }


def _events(service: TrustService, args: argparse.Namespace) -> list[dict[str, Any]]:
    cutoff = None if args.since is None else parse_since(args.since)
    events = service.repository.search_events(
        actor=args.actor, knowledge_ref=args.ref, since=cutoff, limit=args.limit
    )
    return [
        {
            "timestamp": event.timestamp,
            "actor": event.actor,
            "event": event.event_type.value,
            "knowledge_ref": event.knowledge_ref,
            "revision": event.revision,
        }
        for event in events
    ]


def _excerpt(body: str) -> str:
    flat = " ".join(body.split())
    return flat if len(flat) <= EXCERPT_CHARS else flat[: EXCERPT_CHARS - 1] + "…"


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if isinstance(payload, list):
        if not payload:
            print("(none)")
        for item in payload:
            print(_line(item))
        return
    for key, value in payload.items():
        print(f"{key}: {json.dumps(value, ensure_ascii=False)}")


def _line(item: dict[str, Any]) -> str:
    if "event" in item:
        return (
            f"{item['timestamp']}  {item['actor']:<12} {item['event']:<22} "
            f"{item['knowledge_ref']}@{item['revision']}"
        )
    if "reason" in item:
        return f"{item['knowledge_ref']} [{item['status']}]: {item['reason']}"
    if "run_id" in item and "seq" in item:
        if item["kind"] == "prune":
            return f"{item['seq']:>6}  {item['at']}  prune  dropped {item['pruned']} records"
        return (
            f"{item['seq']:>6}  {item['at']}  {item['run_id'][:12]}  "
            f"{item['result']:<26} L{item['level']}  calls={item['llm_calls']}  "
            f"claims={item['claims']}  {item['model']}"
        )
    return (
        f"{item['tier']}  {item['knowledge_ref']}  [{item['knowledge_type']}] "
        f"{item['title']}\n      successes={item['successes']} "
        f"corroborations={item['corroborations']} "
        f"verifications={item['independent_verifications']} "
        f"actors={','.join(item['actors'])}\n      {item['excerpt']}"
    )


def _require_vault(parser: argparse.ArgumentParser, value: str | None) -> Path:
    # Same default as `init`, so `init` then `status` works with no settings.
    path = _vault_path(value)
    if not path.is_file():
        parser.exit(
            2,
            f"kasane-admin: Vault DB not found: {path} "
            f"(run `kasane-admin init`, or set --vault / {VAULT_ENV})\n",
        )
    return path


if __name__ == "__main__":
    sys.exit(main())
