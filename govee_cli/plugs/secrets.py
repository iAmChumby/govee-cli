"""Per-driver secrets: credentials live here, never in ``config.json``.

Storage is one JSON file keyed by driver name::

    {"tplink-cloud": {"email": "...", "password": "..."}}

at ``~/.config/govee-cli/secrets.json`` with mode 0600. Config is meant to be
read, copied and pasted into bug reports; a password in it would leak the first
time anyone did that. Keeping secrets in a separate 0600 file also means
``govee-cli plug secret set`` can be the only writer.

**Environment wins.** ``GOVEE_CLI_SECRET_<DRIVER>_<KEY>`` (upper-cased, ``-`` →
``_``) overrides the file, so a systemd unit or CI job can inject a credential
without writing one to disk.

**Read at call time, never at import.** Both the file path and the file contents
are looked up per ``get()``: a process that has been running since before the
secret was set must see it without a restart, and tests can repoint the module
attribute. A missing, corrupt or oddly-shaped file means "no secret" (``None``),
never a traceback — "not configured" is a normal state a driver must be able to
report.

Nothing in this module logs or prints a secret value, including ``repr``.
"""

from __future__ import annotations

import json
import os
import pathlib

# Module-level, overridable the same way config._CONFIG_PATH is: mock.py's
# install() and tests/conftest.py repoint these at a temp dir so no test run and
# no demo sidecar can touch the real files. Code must read them through the
# module (``secrets_mod.SECRETS_PATH`` / bare module globals inside this file),
# not capture them at import.
SECRETS_PATH = pathlib.Path.home() / ".config" / "govee-cli" / "secrets.json"
# Drop-in driver modules live here (imported as code, so the loader checks POSIX
# ownership and permissions before importing — see plugs/registry.py).
DROPIN_DIR = pathlib.Path.home() / ".config" / "govee-cli" / "drivers"
# One subdirectory per driver for caches that are not secrets (a cloud token).
DRIVER_STATE_DIR = pathlib.Path.home() / ".config" / "govee-cli" / "driver-state"

_ENV_PREFIX = "GOVEE_CLI_SECRET_"


def env_var_name(driver: str, key: str) -> str:
    """The environment override for one secret, e.g.
    ``GOVEE_CLI_SECRET_TPLINK_CLOUD_PASSWORD``.

    Public because error messages name it: a user whose driver says "secret not
    set" needs to know both ways to set it.
    """
    driver_part = driver.upper().replace("-", "_")
    key_part = key.upper().replace("-", "_")
    return f"{_ENV_PREFIX}{driver_part}_{key_part}"


def _read_document(*, strict: bool = False) -> dict:
    """Read the secrets file.

    Tolerant by default: any problem at all reads as an empty store, because a
    missing file is the normal first-run state and a corrupt one is a user
    having edited it by hand. In both cases the honest answer to every ``get``
    is ``None``, and the driver reports "secret not set" rather than this module
    raising somewhere far from the CLI command that could fix it.

    ``strict=True`` is the write path. A merge-write that starts from ``{}``
    because the existing file would not parse would silently discard every
    other driver's credentials, so there the file is left untouched and the
    user is told to fix or delete it. The message never quotes file contents.
    """
    try:
        with open(SECRETS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:  # ValueError covers JSON and UTF-8 decode errors
        if strict:
            raise ValueError(
                f"{SECRETS_PATH} could not be read as JSON ({exc}); "
                "fix or delete it — nothing was written"
            ) from exc
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(
                f"{SECRETS_PATH} does not hold a JSON object; "
                "fix or delete it — nothing was written"
            )
        return {}
    return raw


def _write_document(document: dict) -> None:
    """Atomically replace the secrets file with ``document``.

    Written to a sibling temp file and ``os.replace``d into place, so a reader
    (the sidecar, a scheduler firing) always sees a complete file. The temp file
    is created with mode 0600 via ``os.open`` — creating it world-readable and
    chmod-ing afterwards would leave a window where the credentials are exposed,
    and on a crash the window never closes.
    """
    path = SECRETS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if os.name == "posix":
            # os.open's mode is filtered by umask; this pins 0600 regardless.
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


class Secrets:
    """Read-only view of one driver's secrets.

    Handed to a driver through :class:`~govee_cli.plugs.driver.DriverContext`.
    There is deliberately no setter: a driver may read its own credentials and
    nothing else, and writing is an explicit user action (``plug secret set``)
    rather than something a driver can do to the store behind the user's back.
    """

    def __init__(self, driver: str) -> None:
        self._driver = driver

    @property
    def driver(self) -> str:
        return self._driver

    def get(self, key: str) -> str | None:
        """The secret's value, or ``None`` when it is not configured.

        The environment override is checked first, then the file, read fresh on
        every call. An empty environment value counts as set — an explicit
        ``FOO=`` is a decision, and silently falling through to a stale file
        would be the surprising behaviour.
        """
        env_value = os.environ.get(env_var_name(self._driver, key))
        if env_value is not None:
            return env_value
        section = _read_document().get(self._driver)
        if not isinstance(section, dict):
            return None
        value = section.get(key)
        return value if isinstance(value, str) else None

    def __repr__(self) -> str:
        # Never include values: this object can end up inside a DriverContext
        # repr in a log line.
        return f"Secrets(driver={self._driver!r})"


def secrets_for(driver: str) -> Secrets:
    """The read-only secrets accessor for ``driver``."""
    return Secrets(driver)


def set_secret(driver: str, key: str, value: str) -> None:
    """Store one secret for ``driver``. The only write path to the store.

    Values are never echoed, logged or returned — the caller is a CLI command
    that prompted for them without echo, and printing them anywhere would undo
    that.
    """
    if not driver or not key:
        raise ValueError("driver and key must be non-empty")
    document = _read_document(strict=True)
    section = document.get(driver)
    if not isinstance(section, dict):
        section = {}
        document[driver] = section
    section[key] = value
    _write_document(document)
