"""An example drop-in plug driver: a plug driven by a command-line tool.

Copy this file into ``~/.config/govee-cli/drivers/cli_wrapper.py`` (or install
it as a package and register it under the ``govee_cli.plug_drivers`` entry-point
group), then add the plug::

    govee-cli plug add --driver cli-wrapper --id shed-plug --name "Shed Plug"

``--option`` stores plain strings and this driver needs lists, so set
``argv_on``/``argv_off``/``argv_state``/``on_pattern`` by editing the plug's
``driver_options`` in ``~/.config/govee-cli/config.json`` (docs/plug-drivers.md
walks through it).

Every command is a **list of arguments**, run without a shell. govee-cli itself
never executes commands from config; this file is user code that has chosen to
spawn one, and the drop-in permission rules are what keep that choice safe.

The honesty rule is the point of the state mapping below: a clean exit whose
output matches no pattern is reported as **unknown** (``on=None``), never as
off. A tool that has started printing a warning, or a plug that has vanished
from its output entirely, must not render as a relay that is known to be open.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any

from govee_cli.plugs.driver import DriverContext, DriverError, PlugRef, PlugState

#: How long one command may run before the driver gives up on it. The service's
#: own deadline is a backstop (default 10s, ``plug_drivers.<name>.timeout_s``);
#: it cannot kill a hung thread, so a driver must time out its own I/O first.
DEFAULT_TIMEOUT_S = 5.0

#: How much of a failing command's stderr is worth showing. A tool can print a
#: stack trace; the user needs the line that says what went wrong.
_STDERR_CHARS = 300


class CliWrapperDriver:
    """Run ``argv_on`` / ``argv_off`` / ``argv_state`` for each plug.

    Per-plug options (all in the device's ``driver_options``):

    - ``argv_on``, ``argv_off``, ``argv_state``: lists of strings, the command
      and its arguments. Required by the method that uses each one.
    - ``on_pattern``: a regex searched in ``argv_state``'s stdout; a match means
      the plug is on. Required by ``get_state``.
    - ``off_pattern``: an optional regex meaning the plug is off. Without it, a
      clean exit that does not match ``on_pattern`` is unknown, not off.
    - ``timeout_s``: seconds one command may take (default 5).
    """

    name = "cli-wrapper"
    api_version = 1

    def __init__(self, ctx: DriverContext) -> None:
        self._ctx = ctx

    # -- driver interface --------------------------------------------------

    def turn_on(self, plug: PlugRef) -> None:
        self._run(plug, "argv_on")

    def turn_off(self, plug: PlugRef) -> None:
        self._run(plug, "argv_off")

    def get_state(self, plug: PlugRef) -> PlugState:
        on_pattern = self._required_pattern(plug, "on_pattern")
        off_pattern = self._optional_pattern(plug, "off_pattern")
        output = self._run(plug, "argv_state")

        if on_pattern.search(output):
            return PlugState(on=True, detail="matched on_pattern")
        if off_pattern is not None and off_pattern.search(output):
            return PlugState(on=False, detail="matched off_pattern")
        return PlugState(
            on=None,
            detail=(
                "command succeeded but its output matched neither on_pattern"
                " nor off_pattern"
            ),
        )

    # -- options -----------------------------------------------------------

    @staticmethod
    def _label(plug: PlugRef) -> str:
        return plug.name or plug.device_id

    def _options(self, plug: PlugRef) -> Mapping[str, Any]:
        return plug.options or {}

    def _timeout(self, plug: PlugRef) -> float:
        raw = self._options(plug).get("timeout_s", DEFAULT_TIMEOUT_S)
        try:
            timeout = float(raw)
        except (TypeError, ValueError):
            timeout = 0.0
        if timeout <= 0:
            raise DriverError(
                f"plug '{self._label(plug)}': 'timeout_s' must be a positive "
                f"number of seconds (got {raw!r})"
            )
        return timeout

    def _argv(self, plug: PlugRef, key: str) -> list[str]:
        """The configured argv for ``key``, or a DriverError naming the option."""
        raw = self._options(plug).get(key)
        if raw is None:
            raise DriverError(
                f"plug '{self._label(plug)}' has no '{key}' driver option; "
                f"add it to the plug's driver_options as a list of strings"
            )
        if isinstance(raw, str) or not isinstance(raw, Sequence):
            raise DriverError(
                f"plug '{self._label(plug)}': '{key}' must be a list of strings, "
                "not a single command line (there is no shell)"
            )
        argv = list(raw)
        if not argv or not all(isinstance(arg, str) and arg for arg in argv):
            raise DriverError(
                f"plug '{self._label(plug)}': '{key}' must be a non-empty list "
                "of non-empty strings"
            )
        return argv

    def _pattern(self, plug: PlugRef, key: str, raw: Any) -> re.Pattern[str]:
        """Compile ``raw`` as ``key``'s regex, or raise a DriverError naming it."""
        if not isinstance(raw, str):
            raise DriverError(
                f"plug '{self._label(plug)}': '{key}' must be a regular "
                f"expression string (got {type(raw).__name__})"
            )
        try:
            return re.compile(raw)
        except re.error as exc:
            raise DriverError(
                f"plug '{self._label(plug)}': '{key}' is not a valid regular "
                f"expression: {exc}"
            ) from None

    def _required_pattern(self, plug: PlugRef, key: str) -> re.Pattern[str]:
        raw = self._options(plug).get(key)
        if raw is None or raw == "":
            raise DriverError(
                f"plug '{self._label(plug)}' has no '{key}' driver option; "
                "it is a regular expression matched against the state "
                "command's output"
            )
        return self._pattern(plug, key, raw)

    def _optional_pattern(self, plug: PlugRef, key: str) -> re.Pattern[str] | None:
        raw = self._options(plug).get(key)
        if raw is None or raw == "":
            return None
        return self._pattern(plug, key, raw)

    # -- the one subprocess call -------------------------------------------

    def _run(self, plug: PlugRef, key: str) -> str:
        """Run ``key``'s argv and return its stdout, or raise DriverError.

        ``shell=True`` is deliberately absent: the argv is executed directly,
        so a value that came from config is an argument, never a command line.
        A non-zero exit is a failure even when the output looks right — a tool
        that writes the new state and then fails has not finished its job.
        """
        argv = self._argv(plug, key)
        timeout = self._timeout(plug)
        try:
            completed = subprocess.run(
                argv,
                timeout=timeout,
                capture_output=True,
                text=True,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise DriverError(
                f"plug '{self._label(plug)}': '{key}' command timed out after "
                f"{timeout}s"
            ) from None
        except FileNotFoundError:
            raise DriverError(
                f"plug '{self._label(plug)}': could not run '{argv[0]}': "
                "no such executable"
            ) from None
        except OSError as exc:
            raise DriverError(
                f"plug '{self._label(plug)}': could not run '{argv[0]}': {exc}"
            ) from None

        if completed.returncode != 0:
            stderr = " ".join((completed.stderr or "").split())
            if len(stderr) > _STDERR_CHARS:
                stderr = "…" + stderr[-_STDERR_CHARS:]
            suffix = f": {stderr}" if stderr else ""
            raise DriverError(
                f"plug '{self._label(plug)}': '{key}' command exited "
                f"{completed.returncode}{suffix}"
            )
        return completed.stdout or ""
