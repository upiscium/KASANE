"""``kasane-admin librarian-log`` (#88)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kasane.admin import main as admin_main
from kasane.retrieval.librarian_log import LibrarianLog


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(hours=1)
        return self.now


@pytest.fixture
def path(tmp_path: Path) -> Path:
    log = LibrarianLog(tmp_path / "run.jsonl", Clock())
    for i in range(4):
        log.append(
            {
                "run_id": f"{i:032x}",
                "model_id": "m",
                "llm": {"calls": 3},
                "composition": {"claims": [{}] * i},
                "outcome": {
                    "result": "level2" if i % 2 == 0 else "fallback",
                    "fallback_reason": None if i % 2 == 0 else "level2_deadline",
                    "level": 2 if i % 2 == 0 else 0,
                },
            }
        )
    return tmp_path / "run.jsonl"


def run(path: Path, *args: str) -> int:
    return admin_main(["--json", "librarian-log", "--log", str(path), *args])


def test_list_shows_the_most_recent_runs_first(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(path, "list", "--limit", "2") == 0

    rows = json.loads(capsys.readouterr().out)
    assert [r["seq"] for r in rows] == [4, 3]
    assert rows[0]["result"] == "level2_deadline" and rows[0]["claims"] == 3
    assert rows[1]["result"] == "level2" and rows[1]["llm_calls"] == 3


def test_list_in_text_form_is_one_line_per_record(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert admin_main(["librarian-log", "--log", str(path), "list"]) == 0

    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 4 and "level2_deadline" in out[0] and "calls=3" in out[0]


def test_show_prints_one_run_in_full(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(path, "show", f"{2:032x}") == 0

    record = json.loads(capsys.readouterr().out)
    assert record["seq"] == 3 and record["outcome"]["result"] == "level2"


def test_show_of_an_unknown_run_is_a_clean_error(path: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run(path, "show", "nope")

    assert exit_info.value.code == 1


def test_verify_passes_then_fails_after_an_edit(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(path, "verify") == 0
    ok = json.loads(capsys.readouterr().out)
    assert ok["ok"] is True and ok["records"] == 4 and len(ok["head_digest"]) == 64

    rows = path.read_text(encoding="utf-8").splitlines()
    edited = json.loads(rows[1])
    edited["model_id"] = "tampered"
    rows[1] = json.dumps(edited, sort_keys=True)
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    assert run(path, "verify") == 1
    bad = json.loads(capsys.readouterr().out)
    assert bad["ok"] is False and bad["problems"]


def test_prune_is_a_dry_run_until_confirmed(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = path.read_bytes()

    assert run(path, "prune", "--before", "2026-12-01T02:30:00") == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry == {"applied": False, "selected": 2, "through_seq": 2}
    assert path.read_bytes() == before

    assert run(path, "prune", "--before", "2026-12-01T02:30:00", "--yes") == 0
    done = json.loads(capsys.readouterr().out)
    assert done["applied"] is True and done["selected"] == 2
    assert run(path, "verify") == 0
    capsys.readouterr()
    assert run(path, "list") == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["kind"] == "prune" and rows[0]["pruned"] == 2


def test_prune_rejects_a_bad_date(path: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run(path, "prune", "--before", "yesterday-ish")

    assert exit_info.value.code == 1


def test_the_default_log_sits_beside_the_vault(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault.db"
    LibrarianLog(tmp_path / "vault.librarian-log.jsonl").append({"run_id": "r"})

    code = admin_main(["--vault", str(vault), "--json", "librarian-log", "verify"])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["records"] == 1
