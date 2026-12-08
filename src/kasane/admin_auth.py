"""The operator's login for ``kasane-admin web`` (Issue #114).

One account (a user name and a password) stored as a salted ``scrypt`` hash in a
small JSON file next to the Vault.  The password is set from the command line
(``kasane-admin web-password``), never from the web page (no first-visitor setup
page: whoever reached it first would win), never from ``argv`` and never logged.

The file is written atomically with mode 0600.  The web process refuses to start
when the file is missing, malformed, from another version or readable by others.
It is not a defence against someone who can already read the file or the Vault.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

CREDENTIALS_VERSION = 1
CREDENTIALS_SUFFIX = ".admin-web.json"
MIN_PASSWORD_CHARS = 12
MAX_PASSWORD_CHARS = 256
DEFAULT_USER = "operator"
USER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
SALT_BYTES = 16
KEY_BYTES = 32
# scrypt cost: N=2**17, r=8, p=1 (the OWASP minimum) needs about 128 MiB and takes
# about 0.3 s; files written with the older N=2**15 default keep verifying; the
# parameters live in the file, so a stronger setting needs no code change.
DEFAULT_N = 2**17
DEFAULT_R = 8
DEFAULT_P = 1
_N_RANGE = (2**4, 2**20)
_MAXMEM = 256 * 1024 * 1024


class CredentialsError(ValueError):
    """The credentials file is missing, unusable or unsafe; says how to fix it."""


@dataclass(frozen=True)
class ScryptParams:
    n: int = DEFAULT_N
    r: int = DEFAULT_R
    p: int = DEFAULT_P

    def validate(self) -> None:
        n_ok = (
            isinstance(self.n, int)
            and _N_RANGE[0] <= self.n <= _N_RANGE[1]
            and self.n & (self.n - 1) == 0
        )
        if not (n_ok and 1 <= self.r <= 16 and 1 <= self.p <= 4):
            raise CredentialsError("the scrypt parameters in the file are not valid")
        if 128 * self.r * (self.n + self.p) > _MAXMEM:
            # hashlib.scrypt would refuse these at the first sign-in (a 500): refuse
            # the file at load time instead, with a message.
            raise CredentialsError(
                "the scrypt parameters in the file need too much memory"
            )


@dataclass(frozen=True)
class Credentials:
    username: str
    salt: bytes
    key: bytes
    params: ScryptParams


def default_credentials_path(vault_path: str | Path) -> Path:
    """Beside the Vault: ``vault.db`` gives ``vault.admin-web.json``."""

    return Path(vault_path).expanduser().with_suffix(CREDENTIALS_SUFFIX)


def _derive(password: str, salt: bytes, params: ScryptParams) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=params.n,
        r=params.r,
        p=params.p,
        maxmem=_MAXMEM,
        dklen=KEY_BYTES,
    )


def check_new_password(password: str, username: str) -> None:
    """Refuse a password that is too short or obviously the account name."""

    if len(password) < MIN_PASSWORD_CHARS:
        raise CredentialsError(
            f"the password must have at least {MIN_PASSWORD_CHARS} characters"
        )
    if len(password) > MAX_PASSWORD_CHARS:
        raise CredentialsError(
            f"the password may have at most {MAX_PASSWORD_CHARS} characters"
        )
    if password.casefold() == username.casefold() or len(set(password)) < 4:
        raise CredentialsError("choose a password that is not trivially guessable")


def make_credentials(
    username: str, password: str, *, params: ScryptParams | None = None
) -> Credentials:
    if not USER_PATTERN.fullmatch(username):
        raise CredentialsError(
            "the user name must be 1-64 characters: letters, digits, . _ @ -"
        )
    check_new_password(password, username)
    chosen = params or ScryptParams()
    chosen.validate()
    salt = secrets.token_bytes(SALT_BYTES)
    return Credentials(username, salt, _derive(password, salt, chosen), chosen)


def verify(credentials: Credentials, username: str, password: str) -> bool:
    """True only for the right user name AND the right password (constant time)."""

    # A longer input is never a valid password (new ones are capped): it is hashed
    # as its prefix only to cost the same, and refused: it must not authenticate as
    # that prefix.
    derived = _derive(
        password[:MAX_PASSWORD_CHARS], credentials.salt, credentials.params
    )
    same_key = hmac.compare_digest(derived, credentials.key)
    same_user = hmac.compare_digest(
        username.encode("utf-8"), credentials.username.encode("utf-8")
    )
    within_cap = len(password) <= MAX_PASSWORD_CHARS
    return bool(same_key & same_user & within_cap)  # every part is always evaluated


def _encode(credentials: Credentials) -> str:
    return json.dumps(
        {
            "version": CREDENTIALS_VERSION,
            "username": credentials.username,
            "scrypt": {
                "n": credentials.params.n,
                "r": credentials.params.r,
                "p": credentials.params.p,
                "salt": base64.b64encode(credentials.salt).decode("ascii"),
                "key": base64.b64encode(credentials.key).decode("ascii"),
            },
        },
        indent=2,
        sort_keys=True,
    )


def write_credentials(path: str | Path, credentials: Credentials) -> Path:
    """Atomically replace the file; the new file is 0600 from its first byte."""

    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=".admin-web-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_encode(credentials) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise
    return target


def _how_to_create(path: Path) -> str:
    return f"create the login with `kasane-admin web-password` (file: {path})"


def load_credentials(path: str | Path) -> Credentials:
    """Read and validate the file; every problem is a :class:`CredentialsError`."""

    target = Path(path).expanduser()
    try:
        info = target.stat()
    except FileNotFoundError:
        raise CredentialsError(
            f"no login is set up for the web page: {_how_to_create(target)}"
        ) from None
    if not stat.S_ISREG(info.st_mode):
        raise CredentialsError(f"{target} is not a regular file")
    if info.st_mode & 0o077:
        raise CredentialsError(
            f"{target} is readable by other users (mode "
            f"{stat.S_IMODE(info.st_mode):04o}); run `chmod 600` on it, or set the "
            "password again"
        )
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if raw["version"] != CREDENTIALS_VERSION:
            raise CredentialsError(
                f"{target} has an unknown version: {raw['version']!r}"
            )
        block = raw["scrypt"]
        params = ScryptParams(int(block["n"]), int(block["r"]), int(block["p"]))
        credentials = Credentials(
            str(raw["username"]),
            base64.b64decode(block["salt"], validate=True),
            base64.b64decode(block["key"], validate=True),
            params,
        )
    except CredentialsError:
        raise
    except (OSError, ValueError, KeyError, TypeError, binascii.Error) as error:
        raise CredentialsError(
            f"{target} is not a valid login file ({type(error).__name__}); "
            f"{_how_to_create(target)}"
        ) from error
    params.validate()
    if not USER_PATTERN.fullmatch(credentials.username):
        raise CredentialsError(f"{target} holds an invalid user name")
    if len(credentials.salt) < SALT_BYTES or len(credentials.key) != KEY_BYTES:
        raise CredentialsError(f"{target} holds a malformed hash")
    return credentials
