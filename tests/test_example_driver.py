"""The example drop-in driver in ``examples/plug_drivers``, loaded as a user's file.

The example is the documentation: if it does not load through the drop-in path
and behave the way the guide says, the guide is wrong. So these tests do not
import the module directly — they run it through :func:`discover_drivers` with
an empty entry-point list and the real example directory, and drive it against
``sys.executable -c`` stand-ins for a command-line tool.

Two properties are pinned here beyond the happy path:

- **A clean exit that matches no pattern is unknown, not off.** The example
  exists to be copied; a copy that silently reports ``off`` whenever its tool
  prints something unexpected is the exact bug the plug work is about.
- **The subprocess's own timeout is enforced**, because the service's deadline
  cannot kill a hung thread — the guide tells authors to put the timeout on
  their own I/O, and the example has to prove that is what it does.

The POSIX permission gate is given a fake ``stat`` so the examples directory
passes on any OS; the gate itself is exercised in ``test_plug_registry.py``.
"""

from __future__ import annotations

import os
import stat as stat_mod
import sys
import types
from pathlib import Path

import pytest

from govee_cli.config import GoveeConfig
from govee_cli.plugs.driver import DriverError, PlugRef
from govee_cli.plugs.registry import discover_drivers, instantiate

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "plug_drivers"


def safe_stat(path) -> types.SimpleNamespace:
    """A stat result the POSIX drop-in gate accepts, on any platform."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    mode = stat_mod.S_IFDIR | 0o755 if Path(path).is_dir() else stat_mod.S_IFREG | 0o644
    return types.SimpleNamespace(st_mode=mode, st_uid=uid)


def make_driver():
    """The example, discovered as a drop-in and constructed through the registry."""
    registry = discover_drivers(eps=[], dropin_dir=EXAMPLES, stat=safe_stat)
    assert "cli-wrapper" in registry.loaded, registry.failed
    return instantiate("cli-wrapper", GoveeConfig(), registry=registry)


def py(code: str) -> list[str]:
    """An argv that runs ``code`` under this interpreter: a stand-in CLI."""
    return [sys.executable, "-c", code]


def make_plug(**options) -> PlugRef:
    return PlugRef(device_id="cli-wrapper:test", name="Kettle", model="", options=options)


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------


def test_example_loads_through_the_dropin_path() -> None:
    registry = discover_drivers(eps=[], dropin_dir=EXAMPLES, stat=safe_stat)

    assert "cli-wrapper" in registry.loaded
    loaded = registry.loaded["cli-wrapper"]
    assert loaded.source.endswith("cli_wrapper.py")
    assert loaded.api_version == 1
    assert registry.failed == []


# --------------------------------------------------------------------------
# on / off / state
# --------------------------------------------------------------------------


def test_on_and_off_run_their_own_argv(tmp_path) -> None:
    marker = tmp_path / "invoked.txt"
    driver = make_driver()
    plug = make_plug(
        argv_on=py(f"open({str(marker)!r}, 'w').write('on')"),
        argv_off=py(f"open({str(marker)!r}, 'w').write('off')"),
        on_pattern=r"^ON$",
    )

    driver.turn_on(plug)
    assert marker.read_text(encoding="utf-8") == "on"

    driver.turn_off(plug)
    assert marker.read_text(encoding="utf-8") == "off"


def test_state_maps_on_and_off_patterns() -> None:
    driver = make_driver()
    on_plug = make_plug(
        argv_state=py("print('ON')"), on_pattern=r"\bON\b", off_pattern=r"\bOFF\b"
    )
    off_plug = make_plug(
        argv_state=py("print('OFF')"), on_pattern=r"\bON\b", off_pattern=r"\bOFF\b"
    )

    assert driver.get_state(on_plug).on is True
    assert driver.get_state(off_plug).on is False


def test_state_without_off_pattern_is_unknown_not_off() -> None:
    """A clean exit that matches nothing on_pattern says is not evidence of off."""
    driver = make_driver()
    plug = make_plug(argv_state=py("print('OFF')"), on_pattern=r"\bON\b")

    state = driver.get_state(plug)

    assert state.on is None
    assert state.detail  # a reason, so the CLI can print "unknown (reason)"


def test_state_garbage_is_unknown() -> None:
    driver = make_driver()
    plug = make_plug(
        argv_state=py("print('temporarily unreachable')"),
        on_pattern=r"\bON\b",
        off_pattern=r"\bOFF\b",
    )

    state = driver.get_state(plug)

    assert state.on is None
    assert state.detail


# --------------------------------------------------------------------------
# failures
# --------------------------------------------------------------------------


def test_non_zero_exit_raises_with_code_and_stderr() -> None:
    driver = make_driver()
    plug = make_plug(
        argv_off=py("import sys; print('no such device', file=sys.stderr); sys.exit(3)"),
        on_pattern=r"\bON\b",
    )

    with pytest.raises(DriverError) as excinfo:
        driver.turn_off(plug)

    message = str(excinfo.value)
    assert "exited 3" in message
    assert "no such device" in message


def test_hang_raises_naming_the_timeout() -> None:
    driver = make_driver()
    plug = make_plug(
        argv_state=py("import time; time.sleep(10)"),
        on_pattern=r"\bON\b",
        timeout_s=0.5,
    )

    with pytest.raises(DriverError) as excinfo:
        driver.get_state(plug)

    message = str(excinfo.value)
    assert "timed out" in message
    assert "0.5" in message


def test_missing_option_raises_naming_it() -> None:
    driver = make_driver()
    plug = make_plug(on_pattern=r"\bON\b")

    with pytest.raises(DriverError) as excinfo:
        driver.turn_on(plug)

    assert "argv_on" in str(excinfo.value)


def test_state_without_on_pattern_raises_naming_it() -> None:
    driver = make_driver()
    plug = make_plug(argv_state=py("print('ON')"))

    with pytest.raises(DriverError) as excinfo:
        driver.get_state(plug)

    assert "on_pattern" in str(excinfo.value)


def test_argv_must_be_a_list_never_a_shell_string() -> None:
    driver = make_driver()
    plug = make_plug(argv_on="touch /tmp/pwned", on_pattern=r"\bON\b")

    with pytest.raises(DriverError) as excinfo:
        driver.turn_on(plug)

    message = str(excinfo.value)
    assert "argv_on" in message
    assert "list" in message
