"""The plug driver registry: entry points plus drop-in files.

Two claims carry the weight here:

- **Isolation.** A driver that raises on import, declares an unknown API
  version, or is refused for its file permissions must not take the others
  with it — the registry records it and loads the rest. If entry-point loading
  itself ever breaks the built-ins stop working too, deliberately, so this
  path is exercised on every run.
- **One mechanism.** A built-in, a pip-installed package and a file in
  ``~/.config/govee-cli/drivers/`` all arrive by the same loader. A name
  claimed twice is refused for both claimants, with an error naming both
  sources: the loader cannot know which one the user meant.

The POSIX permission check is code protection (drop-in modules run inside the
sidecar), and is exercised on Windows through the injectable ``stat`` and by
patching ``os.name`` at call time.
"""

from __future__ import annotations

import importlib.metadata
import os
import stat as stat_mod
import sys
import types

import pytest

from govee_cli.config import GoveeConfig
from govee_cli.plugs import registry as registry_mod
from govee_cli.plugs import secrets as secrets_mod
from govee_cli.plugs.driver import DriverError, PlugState
from govee_cli.plugs.registry import (
    ENTRY_POINT_GROUP,
    SUPPORTED_API_VERSIONS,
    DriverRegistry,
    FailedDriver,
    LoadedDriver,
    discover_drivers,
    get_registry,
    instantiate,
    reset_registry,
)

# --------------------------------------------------------------------------
# helpers: a driver source that is a real module, not a mock
# --------------------------------------------------------------------------

DRIVER_SRC = '''
from govee_cli.plugs.driver import PlugRef, PlugState


class __NAME__:
    name = "__NAME__"
    api_version = 1

    def __init__(self, ctx):
        self.ctx = ctx

    def turn_on(self, plug: PlugRef) -> None:
        pass

    def turn_off(self, plug: PlugRef) -> None:
        pass

    def get_state(self, plug: PlugRef) -> PlugState:
        return PlugState(on=True)
'''


def driver_source(name: str, api_version: int = 1) -> str:
    return DRIVER_SRC.replace("__NAME__", name).replace(
        "api_version = 1", f"api_version = {api_version}", 1
    )


def write_dropin(directory, filename: str, source: str):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(source, encoding="utf-8")
    return path


class FakeEntryPoint:
    """The slice of ``importlib.metadata.EntryPoint`` the loader uses."""

    def __init__(self, name: str, target, group: str = ENTRY_POINT_GROUP) -> None:
        self.name = name
        self.group = group
        self.value = f"tests.test_plug_registry:{name}"
        self._target = target

    def load(self):
        if isinstance(self._target, BaseException):
            raise self._target
        return self._target


class FakeEntryDriver:
    name = "fake"
    api_version = 1

    def __init__(self, ctx) -> None:
        self.ctx = ctx

    def turn_on(self, plug) -> None:
        pass

    def turn_off(self, plug) -> None:
        pass

    def get_state(self, plug) -> PlugState:
        return PlugState(on=True)


class RecordingDriver:
    name = "recording"
    api_version = 1
    last_ctx = None

    def __init__(self, ctx) -> None:
        type(self).last_ctx = ctx

    def turn_on(self, plug) -> None:
        pass

    def turn_off(self, plug) -> None:
        pass

    def get_state(self, plug) -> PlugState:
        return PlugState(on=True)


class ExplodingDriver:
    name = "exploding"
    api_version = 1

    def __init__(self, ctx) -> None:
        raise ValueError("missing token")


def fake_stat(*, mode: int, uid: int | None = None):
    """A stat callable: the directory looks normal, files carry ``mode``.

    The owner defaults to the user running the tests, so only the mode is
    under test unless a test passes ``uid`` (uid 0 is "us" only on Windows).
    """
    if uid is None:
        uid = os.getuid() if hasattr(os, "getuid") else 0

    def stat_fn(path) -> types.SimpleNamespace:
        if path.is_dir():
            return types.SimpleNamespace(st_mode=stat_mod.S_IFDIR | 0o755, st_uid=uid)
        return types.SimpleNamespace(st_mode=stat_mod.S_IFREG | mode, st_uid=uid)

    return stat_fn


@pytest.fixture(autouse=True)
def _clean_registry():
    """Belt and braces with conftest's reset: ``get_registry`` is process state."""
    reset_registry()
    yield
    reset_registry()


# --------------------------------------------------------------------------
# the two load paths
# --------------------------------------------------------------------------


def test_entry_point_driver_loads(tmp_path) -> None:
    fake_ep = FakeEntryPoint("fake", FakeEntryDriver)
    reg = discover_drivers(eps=[fake_ep], dropin_dir=tmp_path / "drivers")

    assert "fake" in reg.loaded
    assert reg.loaded["fake"].cls is FakeEntryDriver
    assert reg.loaded["fake"].api_version == 1
    assert reg.failed == []


def test_dropin_file_loads(tmp_path) -> None:
    path = write_dropin(tmp_path, "mine.py", driver_source("mine"))

    reg = discover_drivers(eps=[], dropin_dir=tmp_path)

    assert set(reg.loaded) == {"mine"}
    assert reg.loaded["mine"].source.endswith("mine.py")
    assert reg.loaded["mine"].source == str(path)
    # imported under a private name, never as the bare stem
    assert f"govee_cli_dropin_{path.stem}" in sys.modules


def test_dropin_dir_missing_is_not_an_error(tmp_path) -> None:
    reg = discover_drivers(eps=[], dropin_dir=tmp_path / "not-there")

    assert reg.loaded == {}
    assert reg.failed == []


def test_one_module_may_define_several_drivers(tmp_path) -> None:
    two = driver_source("first") + "\n\n" + driver_source("second")

    reg = discover_drivers(eps=[], dropin_dir=write_dropin(tmp_path, "two.py", two).parent)

    assert set(reg.loaded) == {"first", "second"}
    assert reg.loaded["first"].source == reg.loaded["second"].source


# --------------------------------------------------------------------------
# isolation
# --------------------------------------------------------------------------


def test_import_error_isolated(tmp_path) -> None:
    write_dropin(tmp_path, "bad.py", "raise RuntimeError('boom')\n")
    write_dropin(tmp_path, "ok.py", driver_source("ok"))

    reg = discover_drivers(eps=[], dropin_dir=tmp_path)

    assert "ok" in reg.loaded
    assert len(reg.failed) == 1
    bad = reg.failed[0]
    assert "boom" in bad.error
    assert bad.source.endswith("bad.py")
    assert bad.name == "bad"
    # a partially-imported module is not left behind claiming a name
    assert "bad" not in reg.loaded


def test_entry_point_load_error_isolated(tmp_path) -> None:
    good = FakeEntryPoint("fake", FakeEntryDriver)
    broken = FakeEntryPoint("broken", RuntimeError("ep exploded"))

    reg = discover_drivers(eps=[broken, good], dropin_dir=tmp_path / "drivers")

    assert "fake" in reg.loaded
    assert len(reg.failed) == 1
    assert "ep exploded" in reg.failed[0].error
    assert reg.failed[0].name == "broken"


def test_unknown_api_version_refused(tmp_path) -> None:
    write_dropin(tmp_path, "future.py", driver_source("future", api_version=2))

    reg = discover_drivers(eps=[], dropin_dir=tmp_path)

    assert reg.loaded == {}
    assert len(reg.failed) == 1
    assert "api_version 2 not supported" in reg.failed[0].error
    assert reg.failed[0].name == "future"


def test_duplicate_name_refuses_both(tmp_path) -> None:
    write_dropin(tmp_path, "a.py", driver_source("dup"))
    write_dropin(tmp_path, "b.py", driver_source("dup"))

    reg = discover_drivers(eps=[], dropin_dir=tmp_path)

    assert "dup" not in reg.loaded
    dups = [f for f in reg.failed if "dup" in f.error]
    assert len(dups) == 2
    # each entry names both claimants, so the user can see what to remove
    for entry in dups:
        assert "a.py" in entry.error
        assert "b.py" in entry.error


def test_duplicate_across_entry_point_and_dropin_refuses_both(tmp_path) -> None:
    write_dropin(tmp_path, "mine.py", driver_source("fake"))

    reg = discover_drivers(eps=[FakeEntryPoint("fake", FakeEntryDriver)], dropin_dir=tmp_path)

    assert "fake" not in reg.loaded
    assert len(reg.failed) == 2
    for entry in reg.failed:
        assert "mine.py" in entry.error
        assert "entry point" in entry.error


def test_reimported_class_is_not_registered_twice(tmp_path) -> None:
    helper_dir = tmp_path / "helperdir"
    helper_dir.mkdir()
    (helper_dir / "helper.py").write_text(driver_source("helper"), encoding="utf-8")
    # aliasing a class defined elsewhere must not make this module its owner
    source = (
        "import sys\n"
        f"sys.path.insert(0, {str(helper_dir)!r})\n"
        "from helper import helper\n"
        "Alias = helper\n"
    ) + driver_source("real")
    write_dropin(tmp_path, "mixed.py", source)

    reg = discover_drivers(eps=[], dropin_dir=tmp_path)

    assert "helper" not in reg.loaded
    assert "real" in reg.loaded


def test_aliased_class_in_one_module_registers_once(tmp_path) -> None:
    source = driver_source("solo") + "\n\nSoloAlias = solo\n"
    write_dropin(tmp_path, "alia.py", source)

    reg = discover_drivers(eps=[], dropin_dir=tmp_path)

    assert set(reg.loaded) == {"solo"}
    assert reg.failed == []


# --------------------------------------------------------------------------
# POSIX permission gate
# --------------------------------------------------------------------------


def test_group_writable_dropin_refused_on_posix(tmp_path, monkeypatch) -> None:
    write_dropin(tmp_path, "mine.py", driver_source("mine"))
    monkeypatch.setattr(registry_mod, "_is_posix", lambda: True)

    reg = discover_drivers(eps=[], dropin_dir=tmp_path, stat=fake_stat(mode=0o664))

    assert reg.loaded == {}
    assert len(reg.failed) == 1
    assert "group- or world-writable" in reg.failed[0].error


def test_group_writable_dir_refused_on_posix(tmp_path, monkeypatch) -> None:
    write_dropin(tmp_path, "mine.py", driver_source("mine"))
    monkeypatch.setattr(registry_mod, "_is_posix", lambda: True)

    def dir_only_stat(path):
        return types.SimpleNamespace(st_mode=stat_mod.S_IFDIR | 0o775, st_uid=0)

    reg = discover_drivers(eps=[], dropin_dir=tmp_path, stat=dir_only_stat)

    assert reg.loaded == {}
    assert len(reg.failed) == 1
    assert "group- or world-writable" in reg.failed[0].error
    assert str(tmp_path) == reg.failed[0].source


def test_not_owned_dropin_refused_on_posix(tmp_path, monkeypatch) -> None:
    write_dropin(tmp_path, "mine.py", driver_source("mine"))
    monkeypatch.setattr(registry_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)

    reg = discover_drivers(eps=[], dropin_dir=tmp_path, stat=fake_stat(mode=0o644, uid=0))

    assert reg.loaded == {}
    assert len(reg.failed) == 1
    assert "not owned by" in reg.failed[0].error


def test_permission_check_skipped_off_posix(tmp_path, monkeypatch) -> None:
    write_dropin(tmp_path, "mine.py", driver_source("mine"))
    monkeypatch.setattr(registry_mod, "_is_posix", lambda: False)

    reg = discover_drivers(eps=[], dropin_dir=tmp_path, stat=fake_stat(mode=0o777, uid=0))

    assert set(reg.loaded) == {"mine"}
    assert reg.failed == []


def test_is_posix_matches_this_platform() -> None:
    assert registry_mod._is_posix() == (os.name == "posix")


# --------------------------------------------------------------------------
# process cache
# --------------------------------------------------------------------------


def test_get_registry_caches_and_reset_clears(monkeypatch, tmp_path) -> None:
    calls = []

    def fake_discover(**kwargs):
        calls.append(kwargs)
        return DriverRegistry(loaded={}, failed=[])

    monkeypatch.setattr(registry_mod, "discover_drivers", fake_discover)

    first = get_registry()
    second = get_registry()
    assert first is second
    assert len(calls) == 1

    reset_registry()
    third = get_registry()
    assert third is not first
    assert len(calls) == 2


# --------------------------------------------------------------------------
# instantiate
# --------------------------------------------------------------------------


def _registry_with(**loaded) -> DriverRegistry:
    return DriverRegistry(
        loaded={
            name: LoadedDriver(name=name, cls=cls, source="test") for name, cls in loaded.items()
        },
        failed=[],
    )


def test_instantiate_builds_context(monkeypatch) -> None:
    monkeypatch.setattr(
        registry_mod, "discover_drivers", lambda **kw: _registry_with(recording=RecordingDriver)
    )
    reset_registry()
    cfg = GoveeConfig(plug_drivers={"recording": {"region": "eu"}})

    driver = instantiate("recording", cfg)

    assert isinstance(driver, RecordingDriver)
    ctx = RecordingDriver.last_ctx
    assert ctx.options == {"region": "eu"}
    assert ctx.secrets.driver == "recording"
    assert ctx.state_dir == secrets_mod.DRIVER_STATE_DIR / "recording"
    assert ctx.state_dir.is_dir(), "state dir is created on demand"
    assert ctx.log.name == "govee_cli.plugs.recording"


def test_instantiate_without_options(monkeypatch) -> None:
    monkeypatch.setattr(
        registry_mod, "discover_drivers", lambda **kw: _registry_with(recording=RecordingDriver)
    )
    reset_registry()

    instantiate("recording", GoveeConfig())

    assert RecordingDriver.last_ctx.options == {}


def test_instantiate_missing_driver(monkeypatch) -> None:
    monkeypatch.setattr(registry_mod, "discover_drivers", lambda **kw: DriverRegistry({}, []))
    reset_registry()

    with pytest.raises(DriverError) as excinfo:
        instantiate("nope", GoveeConfig())

    assert str(excinfo.value) == "driver 'nope' is not loaded: no such driver"


def test_instantiate_failed_driver_reports_why(monkeypatch) -> None:
    reg = DriverRegistry(
        loaded={},
        failed=[FailedDriver(source="bad.py", error="api_version 2 not supported", name="bad")],
    )
    monkeypatch.setattr(registry_mod, "discover_drivers", lambda **kw: reg)
    reset_registry()

    with pytest.raises(DriverError) as excinfo:
        instantiate("bad", GoveeConfig())

    assert str(excinfo.value) == "driver 'bad' is not loaded: api_version 2 not supported"


def test_instantiate_constructor_error_names_driver(monkeypatch) -> None:
    monkeypatch.setattr(
        registry_mod, "discover_drivers", lambda **kw: _registry_with(exploding=ExplodingDriver)
    )
    reset_registry()

    with pytest.raises(DriverError) as excinfo:
        instantiate("exploding", GoveeConfig())

    message = str(excinfo.value)
    assert "exploding" in message
    assert "missing token" in message


# --------------------------------------------------------------------------
# the extension path must be proven by the built-ins (Tasks 6-7 register them)
# --------------------------------------------------------------------------


def test_builtins_are_entry_points() -> None:
    names = {ep.name for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)}
    assert {"govee", "tplink-cloud"} <= names


def test_constants() -> None:
    assert ENTRY_POINT_GROUP == "govee_cli.plug_drivers"
    assert SUPPORTED_API_VERSIONS == frozenset({1})
