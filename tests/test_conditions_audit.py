"""Audit and repair of stored malformed conditions (#55)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from kasane.admin import main as admin_main
from kasane.conditions import InvalidConditionError
from kasane.vault.models import KnowledgeDraft, KnowledgeRecord
from kasane.vault.repository import VaultRepository

REF = "vault://global/cond/legacy"
GOOD = "vault://global/cond/good"


def make(ref: str, **fields: object) -> KnowledgeDraft:
    return KnowledgeDraft(
        knowledge_ref=ref,
        knowledge_type="guidance",
        title="Legacy",
        body="legacy body",
        tags=[],
        sources=[{"source_type": "session", "handle": "s"}],
        provenance={"origin": "test"},
        generated={"by": "test"},
        **fields,  # type: ignore[arg-type]
    )


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    return tmp_path / "vault.db"


@pytest.fixture
def repository(vault: Path) -> VaultRepository:
    return VaultRepository(vault)


def corrupt(vault: Path, ref: str) -> None:
    # Write-time validation rejects this, so corrupt the stored row directly.
    with sqlite3.connect(vault) as connection:
        connection.execute(
            "UPDATE knowledge_records SET applies_when_json = ?,"
            " counterconditions_json = ? WHERE knowledge_ref = ?",
            ('{"language":{"regex":".*"}}', "[]", ref),
        )


def seed(repository: VaultRepository, vault: Path) -> KnowledgeRecord:
    record = repository.create_candidate(make(REF), actor="writer")
    repository.create_candidate(
        make(GOOD, applies_when={"language": "python"}), actor="writer"
    )
    corrupt(vault, REF)
    return repository.get_knowledge(record.knowledge_ref)


def test_audit_reports_every_malformed_record_and_exits_nonzero(
    repository: VaultRepository, vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(repository, vault)

    code = admin_main(["--vault", str(vault), "--json", "conditions-audit"])

    findings = json.loads(capsys.readouterr().out)
    assert code == 1
    assert [f["knowledge_ref"] for f in findings] == [REF]
    assert findings[0]["status"] == "candidate" and findings[0]["reason"]


def test_audit_is_clean_and_read_only_when_no_record_is_malformed(
    repository: VaultRepository, vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.create_candidate(make(GOOD, applies_when={"language": "x"}), actor="w")

    code = admin_main(["--vault", str(vault), "conditions-audit"])

    assert code == 0
    assert "(none)" in capsys.readouterr().out
    assert [r.knowledge_ref for r in repository.list_knowledge()] == [GOOD]


def test_update_without_touching_conditions_is_allowed(
    repository: VaultRepository, vault: Path
) -> None:
    record = seed(repository, vault)

    updated = repository.update_candidate(
        replace(
            make(REF, applies_when=record.applies_when),
            body="edited body",
            counterconditions=record.counterconditions,
        ),
        expected_revision=record.revision,
        actor="writer",
    )

    assert updated.body == "edited body"
    assert updated.applies_when == record.applies_when  # still malformed, unchanged


def test_update_supplying_malformed_new_conditions_is_rejected(
    repository: VaultRepository, vault: Path
) -> None:
    record = seed(repository, vault)

    with pytest.raises(InvalidConditionError):
        repository.update_candidate(
            make(REF, applies_when={"language": {"regex": "x"}}),
            expected_revision=record.revision,
            actor="writer",
        )


def test_update_can_repair_the_conditions(
    repository: VaultRepository, vault: Path
) -> None:
    record = seed(repository, vault)

    fixed = repository.update_candidate(
        make(REF, applies_when={"language": "python"}),
        expected_revision=record.revision,
        actor="writer",
    )

    assert fixed.applies_when == {"language": "python"}
    assert admin_main(["--vault", str(vault), "conditions-audit"]) == 0


def test_update_detects_a_type_changed_condition(
    repository: VaultRepository, vault: Path
) -> None:
    # 1, 1.0 and true compare equal in Python but are different conditions.
    record = repository.create_candidate(make(REF, applies_when={"n": 1}), actor="w")

    with pytest.raises(InvalidConditionError):
        repository.update_candidate(
            make(REF, applies_when={"n": 1.0}),
            expected_revision=record.revision,
            actor="w",
        )


def test_audit_reports_unparseable_stored_json(
    repository: VaultRepository, vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.create_candidate(make(REF), actor="w")
    with sqlite3.connect(vault) as connection:
        connection.execute("UPDATE knowledge_records SET applies_when_json = '{oops'")

    code = admin_main(["--vault", str(vault), "--json", "conditions-audit"])

    findings = json.loads(capsys.readouterr().out)
    assert code == 1
    assert findings[0]["reason"] == "stored conditions are not parseable JSON"
