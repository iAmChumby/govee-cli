"""The `plug` command group, kind-aware `power`, and `info` for plugs.

Everything here runs against a hand-built registry holding a real driver class:
no test reaches the network, and the service's deadline/ledger machinery is the
production one. Two honesty rules are asserted directly:

* an unreadable state is `unknown (...)` and never `off`;
* the ledger's last commanded value is shown only as an assumption, with its
  time, never as measured state.

`power --device <plug>` must route to the service before the light resolver
sees the MAC-shaped key, and every light-only command must still fail fast with
the one message the spec fixes.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from govee_cli import ledger
from govee_cli.cli import main
from govee_cli.commands import plug as plug_cmd
from govee_cli.config import DeviceConfig, GoveeConfig, load_config, save_config
from govee_cli.plugs.driver import DiscoveredPlug, DriverError, PlugState
from govee_cli.plugs.registry import (
    DriverRegistry,
    FailedDriver,
    LoadedDriver,
)

PLUG_ID = "16:DA:7C:E8:B1:18:F2:9C"
OTHER_ID = "16:DA:7C:E8:B1:18:F2:9D"
PLUG_NAME = "Christmas Tree"
DRIVER = "fake"


def make_driver(
    name: str = DRIVER,
    *,
    on: bool | None = True,
    turn_error: Exception | None = None,
    state_error: Exception | None = None,
    discover: list[DiscoveredPlug] | None = None,
    discover_error: Exception | None = None,
) -> type:
    """A real driver class, constructed by the production registry path."""

    class _Driver:
        api_version = 1
        calls: list[tuple[str, str]] = []

        def __init__(self, ctx: Any) -> None:
            self.ctx = ctx

        def turn_on(self, plug: Any) -> None:
            type(self).calls.append(("on", plug.device_id))
            if turn_error is not None:
                raise turn_error

        def turn_off(self, plug: Any) -> None:
            type(self).calls.append(("off", plug.device_id))
            if turn_error is not None:
                raise turn_error

        def get_state(self, plug: Any) -> PlugState:
            if state_error is not None:
                raise state_error
            return PlugState(on=on)

    if discover is not None or discover_error is not None:

        def _discover(self: Any) -> list[DiscoveredPlug]:
            if discover_error is not None:
                raise discover_error
            return list(discover or [])

        _Driver.discover = _discover  # type: ignore[attr-defined]

    _Driver.name = name
    _Driver.__name__ = f"Fake_{re.sub(r'[^0-9A-Za-z]', '_', name)}"
    return _Driver


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def install_registry(monkeypatch: pytest.MonkeyPatch):
    """Point the command module's registry at a hand-built one."""

    def _install(*drivers: type, failed: list[FailedDriver] | None = None) -> DriverRegistry:
        registry = DriverRegistry(
            loaded={
                driver.name: LoadedDriver(
                    name=driver.name, cls=driver, source=f"tests:{driver.name}"
                )
                for driver in drivers
            },
            failed=list(failed or []),
        )
        monkeypatch.setattr(plug_cmd, "get_registry", lambda: registry)
        return registry

    return _install


def write_config(*devices: tuple[str, DeviceConfig], default_mac: str | None = None) -> None:
    save_config(GoveeConfig(devices=dict(devices), default_mac=default_mac))


def plug(
    key: str = PLUG_ID,
    name: str = PLUG_NAME,
    driver: str = DRIVER,
    model: str = "H5083",
    options: dict[str, Any] | None = None,
) -> tuple[str, DeviceConfig]:
    return (
        key,
        DeviceConfig(
            model=model,
            name=name,
            kind="plug",
            driver=driver,
            driver_options=dict(options or {}),
        ),
    )


def configured_plug(**kwargs: Any) -> None:
    write_config(plug(**kwargs))


class TestPlugPower:
    def test_plug_on_prints_readback(
        self, runner: CliRunner, install_registry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        driver = make_driver(on=True)
        install_registry(driver)
        configured_plug()
        result = runner.invoke(main, ["plug", "on", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert f'"{PLUG_NAME}": on' in result.output
        assert driver.calls == [("on", PLUG_ID)]

    def test_plug_off_prints_readback(
        self, runner: CliRunner, install_registry
    ) -> None:
        driver = make_driver(on=False)
        install_registry(driver)
        configured_plug()
        result = runner.invoke(main, ["plug", "off", PLUG_ID])
        assert result.exit_code == 0, result.output
        assert f'"{PLUG_NAME}": off' in result.output

    def test_plug_on_failure_exits_1(
        self, runner: CliRunner, install_registry
    ) -> None:
        driver = make_driver(turn_error=DriverError("relay refused the command"))
        install_registry(driver)
        configured_plug()
        result = runner.invoke(main, ["plug", "on", PLUG_NAME])
        assert result.exit_code == 1
        assert "relay refused the command" in result.output

    def test_plug_on_with_unreadable_readback_says_unread(
        self, runner: CliRunner, install_registry
    ) -> None:
        driver = make_driver(state_error=DriverError("no answer"))
        install_registry(driver)
        configured_plug()
        result = runner.invoke(main, ["plug", "on", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert "commanded on, state unread (no answer)" in result.output

    def test_unknown_ref_exits_1(self, runner: CliRunner, install_registry) -> None:
        install_registry(make_driver())
        configured_plug()
        result = runner.invoke(main, ["plug", "on", "Not A Plug"])
        assert result.exit_code == 1
        assert "Not A Plug" in result.output


class TestPlugState:
    def test_state_measured_on(self, runner: CliRunner, install_registry) -> None:
        install_registry(make_driver(on=True))
        configured_plug()
        result = runner.invoke(main, ["plug", "state", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert f'"{PLUG_NAME}": on' in result.output

    def test_state_measured_off(self, runner: CliRunner, install_registry) -> None:
        install_registry(make_driver(on=False))
        configured_plug()
        result = runner.invoke(main, ["plug", "state", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert f'"{PLUG_NAME}": off' in result.output

    def test_state_unknown_never_prints_off(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver(state_error=DriverError("token expired")))
        configured_plug()
        result = runner.invoke(main, ["plug", "state", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert "unknown (token expired)" in result.output
        assert " off" not in result.output

    def test_state_assumed_from_ledger_is_labelled(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver(state_error=DriverError("cloud unreachable")))
        configured_plug()
        ledger.record_mode(PLUG_ID, "basic", None, None, source="cli")
        result = runner.invoke(main, ["plug", "state", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert "unknown (cloud unreachable)" in result.output
        assert "— last commanded on at " in result.output
        assert re.search(r"last commanded on at \d{2}:\d{2}\s*$", result.output)


class TestKindAwarePower:
    def test_power_command_routes_plugs(
        self, runner: CliRunner, install_registry
    ) -> None:
        driver = make_driver(on=False)
        install_registry(driver)
        configured_plug()
        result = runner.invoke(main, ["power", "off", "--device", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert f'"{PLUG_NAME}": off' in result.output
        assert driver.calls == [("off", PLUG_ID)]

    def test_power_command_routes_default_device_plug(
        self, runner: CliRunner, install_registry
    ) -> None:
        driver = make_driver(on=True)
        install_registry(driver)
        configured_plug()
        write_config(plug(), default_mac=PLUG_ID)
        result = runner.invoke(main, ["power", "on"])
        assert result.exit_code == 0, result.output
        assert driver.calls == [("on", PLUG_ID)]

    def test_light_command_on_plug_fails_fast(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        configured_plug()
        result = runner.invoke(main, ["brightness", "50", "--device", PLUG_NAME])
        assert result.exit_code != 0
        assert f'"{PLUG_NAME}" is a plug; it only supports power.' in result.output


class TestPlugList:
    def test_list_shows_every_configured_plug(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver(on=True))
        write_config(plug(), plug(key=OTHER_ID, name="Desk Plug"))
        result = runner.invoke(main, ["plug", "list"])
        assert result.exit_code == 0, result.output
        assert "Christmas Tree" in result.output
        assert "Desk Plug" in result.output
        assert PLUG_ID in result.output
        assert OTHER_ID in result.output
        assert "driver=fake" in result.output
        assert "model=H5083" in result.output
        assert "state=on" in result.output

    def test_list_reports_unknown_with_detail(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver(state_error=DriverError("timed out")))
        configured_plug()
        result = runner.invoke(main, ["plug", "list"])
        assert result.exit_code == 0, result.output
        assert "state=unknown (timed out)" in result.output

    def test_list_with_no_plugs(self, runner: CliRunner, install_registry) -> None:
        install_registry(make_driver())
        write_config()
        result = runner.invoke(main, ["plug", "list"])
        assert result.exit_code == 0, result.output
        assert "No plugs configured." in result.output


class TestDrivers:
    def test_drivers_lists_failed_with_reason(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(
            make_driver(),
            failed=[
                FailedDriver(
                    source="/home/user/.config/govee-cli/drivers/bad.py",
                    error="api_version 2 not supported",
                    name="bad",
                )
            ],
        )
        result = runner.invoke(main, ["plug", "drivers"])
        assert result.exit_code == 0, result.output
        assert "fake" in result.output
        assert "tests:fake" in result.output
        assert "api v1" in result.output
        assert "/home/user/.config/govee-cli/drivers/bad.py" in result.output
        assert "api_version 2 not supported" in result.output

    def test_drivers_with_nothing_loaded_still_exits_0(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry()
        result = runner.invoke(main, ["plug", "drivers"])
        assert result.exit_code == 0, result.output
        assert "No plug drivers loaded." in result.output


class TestScan:
    def test_scan_without_sync_writes_nothing(
        self, runner: CliRunner, install_registry, tmp_path: Path
    ) -> None:
        found = DiscoveredPlug(
            device_id=PLUG_ID, name=PLUG_NAME, model="H5083", options={}
        )
        install_registry(make_driver(discover=[found]))
        configured_plug()  # config exists so there are real bytes to compare
        config_path = tmp_path / "config.json"
        before = config_path.read_bytes()

        result = runner.invoke(main, ["plug", "scan"])

        assert result.exit_code == 0, result.output
        assert PLUG_ID in result.output
        assert "(registered)" in result.output
        assert "Read-only scan" in result.output
        assert config_path.read_bytes() == before

    def test_scan_sync_registers_discovered_plugs(
        self, runner: CliRunner, install_registry
    ) -> None:
        found = DiscoveredPlug(
            device_id=OTHER_ID, name="Desk Plug", model="H5083", options={}
        )
        install_registry(make_driver(discover=[found]))
        write_config()

        result = runner.invoke(main, ["plug", "scan", "--sync"])

        assert result.exit_code == 0, result.output
        assert "added" in result.output
        cfg = load_config()
        entry = cfg.devices.get(OTHER_ID)
        assert entry is not None
        assert entry.kind == "plug"
        assert entry.driver == "fake"
        assert entry.name == "Desk Plug"

    def test_scan_reports_driver_without_discover(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        write_config()
        result = runner.invoke(main, ["plug", "scan"])
        assert result.exit_code == 0, result.output
        assert "discovery not supported" in result.output

    def test_scan_one_driver_failing_does_not_stop_the_others(
        self, runner: CliRunner, install_registry
    ) -> None:
        found = DiscoveredPlug(
            device_id=OTHER_ID, name="Desk Plug", model="HS103", options={}
        )
        install_registry(
            make_driver(name="broken", discover_error=DriverError("login failed")),
            make_driver(name="working", discover=[found]),
        )
        write_config()

        result = runner.invoke(main, ["plug", "scan", "--driver", "broken"])
        assert result.exit_code == 0, result.output
        assert "discovery failed: login failed" in result.output

        # Without --driver, both are visited; the failure is reported and the
        # working driver still lists its plug.
        result = runner.invoke(main, ["plug", "scan"])
        assert result.exit_code == 0, result.output
        assert "discovery failed: login failed" in result.output
        assert OTHER_ID in result.output

    def test_scan_named_unknown_driver_exits_1(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        write_config()
        result = runner.invoke(main, ["plug", "scan", "--driver", "nope"])
        assert result.exit_code == 1
        assert "driver 'nope' is not loaded: no such driver" in result.output


class TestAdd:
    def test_add_keeps_a_govee_shaped_id_as_the_key(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        write_config()
        result = runner.invoke(
            main,
            ["plug", "add", "--driver", DRIVER, "--id", PLUG_ID.lower(), "--name", PLUG_NAME],
        )
        assert result.exit_code == 0, result.output
        cfg = load_config()
        assert PLUG_ID in cfg.devices
        entry = cfg.devices[PLUG_ID]
        assert entry.kind == "plug"
        assert entry.driver == DRIVER
        assert entry.name == PLUG_NAME

    def test_add_namespaces_a_third_party_id(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        write_config()
        result = runner.invoke(
            main,
            ["plug", "add", "--driver", DRIVER, "--id", "8006ABCD", "--name", "Desk"],
        )
        assert result.exit_code == 0, result.output
        assert "fake:8006ABCD" in load_config().devices

    def test_add_does_not_double_the_driver_prefix(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        write_config()
        result = runner.invoke(
            main,
            ["plug", "add", "--driver", DRIVER, "--id", "fake:8006ABCD", "--name", "Desk"],
        )
        assert result.exit_code == 0, result.output
        assert "fake:8006ABCD" in load_config().devices
        assert "fake:fake:8006ABCD" not in load_config().devices

    def test_add_stores_model_and_options(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        write_config()
        result = runner.invoke(
            main,
            [
                "plug", "add", "--driver", DRIVER, "--id", "8006ABCD",
                "--name", "Desk", "--model", "HS103",
                "--option", "cloud_device_id=8006ABCD",
                "--option", "region=us",
            ],
        )
        assert result.exit_code == 0, result.output
        entry = load_config().devices["fake:8006ABCD"]
        assert entry.model == "HS103"
        assert entry.driver_options == {
            "cloud_device_id": "8006ABCD",
            "region": "us",
        }

    def test_add_refuses_an_existing_key(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        configured_plug()
        result = runner.invoke(
            main,
            ["plug", "add", "--driver", DRIVER, "--id", PLUG_ID, "--name", "Another"],
        )
        assert result.exit_code == 1
        assert "already exists" in result.output

    def test_add_refuses_a_duplicate_name_case_insensitively(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        configured_plug()
        result = runner.invoke(
            main,
            ["plug", "add", "--driver", DRIVER, "--id", OTHER_ID, "--name", "christmas TREE"],
        )
        assert result.exit_code == 1
        assert "already in use" in result.output

    def test_add_refuses_an_unknown_driver_with_the_registry_reason(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(
            make_driver(),
            failed=[FailedDriver(source="/tmp/bad.py", error="boom", name="bad")],
        )
        write_config()
        result = runner.invoke(
            main, ["plug", "add", "--driver", "bad", "--id", "x", "--name", "Desk"]
        )
        assert result.exit_code == 1
        assert "driver 'bad' is not loaded: boom" in result.output

    def test_add_rejects_a_malformed_option(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        write_config()
        result = runner.invoke(
            main,
            [
                "plug", "add", "--driver", DRIVER, "--id", "8006ABCD",
                "--name", "Desk", "--option", "no-equals-sign",
            ],
        )
        assert result.exit_code == 1
        assert "KEY=VALUE" in result.output


class TestSecret:
    def test_secret_set_prompts_and_never_echoes_the_value(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, install_registry
    ) -> None:
        install_registry(make_driver())
        calls: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            plug_cmd, "set_secret", lambda driver, key, value: calls.append((driver, key, value))
        )
        result = runner.invoke(
            main, ["plug", "secret", "set", DRIVER, "password"], input="hunter2\n"
        )
        assert result.exit_code == 0, result.output
        assert "saved fake.password" in result.output
        assert "hunter2" not in result.output
        assert calls == [(DRIVER, "password", "hunter2")]


class TestInfo:
    def test_info_for_plug_shows_kind_driver_source(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(make_driver())
        configured_plug()
        result = runner.invoke(main, ["info", "--device", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert "Kind: plug" in result.output
        assert "Driver: fake" in result.output
        assert "Driver source: tests:fake" in result.output
        assert "Model: H5083" in result.output
        assert "Capabilities: power" in result.output
        assert "Transport:" not in result.output
        assert "Segments" not in result.output

    def test_info_reports_a_failed_driver(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry(
            failed=[FailedDriver(source="/tmp/bad.py", error="boom", name=DRIVER)]
        )
        configured_plug()
        result = runner.invoke(main, ["info", "--device", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert "Driver source: driver failed to load: boom" in result.output

    def test_info_reports_a_missing_driver(
        self, runner: CliRunner, install_registry
    ) -> None:
        install_registry()
        configured_plug()
        result = runner.invoke(main, ["info", "--device", PLUG_NAME])
        assert result.exit_code == 0, result.output
        assert "Driver source: not loaded" in result.output
