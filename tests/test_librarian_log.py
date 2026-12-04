"""The Level 2 run log: hash chain, tamper detection, prune (#88)."""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import kasane.retrieval.librarian_log as log_module
from kasane.retrieval.librarian import (
    Assessment,
    Candidate,
    ComposedClaim,
    Composition,
    Conflict,
    LibrarianDiagnostics,
    LibrarianResult,
    Plan,
    RoundTrace,
)
from kasane.retrieval.librarian_log import (
    GENESIS,
    LibrarianLog,
    LibrarianLogError,
    build_run_payload,
    default_log_path,
    request_digest,
    sha256_text,
)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(hours=1)
        return self.now


@pytest.fixture
def log(tmp_path: Path) -> LibrarianLog:
    return LibrarianLog(tmp_path / "x.librarian-log.jsonl", Clock())


def fill(log: LibrarianLog, count: int) -> None:
    for i in range(count):
        log.append({"run_id": f"run-{i}", "note": f"n{i}"})


def lines(log: LibrarianLog) -> list[str]:
    return log.path.read_text(encoding="utf-8").splitlines()


def test_records_form_a_chain_from_genesis(log: LibrarianLog) -> None:
    fill(log, 3)

    records = log.records()

    assert [r["seq"] for r in records] == [1, 2, 3]
    assert records[0]["prev"] == GENESIS
    assert records[1]["prev"] == records[0]["digest"]
    assert records[2]["prev"] == records[1]["digest"]
    result = log.verify()
    assert (
        result.ok and result.records == 3 and result.head_digest == records[2]["digest"]
    )


def test_an_empty_or_missing_log_verifies(log: LibrarianLog) -> None:
    result = log.verify()

    assert result.ok and result.records == 0 and result.head_digest is None


def test_an_edited_record_is_detected(log: LibrarianLog) -> None:
    fill(log, 3)
    rows = lines(log)
    edited = json.loads(rows[1])
    edited["note"] = "tampered"
    rows[1] = json.dumps(edited, sort_keys=True)
    log.path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    result = log.verify()

    assert not result.ok
    assert any("digest does not match" in p for p in result.problems)


def test_a_deleted_middle_record_is_detected(log: LibrarianLog) -> None:
    fill(log, 4)
    rows = lines(log)
    del rows[1]
    log.path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    result = log.verify()

    assert not result.ok
    assert any("sequence gap" in p or "does not chain" in p for p in result.problems)


def test_reordered_records_are_detected(log: LibrarianLog) -> None:
    fill(log, 3)
    rows = lines(log)
    rows[1], rows[2] = rows[2], rows[1]
    log.path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    assert not log.verify().ok


def test_a_missing_start_without_a_prune_record_is_detected(log: LibrarianLog) -> None:
    fill(log, 3)
    rows = lines(log)[1:]
    log.path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    result = log.verify()

    assert not result.ok
    assert any("start of the log is missing" in p for p in result.problems)


def test_garbage_is_reported_by_verify_and_refused_by_append(log: LibrarianLog) -> None:
    fill(log, 2)
    with open(log.path, "a", encoding="utf-8") as handle:
        handle.write("not json\n")

    result = log.verify()

    assert not result.ok and "not valid JSON" in result.problems[0]
    with pytest.raises(LibrarianLogError):
        log.append({"run_id": "x"})


def test_prune_dry_run_changes_nothing(log: LibrarianLog) -> None:
    fill(log, 5)
    before = log.path.read_bytes()
    cutoff = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)  # after the first three

    result = log.prune(cutoff, apply=False)

    assert (result.selected, result.applied, result.through_seq) == (3, False, 3)
    assert log.path.read_bytes() == before


def test_prune_keeps_the_chain_verifiable_and_is_itself_recorded(
    log: LibrarianLog,
) -> None:
    fill(log, 5)
    records = log.records()
    cutoff = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)

    result = log.prune(cutoff, apply=True)

    assert (result.selected, result.applied) == (3, True)
    after = log.records()
    assert [r["seq"] for r in after] == [4, 5, 6]
    prune = after[-1]
    assert prune["kind"] == "prune" and prune["pruned_count"] == 3
    assert prune["pruned_through_digest"] == records[2]["digest"]
    assert after[0]["prev"] == records[2]["digest"]  # chain across the pruned part
    assert log.verify().ok
    log.append({"run_id": "after-prune"})
    assert log.verify().ok and log.records()[-1]["seq"] == 7


def test_pruning_everything_leaves_a_self_attesting_prune_record(
    log: LibrarianLog,
) -> None:
    fill(log, 3)

    log.prune(datetime(2027, 1, 1, tzinfo=UTC), apply=True)

    (only,) = log.records()
    assert only["kind"] == "prune" and only["pruned_count"] == 3
    assert log.verify().ok


def test_prune_with_nothing_old_enough_does_nothing(log: LibrarianLog) -> None:
    fill(log, 2)

    result = log.prune(datetime(2020, 1, 1, tzinfo=UTC), apply=True)

    assert result.selected == 0 and len(log.records()) == 2


def test_repeated_prunes_stay_verifiable(log: LibrarianLog) -> None:
    fill(log, 6)
    log.prune(datetime(2026, 12, 1, 2, 30, tzinfo=UTC), apply=True)
    fill(log, 2)
    log.prune(datetime(2026, 12, 1, 5, 30, tzinfo=UTC), apply=True)

    assert log.verify().ok


def test_a_removed_prune_record_makes_the_gap_visible(log: LibrarianLog) -> None:
    fill(log, 5)
    log.prune(datetime(2026, 12, 1, 3, 30, tzinfo=UTC), apply=True)
    rows = lines(log)
    log.path.write_text(
        "\n".join(rows[:-1]) + "\n", encoding="utf-8"
    )  # drop the prune record

    result = log.verify()

    assert not result.ok
    assert any("no prune record accounts for it" in p for p in result.problems)


def test_concurrent_appends_keep_a_valid_chain(log: LibrarianLog) -> None:
    def worker(n: int) -> None:
        for i in range(10):
            LibrarianLog(log.path).append({"run_id": f"t{n}-{i}"})

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    records = log.records()
    assert [r["seq"] for r in records] == list(range(1, 41))
    assert log.verify().ok


def test_a_large_log_warns_once(
    log: LibrarianLog, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(log_module, "WARN_RECORDS", 3)

    with caplog.at_level(logging.WARNING, logger="kasane.librarian"):
        fill(log, 6)

    assert caplog.text.count("is large") == 1
    assert "librarian-log prune" in caplog.text


def test_default_path_sits_beside_the_vault(tmp_path: Path) -> None:
    assert (
        default_log_path(tmp_path / "vault.db")
        == tmp_path / "vault.librarian-log.jsonl"
    )


def result_with_secret_text() -> LibrarianResult:
    secret = "SECRET-EXCERPT-TEXT body of the knowledge record"
    cands = (
        Candidate("vault://global/a", "3", "Title A", secret),
        Candidate("vault://global/b", "1", "Title B", "other text"),
    )
    return LibrarianResult(
        cands,
        Plan("tls rotation", ("cert renewal",)),
        Assessment(
            False,
            (Conflict(("vault://global/a", "vault://global/b"), "differ"),),
            ("more",),
        ),
        LibrarianDiagnostics(llm_calls=3, input_tokens=100, output_tokens=20, rounds=2),
        Composition(
            "Synthesis.",
            (
                ComposedClaim(
                    "critical_fact", "Rotate every 90 days", ("e1", "e2"), ("7",)
                ),
            ),
            1,
        ),
        (
            RoundTrace(("tls rotation", "cert renewal"), ("vault://global/a",)),
            RoundTrace(("more",), ("vault://global/b",)),
        ),
    )


def test_the_payload_has_hashes_and_model_text_but_never_excerpt_text() -> None:
    payload = build_run_payload(
        request_mode="thorough",
        request_digest="d" * 64,
        provider_id="p",
        model_id="m",
        config={"max_calls": 3},
        result=result_with_secret_text(),
        final_reason=None,
        level=2,
        path=[0, 2],
        claims_lost=1,
        elapsed_ms=12.345,
    )

    text = json.dumps(payload)
    assert "SECRET-EXCERPT-TEXT" not in text and "Title A" not in text
    first = payload["rounds"][0]["new_candidates"][0]
    assert first == {
        "ref": "vault://global/a",
        "revision": "3",
        "excerpt_sha256": sha256_text(
            "SECRET-EXCERPT-TEXT body of the knowledge record"
        ),
    }
    assert payload["plan"] == {
        "rewritten_query": "tls rotation",
        "sub_queries": ["cert renewal"],
    }
    claim = payload["composition"]["claims"][0]
    assert claim["drift"] == ["7"] and [e["ref"] for e in claim["evidence"]] == [
        "vault://global/a",
        "vault://global/b",
    ]
    assert payload["assessment"]["conflicts"][0]["refs"] == [
        "vault://global/a",
        "vault://global/b",
    ]
    assert payload["outcome"] == {
        "result": "level2",
        "fallback_reason": None,
        "fallback_detail": None,
        "level": 2,
        "path": [0, 2],
        "claims_lost": 1,
    }
    assert payload["llm"] == {"calls": 3, "input_tokens": 100, "output_tokens": 20}
    assert payload["elapsed_ms"] == 12.3 and len(payload["run_id"]) == 32


def test_a_fallback_payload_names_the_reason() -> None:
    payload = build_run_payload(
        request_mode="auto",
        request_digest="d" * 64,
        provider_id="p",
        model_id="m",
        config={},
        result=LibrarianResult((), None, None, LibrarianDiagnostics(llm_calls=1)),
        final_reason="level2_invalid_output",
        level=0,
        path=[0],
        claims_lost=0,
        elapsed_ms=1.0,
    )

    assert payload["outcome"]["result"] == "fallback"
    assert payload["outcome"]["fallback_reason"] == "level2_invalid_output"
    assert payload["plan"] is None and payload["composition"] is None


def test_the_request_digest_hides_the_query_but_separates_requests() -> None:
    base: dict[str, Any] = {
        "query": "rotate keys",
        "scope": ["global"],
        "mode": "thorough",
        "min_trust": 3,
        "task_text": None,
    }

    one = request_digest(**base)
    assert "rotate" not in one and len(one) == 64
    assert one == request_digest(**base)
    assert one != request_digest(**{**base, "query": "rotate key"})
    assert one != request_digest(**{**base, "task_text": "t"})
    assert one != request_digest(**{**base, "scope": ["global", "project/x"]})
