"""Groups may mix lights and plugs. Kind decides the path, before transport.

A Govee plug's config key is MAC-shaped (``16:DA:7C:E8:B1:18:F2:9C``), so the
light path's ``transport_for``/BLE fallback would happily treat it as an
address and send GATT packets to real hardware. Every test here runs with a
guard that fails the moment a BLE client is constructed, and the spy test also
pins that ``transport_for`` never sees a plug's SKU.

Plugs are driver-backed: power is the only command they support, their calls
run in parallel under the service's own per-driver inflight limit, and an
unreadable/offline plug is a reported failure — never a green tick.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any

import pytest
from click.testing import CliRunner

import govee_cli.ble as ble_mod
import govee_cli.http_v2 as http_v2_mod
from govee_cli.cli import main
from govee_cli.commands import group as group_cmd
from govee_cli.commands import plug as plug_cmd
from govee_cli.config import DeviceConfig, GoveeConfig, load_config, save_config
from govee_cli.plugs.driver import DriverError, PlugState
from govee_cli.plugs.registry import DriverRegistry, LoadedDriver

# Don't import the app until the module-level CLI tests have been collected;
# these env vars only matter to the one sidecar test at the bottom.
os.environ.setdefault("GOVEE_WEBUI_MOCK", "1")
os.environ.setdefault("GOVEE_WEBUI_MOCK_LATENCY", "0-0")
os.environ.setdefault("GOVEE_WEBUI_SCHEDULER", "0")

PLUG_ID = "16:DA:7C:E8:B1:18:F2:9C"
PLUG_NAME = "Christmas Tree"
LIGHT_ID = "50:CE:E8:6E:80:C6:50:3F"
LIGHT_NAME = "Shelf Lamp"
DRIVER = "fake"


# --------------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def ble_guard(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    """Fail loudly if any code path constructs a BLE client.

    Both names are patched: the CLI holds a module-level ``GoveeBLE`` binding,
    while the sidecar's BLE helper imports it lazily from the package.
    """
    constructed: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class RecordingBle:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            constructed.append((args, kwargs))
            raise AssertionError("BLE client constructed for a plug member")

    monkeypatch.setattr(group_cmd, "GoveeBLE", RecordingBle)
    monkeypatch.setattr(ble_mod, "GoveeBLE", RecordingBle)
    return constructed


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def install_registry(monkeypatch: pytest.MonkeyPatch):
    """Point the plug command's registry seam at a hand-built registry.

    ``group.py`` reaches the service through ``commands.plug._service``, which
    reads this module-level name at call time, so one patch serves both CLIs.
    """

    def _install(*drivers: type) -> DriverRegistry:
        registry = DriverRegistry(
            loaded={
                driver.name: LoadedDriver(
                    name=driver.name, cls=driver, source=f"tests:{driver.name}"
                )
                for driver in drivers
            }
        )
        monkeypatch.setattr(plug_cmd, "get_registry", lambda: registry)
        return registry

    return _install


def make_driver(
    name: str = DRIVER,
    *,
    on: bool | None = True,
    turn_error: Exception | None = None,
    state_error: Exception | None = None,
    delay: float = 0.0,
) -> type:
    """A real driver class, constructed by the production registry path."""

    class _Driver:
        api_version = 1
        calls: list[tuple[str, str]] = []

        def __init__(self, ctx: Any) -> None:
            self.ctx = ctx

        def turn_on(self, plug: Any) -> None:
            if delay:
                time.sleep(delay)
            type(self).calls.append(("on", plug.device_id))
            if turn_error is not None:
                raise turn_error

        def turn_off(self, plug: Any) -> None:
            if delay:
                time.sleep(delay)
            type(self).calls.append(("off", plug.device_id))
            if turn_error is not None:
                raise turn_error

        def get_state(self, plug: Any) -> PlugState:
            if state_error is not None:
                raise state_error
            return PlugState(on=on)

    _Driver.name = name
    _Driver.__name__ = f"Fake_{re.sub(r'[^0-9A-Za-z]', '_', name)}"
    return _Driver


class FakeV2:
    """The cloud-v2 client surface ``group run`` reaches, recording calls."""

    calls: list[tuple[Any, ...]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def turn_on(self, model: str, device_id: str) -> None:
        type(self).calls.append(("on", model, device_id))

    def turn_off(self, model: str, device_id: str) -> None:
        type(self).calls.append(("off", model, device_id))

    def set_brightness(self, model: str, device_id: str, value: int) -> None:
        type(self).calls.append(("brightness", model, device_id, value))


@pytest.fixture
def fake_cloud(monkeypatch: pytest.MonkeyPatch) -> type[FakeV2]:
    FakeV2.calls.clear()
    monkeypatch.setattr(http_v2_mod, "GoveeHTTPv2", FakeV2)
    return FakeV2


def light() -> tuple[str, DeviceConfig]:
    return LIGHT_ID, DeviceConfig(model="H6022", name=LIGHT_NAME)


def plug(
    key: str = PLUG_ID, name: str = PLUG_NAME, driver: str = DRIVER
) -> tuple[str, DeviceConfig]:
    return (
        key,
        DeviceConfig(model="H5083", name=name, kind="plug", driver=driver),
    )


def write_config(
    *devices: tuple[str, DeviceConfig], groups: dict[str, list[str]] | None = None
) -> None:
    # A key is needed for the unconditional GoveeHTTP() construction in
    # `group state`; nothing in these tests ever reaches the network.
    save_config(
        GoveeConfig(
            api_key="test-key",
            devices=dict(devices),
            groups=dict(groups or {}),
        )
    )


# ---------------------------------------------------------------------- CLI run


def test_plug_member_never_reaches_transport_for(
    runner: CliRunner,
    install_registry,
    fake_cloud: type[FakeV2],
    monkeypatch: pytest.MonkeyPatch,
    ble_guard: list[Any],
) -> None:
    install_registry(make_driver())
    write_config(
        light(),
        plug(),
        groups={"mixed": [LIGHT_NAME, PLUG_NAME]},
    )

    seen_models: list[str | None] = []
    real_transport_for = group_cmd.transport_for

    def spy(model: str | None, **kwargs: Any) -> str:
        seen_models.append(model)
        return real_transport_for(model, **kwargs)

    monkeypatch.setattr(group_cmd, "transport_for", spy)

    result = runner.invoke(main, ["group", "run", "mixed", "power", "on"])

    assert result.exit_code == 0, result.output
    assert "H5083" not in seen_models
    assert seen_models == ["H6022"]
    assert ble_guard == []
    assert fake_cloud.calls == [("on", "H6022", LIGHT_ID)]


def test_power_hits_lights_and_plugs(
    runner: CliRunner, install_registry, fake_cloud: type[FakeV2]
) -> None:
    driver = make_driver(on=True)
    install_registry(driver)
    write_config(
        light(),
        plug(),
        groups={"mixed": [LIGHT_NAME, PLUG_NAME]},
    )

    result = runner.invoke(main, ["group", "run", "mixed", "power", "on"])

    assert result.exit_code == 0, result.output
    assert driver.calls == [("on", PLUG_ID)]
    assert fake_cloud.calls == [("on", "H6022", LIGHT_ID)]
    assert PLUG_NAME in result.output
    assert LIGHT_ID in result.output


def test_non_power_command_skips_plugs_with_reason(
    runner: CliRunner, install_registry, fake_cloud: type[FakeV2]
) -> None:
    driver = make_driver()
    install_registry(driver)
    write_config(
        light(),
        plug(),
        groups={"mixed": [LIGHT_NAME, PLUG_NAME]},
    )

    result = runner.invoke(main, ["group", "run", "mixed", "brightness", "40"])

    assert result.exit_code == 0, result.output
    assert f'skipped "{PLUG_NAME}": a plug only supports power' in result.output
    assert driver.calls == []
    assert fake_cloud.calls == [("brightness", "H6022", LIGHT_ID, 40)]


def test_plugs_run_in_parallel(runner: CliRunner, install_registry) -> None:
    driver = make_driver(delay=0.5)
    install_registry(driver)
    second = (
        "16:DA:7C:E8:B1:18:F2:9D",
        DeviceConfig(model="H5083", name="Desk Plug", kind="plug", driver=DRIVER),
    )
    write_config(
        plug(),
        second,
        groups={"plugs": [PLUG_NAME, "Desk Plug"]},
    )

    started = time.monotonic()
    result = runner.invoke(main, ["group", "run", "plugs", "power", "on"])
    elapsed = time.monotonic() - started

    assert result.exit_code == 0, result.output
    assert elapsed < 0.9, f"two 0.5s plugs took {elapsed:.2f}s — they ran serially"
    assert sorted(driver.calls) == [
        ("on", "16:DA:7C:E8:B1:18:F2:9C"),
        ("on", "16:DA:7C:E8:B1:18:F2:9D"),
    ]


def test_all_plugs_offline_exits_1_and_reports_each(
    runner: CliRunner, install_registry
) -> None:
    install_registry(make_driver(turn_error=DriverError("offline")))
    second = (
        "16:DA:7C:E8:B1:18:F2:9D",
        DeviceConfig(model="H5083", name="Desk Plug", kind="plug", driver=DRIVER),
    )
    write_config(plug(), second, groups={"plugs": [PLUG_NAME, "Desk Plug"]})

    result = runner.invoke(main, ["group", "run", "plugs", "power", "on"])

    assert result.exit_code == 1, result.output
    assert result.output.count("offline") == 2
    assert "✅" not in result.output


def test_many_plugs_on_one_driver_never_trip_driver_busy(
    runner: CliRunner, install_registry
) -> None:
    driver = make_driver()
    install_registry(driver)
    entries = [
        plug(
            key=f"16:DA:7C:E8:B1:18:F2:{index:02X}",
            name=f"Plug {index}",
        )
        for index in range(5)
    ]
    write_config(*entries, groups={"plugs": [cfg.name or "" for _, cfg in entries]})

    result = runner.invoke(main, ["group", "run", "plugs", "power", "on"])

    assert result.exit_code == 0, result.output
    assert "driver busy" not in result.output
    assert len(driver.calls) == 5
    for index in range(5):
        assert f"Plug {index}" in result.output


def test_group_state_prints_plug_without_light_fields(
    runner: CliRunner, install_registry
) -> None:
    install_registry(make_driver(on=True))
    write_config(plug(), groups={"plugs": [PLUG_NAME]})

    result = runner.invoke(main, ["group", "state", "plugs"])

    assert result.exit_code == 0, result.output
    line = next(line for line in result.output.splitlines() if PLUG_NAME in line)
    assert "on" in line
    assert "brightness" not in line
    assert "temp" not in line
    assert "color" not in line


def test_group_state_labels_a_ledger_assumption(
    runner: CliRunner, install_registry
) -> None:
    from govee_cli import ledger

    install_registry(make_driver(state_error=DriverError("cloud unreachable")))
    write_config(plug(), groups={"plugs": [PLUG_NAME]})
    ledger.record_mode(PLUG_ID, "basic", None, None, source="group")

    result = runner.invoke(main, ["group", "state", "plugs"])

    # The read failed and the ledger's last command is only an assumption.
    assert result.exit_code == 1, result.output
    assert "unknown (cloud unreachable)" in result.output
    assert "last commanded on at " in result.output


# ------------------------------------------------------------------- sidecar


def test_sidecar_mixed_group_runs_power_and_skips_plugs_for_light_commands() -> None:
    """The router partitions by kind before ``resolve_ref`` can reject a plug."""
    from fastapi.testclient import TestClient

    from webui.api.main import create_app
    from webui.api.mock import uninstall as uninstall_mock

    driver = make_driver(on=True)
    registry = DriverRegistry(
        loaded={
            driver.name: LoadedDriver(
                name=driver.name, cls=driver, source=f"tests:{driver.name}"
            )
        }
    )

    app = create_app()
    try:
        # Register the plug and a mixed group in the seeded mock config.
        cfg = load_config()
        cfg.devices[PLUG_ID] = DeviceConfig(
            model="H5083", name=PLUG_NAME, kind="plug", driver=DRIVER
        )
        cfg.groups["mixed-plugs"] = [LIGHT_ID, PLUG_ID]
        save_config(cfg)

        from unittest.mock import patch

        with patch.object(plug_cmd, "get_registry", lambda: registry):
            with TestClient(app) as client:
                state = client.get("/api/v1/groups/mixed-plugs/state")
                assert state.status_code == 200, state.text
                members = state.json()["devices"]
                plug_member = next(m for m in members if m.get("id") == PLUG_ID)
                assert plug_member["kind"] == "plug"
                assert plug_member["plug_state"]["on"] is True
                assert "brightness" not in plug_member
                assert "capabilities" not in plug_member

                power = client.post(
                    "/api/v1/groups/mixed-plugs/run", json={"command": "power on"}
                )
                assert power.status_code == 200, power.text
                body = power.json()
                assert body["ok"] is True
                plug_result = next(r for r in body["results"] if r["id"] == PLUG_ID)
                assert plug_result["ok"] is True
                assert plug_result["kind"] == "plug"
                assert plug_result["plug_state"]["on"] is True
                assert driver.calls == [("on", PLUG_ID)]

                brightness = client.post(
                    "/api/v1/groups/mixed-plugs/run",
                    json={"command": "brightness 25"},
                )
                assert brightness.status_code == 200, brightness.text
                skipped = next(
                    r for r in brightness.json()["results"] if r["id"] == PLUG_ID
                )
                assert skipped["ok"] is True
                assert skipped["skipped"] == "a plug only supports power"
                # The light in the same group still received the command.
                assert any(
                    r["ok"] and r["id"] == LIGHT_ID
                    for r in brightness.json()["results"]
                )
    finally:
        uninstall_mock()
