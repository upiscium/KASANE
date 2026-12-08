"""The operator's login file and ``kasane-admin web-password`` (#114)."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from kasane.admin import main as admin_main
from kasane.admin_auth import (
    DEFAULT_USER,
    MIN_PASSWORD_CHARS,
    CredentialsError,
    ScryptParams,
    default_credentials_path,
    load_credentials,
    make_credentials,
    verify,
    write_credentials,
)
from kasane.vault.repository import VaultRepository

FAST = ScryptParams(n=2**4, r=8, p=1)
PASSWORD = "correct horse battery staple"


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI uses the default (strong) cost; the tests do not need to pay it."""

    monkeypatch.setattr(
        "kasane.admin.make_credentials",
        lambda user, password: make_credentials(user, password, params=FAST),
    )


def test_a_password_verifies_only_with_the_right_user_and_password() -> None:
    credentials = make_credentials("operator", PASSWORD, params=FAST)

    assert verify(credentials, "operator", PASSWORD)
    assert not verify(credentials, "operator", PASSWORD + "x")
    assert not verify(credentials, "Operator", PASSWORD)  # user names are exact
    assert not verify(credentials, "other", PASSWORD)
    assert not verify(credentials, "", "")


def test_a_longer_input_never_authenticates_as_its_256_character_prefix() -> None:
    longest = ("abcdefgh" * 32)[:256]
    credentials = make_credentials("operator", longest, params=FAST)

    assert verify(credentials, "operator", longest)
    assert not verify(credentials, "operator", longest + "x")
    assert not verify(credentials, "operator", longest + "x" * 10_000)


def test_scrypt_parameters_that_need_too_much_memory_are_refused() -> None:
    with pytest.raises(CredentialsError, match="too much memory"):
        ScryptParams(n=2**20, r=16, p=1).validate()
    ScryptParams(n=2**15, r=8, p=1).validate()
    ScryptParams().validate()  # the default fits the cap


def test_the_default_cost_is_the_owasp_minimum() -> None:
    assert (ScryptParams().n, ScryptParams().r, ScryptParams().p) == (2**17, 8, 1)


def test_a_file_written_with_the_old_cost_still_verifies_and_is_replaced_by_a_new_one(
    tmp_path: Path,
) -> None:
    old = ScryptParams(n=2**15, r=8, p=1)
    path = tmp_path / "vault.admin-web.json"
    write_credentials(path, make_credentials("operator", PASSWORD, params=old))

    loaded = load_credentials(path)
    assert loaded.params == old
    assert verify(loaded, "operator", PASSWORD)
    assert not verify(loaded, "operator", PASSWORD + "x")

    # Setting the password again (web-password) writes the current default.
    write_credentials(path, make_credentials("operator", PASSWORD))
    assert load_credentials(path).params == ScryptParams()


def test_the_hash_is_salted_and_never_contains_the_password() -> None:
    one = make_credentials("operator", PASSWORD, params=FAST)
    two = make_credentials("operator", PASSWORD, params=FAST)

    assert one.salt != two.salt and one.key != two.key
    assert PASSWORD.encode() not in one.key + one.salt
    assert len(one.salt) == 16 and len(one.key) == 32


@pytest.mark.parametrize(
    ("password", "message"),
    [
        ("short", f"at least {MIN_PASSWORD_CHARS}"),
        ("x" * 300, "at most"),
        ("aaaaaaaaaaaaaaaa", "trivially guessable"),
        ("operator-ish!!", None),  # fine
    ],
)
def test_weak_passwords_are_refused(password: str, message: str | None) -> None:
    if message is None:
        assert make_credentials("operator", password, params=FAST)
        return
    with pytest.raises(CredentialsError, match=message):
        make_credentials("operator", password, params=FAST)


def test_the_password_may_not_be_the_user_name() -> None:
    with pytest.raises(CredentialsError, match="trivially guessable"):
        make_credentials("operator-account", "Operator-Account", params=FAST)


@pytest.mark.parametrize(
    "name", ["", " ", "a b", "x" * 65, "-lead", "semi;colon", "a/b"]
)
def test_bad_user_names_are_refused(name: str) -> None:
    with pytest.raises(CredentialsError, match="user name"):
        make_credentials(name, PASSWORD, params=FAST)


def test_the_file_is_private_atomic_and_holds_a_hash(tmp_path: Path) -> None:
    path = tmp_path / "state" / "vault.admin-web.json"  # the directory is created

    write_credentials(path, make_credentials("operator", PASSWORD, params=FAST))

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    assert PASSWORD not in text
    raw = json.loads(text)
    assert raw["version"] == 1 and raw["username"] == "operator"
    assert set(raw["scrypt"]) == {"n", "r", "p", "salt", "key"}
    assert [p.name for p in path.parent.iterdir()] == [path.name]  # no temp file left


def test_a_rewrite_replaces_the_file_and_keeps_it_private(tmp_path: Path) -> None:
    path = tmp_path / "login.json"
    write_credentials(path, make_credentials("operator", PASSWORD, params=FAST))
    first = path.read_text()

    write_credentials(path, make_credentials("operator", PASSWORD + "2", params=FAST))

    assert path.read_text() != first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loaded = load_credentials(path)
    assert verify(loaded, "operator", PASSWORD + "2")
    assert not verify(loaded, "operator", PASSWORD)


def test_a_failed_write_leaves_no_temp_file_and_the_old_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "login.json"
    write_credentials(path, make_credentials("operator", PASSWORD, params=FAST))
    before = path.read_text()

    def boom(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        write_credentials(
            path, make_credentials("operator", "another password!", params=FAST)
        )

    assert path.read_text() == before
    assert [p.name for p in tmp_path.iterdir()] == ["login.json"]


def test_the_stored_login_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "login.json"
    original = make_credentials("operator", PASSWORD, params=FAST)
    write_credentials(path, original)

    assert load_credentials(path) == original


def test_a_missing_file_says_how_to_create_the_login(tmp_path: Path) -> None:
    with pytest.raises(CredentialsError) as error:
        load_credentials(tmp_path / "none.json")

    assert "kasane-admin web-password" in str(error.value)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o666])
def test_a_file_others_can_read_is_refused(tmp_path: Path, mode: int) -> None:
    path = tmp_path / "login.json"
    write_credentials(path, make_credentials("operator", PASSWORD, params=FAST))
    path.chmod(mode)

    with pytest.raises(CredentialsError, match="readable by other users"):
        load_credentials(path)


def test_a_directory_is_not_a_login_file(tmp_path: Path) -> None:
    with pytest.raises(CredentialsError, match="not a regular file"):
        load_credentials(tmp_path)


def _tampered(tmp_path: Path, change: dict[str, object]) -> Path:
    path = tmp_path / "login.json"
    write_credentials(path, make_credentials("operator", PASSWORD, params=FAST))
    raw = json.loads(path.read_text())
    for key, value in change.items():
        target = raw
        *parents, last = key.split(".")
        for part in parents:
            target = target[part]
        if value is None:
            del target[last]
        else:
            target[last] = value
    path.write_text(json.dumps(raw))
    path.chmod(0o600)
    return path


@pytest.mark.parametrize(
    "change",
    [
        {"version": 2},
        {"version": None},
        {"username": "bad name!"},
        {"scrypt.n": 3},  # not a power of two
        {"scrypt.n": 2**25},  # too expensive: a denial of service by file
        {"scrypt.r": 0},
        {"scrypt.p": 99},
        {"scrypt.salt": "not base64!!"},
        {"scrypt.salt": "AAAA"},  # too short
        {"scrypt.key": "AAAA"},  # wrong length
        {"scrypt": None},
    ],
)
def test_a_damaged_or_foreign_file_is_refused(
    tmp_path: Path, change: dict[str, object]
) -> None:
    with pytest.raises(CredentialsError):
        load_credentials(_tampered(tmp_path, change))


def test_a_file_that_is_not_json_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "login.json"
    path.write_text("not json")
    path.chmod(0o600)

    with pytest.raises(CredentialsError, match="not a valid login file"):
        load_credentials(path)


def test_the_default_path_sits_beside_the_vault() -> None:
    assert default_credentials_path("/data/vault.db") == Path(
        "/data/vault.admin-web.json"
    )


# -- kasane-admin web-password ----------------------------------------------------
@pytest.fixture
def vault(tmp_path: Path) -> Path:
    path = tmp_path / "vault.db"
    VaultRepository(path)
    return path


def run_password(
    monkeypatch: pytest.MonkeyPatch, vault: Path, stdin: str, *extra: str
) -> int:
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return admin_main(["--vault", str(vault), "web-password", *extra])


def test_web_password_reads_one_line_from_stdin_and_writes_a_private_hash(
    monkeypatch: pytest.MonkeyPatch,
    vault: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_password(monkeypatch, vault, PASSWORD + "\n") == 0

    path = default_credentials_path(vault)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    credentials = load_credentials(path)
    assert credentials.username == DEFAULT_USER and verify(
        credentials, DEFAULT_USER, PASSWORD
    )
    out = capsys.readouterr()
    assert PASSWORD not in out.out + out.err and str(path) in out.out
    assert PASSWORD not in path.read_text()


def test_web_password_changes_an_existing_password(
    monkeypatch: pytest.MonkeyPatch, vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_password(monkeypatch, vault, PASSWORD + "\n")
    capsys.readouterr()

    run_password(monkeypatch, vault, "a different long password\n", "--user", "alice")

    credentials = load_credentials(default_credentials_path(vault))
    assert credentials.username == "alice"
    assert verify(credentials, "alice", "a different long password")
    assert not verify(credentials, DEFAULT_USER, PASSWORD)
    assert "replaced" in capsys.readouterr().out


def test_web_password_never_takes_the_password_from_the_command_line(
    monkeypatch: pytest.MonkeyPatch, vault: Path
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(PASSWORD + "\n"))

    with pytest.raises(SystemExit) as exit_info:
        admin_main(["--vault", str(vault), "web-password", "--password", PASSWORD])

    assert exit_info.value.code == 2  # argparse: no such option
    assert not default_credentials_path(vault).exists()


@pytest.mark.parametrize("stdin", ["", "\n", "short\n"])
def test_web_password_refuses_a_weak_password_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    vault: Path,
    capsys: pytest.CaptureFixture[str],
    stdin: str,
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run_password(monkeypatch, vault, stdin)

    assert exit_info.value.code == 1
    assert "password" in capsys.readouterr().err
    assert not default_credentials_path(vault).exists()


def test_web_password_asks_twice_on_a_terminal_and_refuses_a_mismatch(
    monkeypatch: pytest.MonkeyPatch, vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import getpass

    answers = iter([PASSWORD, PASSWORD + "typo"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))

    with pytest.raises(SystemExit) as exit_info:
        admin_main(["--vault", str(vault), "web-password"])

    assert exit_info.value.code == 1
    assert "differ" in capsys.readouterr().err
    assert not default_credentials_path(vault).exists()


def test_web_password_accepts_a_matching_pair_on_a_terminal(
    monkeypatch: pytest.MonkeyPatch, vault: Path
) -> None:
    import getpass

    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))

    assert admin_main(["--vault", str(vault), "web-password"]) == 0

    assert verify(
        load_credentials(default_credentials_path(vault)), "operator", PASSWORD
    )


def test_web_password_can_write_to_an_explicit_file_without_a_vault(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere" / "login.json"
    monkeypatch.delenv("KASANE_VAULT_PATH", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(PASSWORD + "\n"))

    assert admin_main(["web-password", "--credentials", str(target)]) == 0

    assert stat.S_IMODE(target.stat().st_mode) == 0o600
