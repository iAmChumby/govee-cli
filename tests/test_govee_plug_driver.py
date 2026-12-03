"""The ``govee`` plug driver: Govee sockets over cloud v2.

Settled on real hardware 2026-12-02: the plug is an H5083, cloud id
``16:DA:7C:E8:B1:18:F2:9C``, cloud ``type`` ``devices.types.socket``, and its
only capability is ``powerSwitch`` under ``devices.capabilities.on_off``.
``/device/state`` reports ``powerSwitch`` as ``0``/``1`` and that readback
matches the relay in both directions.

What carries weight here:

- The driver wraps :class:`GoveeHTTPv2` rather than opening its own network
  path, so the request meter (hooked inside ``GoveeHTTPv2._request``) counts
  every request for free. The client is built lazily, so constructing the
  driver touches neither the network nor the API key.
- ``powerSwitch`` maps to a bool only for the real wire values. ``""``, a
  missing key or an unexpected shape is ``on=None`` — unknown, never ``off``.
- Discovery is by cloud ``type``, not by SKU: a device is a plug because Govee
  says it is a socket, and its id is the upper-cased cloud id the config uses.
- ``merge_discovered`` merges into the existing entry. A plug renamed in the
  Govee app and rescanned keeps its driver, its options and every other local
  field — and never produces a second entry.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from govee_cli.config import DeviceConfig, GoveeConfig
from govee_cli.http_v2 import Capability, GoveeV2Error, V2Device
from govee_cli.plugs import drivers as drivers_pkg  # noqa: F401  (package must exist)
from govee_cli.plugs.driver import (
    DiscoveredPlug,
    DriverContext,
    DriverError,
    PlugRef,
    PlugState,
)
from govee_cli.plugs.drivers import govee as govee_mod
from govee_cli.plugs.drivers.govee import SOCKET_TYPE, GoveePlugDriver
from govee_cli.plugs.service import merge_discovered

CLOUD_ID = "16:DA:7C:E8:B1:18:F2:9C"
PLUG_NAME = "Christmas Tree"

REF = PlugRef(device_id=CLOUD_ID, name=PLUG_NAME, model="H5083", options={})


class FakeSecrets:
    """The read-only view a driver gets; this driver needs no secret itself."""

    def get(self, key: str) -> str | None:
        return None


def make_ctx(tmp_path: Path) -> DriverContext:
    return DriverContext(
        options={},
        secrets=FakeSecrets(),  # type: ignore[arg-type]
        state_dir=tmp_path,
        log=logging.getLogger("test.govee"),
    )


def socket_device(
    *,
    device_id: str = CLOUD_ID,
    name: str | None = PLUG_NAME,
    sku: str = "H5083",
) -> V2Device:
    return V2Device(
        sku=sku,
        device_id=device_id,
        name=name,
        type=SOCKET_TYPE,
        capabilities=[Capability(type="devices.capabilities.on_off", instance="powerSwitch")],
    )


def light_device() -> V2Device:
    return V2Device(
        sku="H6022",
        device_id="50:CE:E8:6E:80:C6:50:3F",
        name="Shelf Lamp",
        type="devices.types.light",
        capabilities=[Capability(type="devices.capabilities.on_off", instance="powerSwitch")],
    )


@pytest.fixture
def v2() -> Mock:
    fake = Mock()
    fake.get_devices.return_value = [socket_device(), light_device()]
    fake.get_state.return_value = {"online": True, "powerSwitch": 1}
    return fake


@pytest.fixture
def drv(monkeypatch: pytest.MonkeyPatch, v2: Mock, tmp_path: Path) -> GoveePlugDriver:
    monkeypatch.setattr(govee_mod, "GoveeHTTPv2", lambda *a, **kw: v2)
    return GoveePlugDriver(make_ctx(tmp_path))


# --------------------------------------------------------------------------
# commands use the existing v2 client, by model and cloud id
# --------------------------------------------------------------------------


def test_turn_on_sends_power_switch_1(drv: GoveePlugDriver, v2: Mock) -> None:
    drv.turn_on(REF)

    v2.turn_on.assert_called_once_with("H5083", CLOUD_ID)


def test_turn_off_sends_power_switch_0(drv: GoveePlugDriver, v2: Mock) -> None:
    drv.turn_off(REF)

    v2.turn_off.assert_called_once_with("H5083", CLOUD_ID)


def test_turn_off_failure_becomes_driver_error(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.turn_off.side_effect = GoveeV2Error("429 from Govee cloud")

    with pytest.raises(DriverError) as excinfo:
        drv.turn_off(REF)

    assert "429 from Govee cloud" in str(excinfo.value)


# --------------------------------------------------------------------------
# state: the wire values map to bools, anything else is unknown
# --------------------------------------------------------------------------


def test_state_maps_power_switch_off(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_state.return_value = {"online": True, "powerSwitch": 0}

    assert drv.get_state(REF) == PlugState(on=False, online=True)


def test_state_maps_power_switch_on(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_state.return_value = {"online": True, "powerSwitch": 1}

    assert drv.get_state(REF) == PlugState(on=True, online=True)


def test_state_reads_the_refs_model_and_id(drv: GoveePlugDriver, v2: Mock) -> None:
    drv.get_state(REF)

    v2.get_state.assert_called_once_with("H5083", CLOUD_ID)


def test_empty_power_switch_is_unknown(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_state.return_value = {"online": True, "powerSwitch": ""}

    state = drv.get_state(REF)

    assert state.on is None
    assert state.online is True
    assert state.detail


def test_missing_power_switch_is_unknown(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_state.return_value = {"online": True}

    assert drv.get_state(REF).on is None


def test_unexpected_power_switch_is_unknown(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_state.return_value = {"online": True, "powerSwitch": "on"}

    assert drv.get_state(REF).on is None


def test_missing_online_is_no_opinion(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_state.return_value = {"powerSwitch": 1}

    assert drv.get_state(REF).online is None


def test_unknown_online_shape_is_no_opinion(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_state.return_value = {"online": 1, "powerSwitch": 1}

    assert drv.get_state(REF).online is None


def test_state_failure_becomes_driver_error(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_state.side_effect = GoveeV2Error("cloud unreachable")

    with pytest.raises(DriverError) as excinfo:
        drv.get_state(REF)

    assert "cloud unreachable" in str(excinfo.value)


# --------------------------------------------------------------------------
# discovery: cloud type decides, not the SKU
# --------------------------------------------------------------------------


def test_discover_returns_only_sockets(drv: GoveePlugDriver) -> None:
    assert [plug.model for plug in drv.discover()] == ["H5083"]


def test_discover_reports_the_config_key_and_name(drv: GoveePlugDriver) -> None:
    (plug,) = drv.discover()

    assert plug.device_id == CLOUD_ID
    assert plug.name == PLUG_NAME
    assert plug.model == "H5083"
    assert plug.options == {}


def test_discover_upper_cases_the_cloud_id(
    monkeypatch: pytest.MonkeyPatch, v2: Mock, tmp_path: Path
) -> None:
    v2.get_devices.return_value = [
        socket_device(device_id="16:da:7c:e8:b1:18:f2:9c", sku="h5083")
    ]
    monkeypatch.setattr(govee_mod, "GoveeHTTPv2", lambda *a, **kw: v2)
    drv = GoveePlugDriver(make_ctx(tmp_path))

    (plug,) = drv.discover()

    assert plug.device_id == CLOUD_ID
    assert plug.model == "H5083"


def test_discover_blank_name_is_none(
    monkeypatch: pytest.MonkeyPatch, v2: Mock, tmp_path: Path
) -> None:
    v2.get_devices.return_value = [socket_device(name="   ")]
    monkeypatch.setattr(govee_mod, "GoveeHTTPv2", lambda *a, **kw: v2)
    drv = GoveePlugDriver(make_ctx(tmp_path))

    assert drv.discover()[0].name is None


def test_discover_failure_becomes_driver_error(drv: GoveePlugDriver, v2: Mock) -> None:
    v2.get_devices.side_effect = GoveeV2Error("no API key")

    with pytest.raises(DriverError) as excinfo:
        drv.discover()

    assert "no API key" in str(excinfo.value)


def test_socket_type_is_the_cloud_socket_type() -> None:
    assert SOCKET_TYPE == "devices.types.socket"


# --------------------------------------------------------------------------
# the client is lazy: constructing a driver touches nothing
# --------------------------------------------------------------------------


def test_construction_does_not_construct_the_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def explode(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the client must not be constructed by __init__")

    monkeypatch.setattr(govee_mod, "GoveeHTTPv2", explode)

    GoveePlugDriver(make_ctx(tmp_path))  # no raise


def test_client_is_constructed_once_and_reused(
    monkeypatch: pytest.MonkeyPatch, v2: Mock, tmp_path: Path
) -> None:
    calls: list[int] = []

    def factory(*args: Any, **kwargs: Any) -> Mock:
        calls.append(1)
        return v2

    monkeypatch.setattr(govee_mod, "GoveeHTTPv2", factory)
    drv = GoveePlugDriver(make_ctx(tmp_path))

    drv.get_state(REF)
    drv.get_state(REF)

    assert len(calls) == 1


# --------------------------------------------------------------------------
# merge_discovered: new entries become plugs, existing ones are merged
# --------------------------------------------------------------------------


def test_new_entry_is_a_plug() -> None:
    cfg = GoveeConfig()

    assert merge_discovered(cfg, DiscoveredPlug(CLOUD_ID, PLUG_NAME, "H5083", {}), "govee") is True

    device = cfg.devices[CLOUD_ID]
    assert device.kind == "plug"
    assert device.driver == "govee"
    assert device.model == "H5083"
    assert device.name == PLUG_NAME


def test_rescan_after_rename_updates_name_keeps_options() -> None:
    cfg = GoveeConfig()
    merge_discovered(cfg, DiscoveredPlug(CLOUD_ID, "Tree", "H5083", {}), "govee")
    cfg.devices[CLOUD_ID].driver_options["x"] = 1

    changed = merge_discovered(
        cfg, DiscoveredPlug(CLOUD_ID, "Xmas Tree", "H5083", {}), "govee"
    )

    assert changed is True
    device = cfg.devices[CLOUD_ID]
    assert (device.name, device.driver_options, len(cfg.devices)) == (
        "Xmas Tree",
        {"x": 1},
        1,
    )
    assert device.kind == "plug"
    assert device.driver == "govee"


def test_unchanged_rescan_is_not_a_change() -> None:
    cfg = GoveeConfig()
    found = DiscoveredPlug(CLOUD_ID, PLUG_NAME, "H5083", {})
    merge_discovered(cfg, found, "govee")

    assert merge_discovered(cfg, found, "govee") is False


def test_blank_name_keeps_the_local_name() -> None:
    cfg = GoveeConfig()
    merge_discovered(cfg, DiscoveredPlug(CLOUD_ID, PLUG_NAME, "H5083", {}), "govee")

    changed = merge_discovered(cfg, DiscoveredPlug(CLOUD_ID, "   ", "H5083", {}), "govee")

    assert changed is False
    assert cfg.devices[CLOUD_ID].name == PLUG_NAME


def test_model_change_updates_in_place() -> None:
    cfg = GoveeConfig()
    merge_discovered(cfg, DiscoveredPlug(CLOUD_ID, PLUG_NAME, "H5083", {}), "govee")

    changed = merge_discovered(cfg, DiscoveredPlug(CLOUD_ID, PLUG_NAME, "H5084", {}), "govee")

    assert changed is True
    assert cfg.devices[CLOUD_ID].model == "H5084"


def test_existing_light_is_refused_and_untouched() -> None:
    light = DeviceConfig(model="H6004", name="Hall Lamp")
    cfg = GoveeConfig(devices={CLOUD_ID: light})

    changed = merge_discovered(cfg, DiscoveredPlug(CLOUD_ID, "Tree", "H5083", {}), "govee")

    assert changed is False
    assert cfg.devices[CLOUD_ID] is light
    assert cfg.devices[CLOUD_ID].kind == "light"
    assert cfg.devices[CLOUD_ID].name == "Hall Lamp"
    assert cfg.devices[CLOUD_ID].model == "H6004"


def test_new_entry_gets_a_copy_of_the_options() -> None:
    options = {"cloud_device_id": CLOUD_ID}
    cfg = GoveeConfig()

    merge_discovered(cfg, DiscoveredPlug(CLOUD_ID, PLUG_NAME, "H5083", options), "govee")
    options["mutated"] = True

    assert cfg.devices[CLOUD_ID].driver_options == {"cloud_device_id": CLOUD_ID}
