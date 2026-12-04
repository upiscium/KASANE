"""Append-only, hash-chained run log for the Level 2 Librarian (#88).

One record per Level 2 run that reached the model, in JSON Lines, so a reader can
reconstruct what the Librarian saw and what it wrote (docs/level-2-librarian.md,
"Run record").  The log lives beside the Vault, is never canonical knowledge and
never part of a capsule.

* Each record stores the digest of the previous one, so an edited, reordered or
  mid-log deleted record is detectable (``verify``), like Git history.  Truncating
  the *tail* is not detectable from the file alone: note the head digest that
  ``verify`` prints if that matters.
* It holds no excerpt or body text, only ``ref@revision`` and SHA-256 hashes of the
  excerpts.  It does hold model-written text (search handles, reasons, context,
  claims), so it is as sensitive as the Vault and should be stored with it.
* Deletion is only ``prune``: it appends a prune record that carries the digest of
  the last pruned record and then drops the old prefix, so ``verify`` still passes.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import tempfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .librarian import LibrarianResult

GENESIS = "0" * 64
LOG_SUFFIX = ".librarian-log.jsonl"
WARN_BYTES = 1 << 30
WARN_RECORDS = 100_000
SCHEMA = "librarian-run-v1"

LOGGER = logging.getLogger("kasane.librarian")


class LibrarianLogError(Exception):
    """The log cannot be read or extended safely."""


def default_log_path(vault_path: Path) -> Path:
    return vault_path.with_suffix(LOG_SUFFIX)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _digest(record: Mapping[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "digest"}
    return hashlib.sha256(_canonical(body)).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    records: int
    head_digest: str | None
    problems: tuple[str, ...]


@dataclass(frozen=True)
class PruneResult:
    selected: int
    applied: bool
    through_seq: int | None


class LibrarianLog:
    def __init__(self, path: str | Path, clock: Any = _now) -> None:
        self.path = Path(path).expanduser()
        self._clock = clock
        self._warned = False

    # -- writing ---------------------------------------------------------------
    def append(
        self, payload: Mapping[str, Any], *, kind: str = "run"
    ) -> dict[str, Any]:
        """Append one record; returns it with its sequence number and digest."""

        with self._locked():
            last = self._last_record()
            record: dict[str, Any] = {
                "seq": (last["seq"] + 1) if last else 1,
                "kind": kind,
                "at": _iso(self._clock()),
                "prev": last["digest"] if last else GENESIS,
                **payload,
            }
            record["digest"] = _digest(record)
            self._write_line(record)
        self._warn_if_large()
        return record

    def prune(self, before: datetime, *, apply: bool) -> PruneResult:
        """Drop the oldest records written before ``before`` (dry run unless ``apply``)."""

        with self._locked():
            records = self._read()
            cutoff = _iso(before)
            selected = 0
            for record in records:
                if record["at"] < cutoff:
                    selected += 1
                else:
                    break
            if selected == 0:
                return PruneResult(0, apply, None)
            through = records[selected - 1]
            if not apply:
                return PruneResult(selected, False, int(through["seq"]))
            kept = records[selected:]
            tail = records[-1]
            prune_record: dict[str, Any] = {
                "seq": tail["seq"] + 1,
                "kind": "prune",
                "at": _iso(self._clock()),
                "prev": tail["digest"],
                "pruned_count": selected,
                "pruned_before": cutoff,
                "pruned_through_seq": through["seq"],
                "pruned_through_digest": through["digest"],
            }
            prune_record["digest"] = _digest(prune_record)
            self._replace([*kept, prune_record])
            return PruneResult(selected, True, int(through["seq"]))

    # -- reading ---------------------------------------------------------------
    def records(self) -> list[dict[str, Any]]:
        with self._locked():
            return self._read()

    def verify(self) -> VerifyResult:
        """Check digests, sequence numbers and the chain (never raises on tampering)."""

        problems: list[str] = []
        try:
            records = self.records()
        except LibrarianLogError as error:
            return VerifyResult(False, 0, None, (str(error),))
        previous: dict[str, Any] | None = None
        for index, record in enumerate(records):
            where = f"record {record.get('seq')!r} (line {index + 1})"
            if record.get("digest") != _digest(record):
                problems.append(f"{where}: digest does not match its content (edited?)")
            if previous is not None:
                if record.get("seq") != previous.get("seq", 0) + 1:
                    problems.append(
                        f"{where}: sequence gap or reorder after {previous.get('seq')}"
                    )
                if record.get("prev") != previous.get("digest"):
                    problems.append(f"{where}: does not chain from the previous record")
            previous = record
        if records and not self._head_is_attested(records):
            problems.append(
                f"record {records[0].get('seq')!r}: the start of the log is missing "
                "and no prune record accounts for it"
            )
        head = records[-1]["digest"] if records else None
        return VerifyResult(not problems, len(records), head, tuple(problems))

    # -- internals -------------------------------------------------------------
    @staticmethod
    def _head_is_attested(records: Sequence[dict[str, Any]]) -> bool:
        head = records[0]
        if head.get("seq") == 1 and head.get("prev") == GENESIS:
            return True
        return any(
            r.get("kind") == "prune"
            and r.get("pruned_through_digest") == head.get("prev")
            and r.get("pruned_through_seq") == head.get("seq", 0) - 1
            for r in records
        )

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name(self.path.name + ".lock"), "a+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        with open(self.path, encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except ValueError as error:
                    raise LibrarianLogError(
                        f"line {number} is not valid JSON"
                    ) from error
                if (
                    not isinstance(value, dict)
                    or "seq" not in value
                    or "digest" not in value
                ):
                    raise LibrarianLogError(f"line {number} is not a log record")
                records.append(value)
        return records

    def _last_record(self) -> dict[str, Any] | None:
        if not self.path.exists() or self.path.stat().st_size == 0:
            return None
        with open(self.path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            end = handle.tell()
            size = min(end, 65536)
            handle.seek(end - size)
            chunk = handle.read()
        lines = [line for line in chunk.split(b"\n") if line.strip()]
        if not lines:
            return None
        try:
            value = json.loads(lines[-1])
        except ValueError as error:
            raise LibrarianLogError(
                "the last record is not valid JSON; run verify"
            ) from error
        if not isinstance(value, dict) or not isinstance(value.get("seq"), int):
            raise LibrarianLogError("the last record is malformed; run verify")
        return value

    def _write_line(self, record: Mapping[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _replace(self, records: Sequence[Mapping[str, Any]]) -> None:
        fd, temp = tempfile.mkstemp(dir=self.path.parent, prefix=".librarian-log-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for record in records:
                    handle.write(
                        json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
                    )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except BaseException:
            if os.path.exists(temp):
                os.unlink(temp)
            raise

    def _warn_if_large(self) -> None:
        if self._warned:
            return
        try:
            size = self.path.stat().st_size
            last = self._last_record()
            first = self._read()[0] if size < WARN_BYTES else None
        except (OSError, LibrarianLogError):
            return
        count = (last["seq"] - first["seq"] + 1) if last and first else WARN_RECORDS
        if size >= WARN_BYTES or count >= WARN_RECORDS:
            self._warned = True
            LOGGER.warning(
                "the Librarian run log %s is large (%d bytes, about %d records); "
                "prune it with `kasane-admin librarian-log prune`",
                self.path,
                size,
                count,
            )


def build_run_payload(
    *,
    request_mode: str,
    request_digest: str,
    provider_id: str,
    model_id: str,
    config: Mapping[str, Any],
    result: LibrarianResult,
    final_reason: str | None,
    level: int,
    path: Sequence[int],
    claims_lost: int,
    elapsed_ms: float,
) -> dict[str, Any]:
    """The record body for one run (no excerpt or body text, only hashes)."""

    by_ref = {c.knowledge_ref: c for c in result.candidates}

    def evidence(ref: str) -> dict[str, str]:
        candidate = by_ref[ref]
        return {
            "ref": ref,
            "revision": candidate.revision,
            "excerpt_sha256": sha256_text(candidate.excerpt),
        }

    plan = result.plan
    assessment = result.assessment
    composition = result.composition
    ids = {f"e{i}": c.knowledge_ref for i, c in enumerate(result.candidates, start=1)}
    diagnostics = result.diagnostics
    return {
        "schema": SCHEMA,
        "run_id": uuid.uuid4().hex,
        "provider_id": provider_id,
        "model_id": model_id,
        "config": dict(config),
        "request": {"digest": request_digest, "mode": request_mode},
        "rounds": [
            {
                "queries": list(trace.queries),
                "new_candidates": [evidence(ref) for ref in trace.new_refs],
            }
            for trace in result.rounds
        ],
        "plan": (
            {
                "rewritten_query": plan.rewritten_query,
                "sub_queries": list(plan.sub_queries),
            }
            if plan
            else None
        ),
        "assessment": (
            {
                "sufficient": assessment.sufficient,
                "conflicts": [
                    {"refs": list(c.knowledge_refs), "reason": c.reason}
                    for c in assessment.conflicts
                ],
                "missing": list(assessment.missing),
            }
            if assessment
            else None
        ),
        "composition": (
            {
                "context": composition.context,
                "dropped_claims": composition.dropped_claims,
                "claims": [
                    {
                        "kind": claim.kind,
                        "statement": claim.statement,
                        "evidence_ids": list(claim.evidence_ids),
                        "evidence": [evidence(ids[i]) for i in claim.evidence_ids],
                        "drift": list(claim.drift),
                    }
                    for claim in composition.claims
                ],
            }
            if composition
            else None
        ),
        "llm": {
            "calls": diagnostics.llm_calls,
            "input_tokens": diagnostics.input_tokens,
            "output_tokens": diagnostics.output_tokens,
        },
        "outcome": {
            "result": "level2" if final_reason is None else "fallback",
            "fallback_reason": final_reason,
            "fallback_detail": diagnostics.fallback_detail,
            "level": level,
            "path": list(path),
            "claims_lost": claims_lost,
        },
        "elapsed_ms": round(elapsed_ms, 1),
    }


def request_digest(
    *,
    query: str,
    scope: Sequence[str],
    mode: str,
    min_trust: int,
    task_text: str | None,
) -> str:
    return hashlib.sha256(
        _canonical(
            {
                "query": query,
                "scope": list(scope),
                "mode": mode,
                "min_trust": min_trust,
                "task_text": task_text,
            }
        )
    ).hexdigest()
