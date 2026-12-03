"""``DeviceConfig.kind`` / ``driver`` / ``driver_options`` and ``plug_drivers``.

The smart-plugs design adds a second kind of device to the registry. A light
entry written before this change must load and re-save byte-identically, so the
new fields may only appear on plugs; a plug must name a driver, skips model
validation (its SKU is not in ``SUPPORTED_DEVICES``), and may use a
driver-namespaced key that is stored case-preserved.
"""

from __future__ import annotations

import json

import pytest

from govee_cli.config import (
    CONFIG_VERSION,
    DeviceConfig,
    GoveeConfig,
    load_config,
    resolve_device_ref,
    save_config,
)
from govee_cli.exceptions import InvalidMACAddress

SHELF = "50:CE:E8:6E:80:C6:50:3F"
BARS = "6D:19:DD:6E:86:46:44:0C"


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    """Point the config at a temp location (conftest redirects too)."""
    p = tmp_path / "config.json"
    monkeypatch.setattr("govee_cli.config._CONFIG_PATH", p)
    return p


def _write_config(path, devices: dict) -> None:
    data = {"version": CONFIG_VERSION, "devices": devices}
    path.write_text(json.dumps(data, indent=2))


def _plug(**overrides) -> dict:
    entry = {
        "model": "HS103",
        "name": "Candle Warmer",
        "kind": "plug",
        "driver": "tplink-cloud",
        "driver_options": {"cloud_device_id": "8006ABCD"},
    }
    entry.update(overrides)
    return entry


class TestDefaults:
    def test_new_device_defaults_to_a_light(self) -> None:
        device = DeviceConfig(model="H6056")

        assert device.kind == "light"
        assert device.driver is None
        assert device.driver_options == {}

    def test_old_entry_without_kind_loads_as_light(self, config_path) -> None:
        _write_config(config_path, {SHELF: {"model": "H6022", "name": "Shelf Lamp"}})

        device = load_config().devices[SHELF]

        assert device.kind == "light"
        assert device.driver is None
        assert device.driver_options == {}


class TestPlugRoundTrip:
    def test_plug_roundtrip(self, config_path) -> None:
        cfg = GoveeConfig()
        cfg.devices["tplink-cloud:8006ABCD"] = DeviceConfig(
            model="HS103",
            name="Candle Warmer",
            kind="plug",
            driver="tplink-cloud",
            driver_options={"cloud_device_id": "8006ABCD"},
        )
        save_config(cfg)

        d = load_config().devices["tplink-cloud:8006ABCD"]

        assert (d.kind, d.driver, d.driver_options) == (
            "plug",
            "tplink-cloud",
            {"cloud_device_id": "8006ABCD"},
        )
        assert (d.model, d.name) == ("HS103", "Candle Warmer")

    def test_plug_serialization_writes_the_three_fields(self, config_path) -> None:
        cfg = GoveeConfig(devices={
            "tplink-cloud:8006ABCD": DeviceConfig(
                model="HS103",
                kind="plug",
                driver="tplink-cloud",
                driver_options={"cloud_device_id": "8006ABCD"},
            ),
        })
        save_config(cfg)

        entry = json.loads(config_path.read_text())["devices"]["tplink-cloud:8006ABCD"]

        assert entry["kind"] == "plug"
        assert entry["driver"] == "tplink-cloud"
        assert entry["driver_options"] == {"cloud_device_id": "8006ABCD"}

    def test_plug_drivers_roundtrip(self, config_path) -> None:
        cfg = GoveeConfig(plug_drivers={
            "tplink-cloud": {"timeout_s": 5, "region": "eu"},
        })
        save_config(cfg)

        assert load_config().plug_drivers == {
            "tplink-cloud": {"timeout_s": 5, "region": "eu"},
        }

    def test_absent_plug_drivers_omitted_from_disk(self, config_path) -> None:
        save_config(GoveeConfig())

        data = json.loads(config_path.read_text())

        assert "plug_drivers" not in data
        assert load_config().plug_drivers == {}


class TestValidation:
    def test_plug_skips_model_validation(self, config_path) -> None:
        # Neither SKU is in SUPPORTED_DEVICES; a plug must still load.
        _write_config(config_path, {
            "tplink-cloud:8006ABCD": _plug(model="HS103"),
            "tplink-cloud:8006ABCE": _plug(model="H5083"),
        })

        cfg = load_config()

        assert cfg.devices["tplink-cloud:8006ABCD"].model == "HS103"
        assert cfg.devices["tplink-cloud:8006ABCE"].model == "H5083"

    # A bad plug entry must cost that entry, never every command: load_config
    # runs on every invocation, including the 06:30 wake-ramp.
    @pytest.mark.parametrize(
        ("key", "entry", "why"),
        [
            ("tplink-cloud:8006ABCD", _plug(driver=None), "has no driver"),
            ("tplink_cloud:8006ABCD", _plug(), "tplink_cloud:8006ABCD"),
            ("tplink-cloud:8006ABCE", {**_plug(), "kind": "Plug"}, "unknown kind"),
        ],
    )
    def test_bad_plug_entry_is_skipped_lights_still_load_and_save_keeps_it(
        self, config_path, capsys, key, entry, why
    ) -> None:
        light = "6D:19:DD:6E:86:46:44:0C"
        _write_config(config_path, {light: {"model": "H6056", "name": "Light Bars"}, key: entry})

        cfg = load_config()

        assert light in cfg.devices
        assert key not in cfg.devices
        assert why in capsys.readouterr().err
        save_config(cfg)
        saved = json.loads(config_path.read_text())["devices"]
        assert saved[key] == entry

    def test_plug_may_use_a_govee_cloud_id_as_its_key(self, config_path) -> None:
        govee_plug = "16:DA:7C:E8:B1:18:F2:9C"
        _write_config(config_path, {govee_plug: _plug(model="H5083", driver="govee")})

        cfg = load_config()

        device = cfg.devices[govee_plug]
        assert device.kind == "plug"
        assert device.driver == "govee"

    def test_light_key_is_not_validated_on_load(self, config_path) -> None:
        # Unchanged from main: an odd light key must not make every command fail.
        _write_config(config_path, {"not-a-device": {"model": "H6056"}})

        assert load_config().devices["NOT-A-DEVICE"].kind == "light"


class TestKeyCase:
    def test_non_govee_key_case_preserved_and_found_case_insensitively(
        self, config_path
    ) -> None:
        cfg = GoveeConfig(devices={
            "tplink-cloud:8006abCD": DeviceConfig(
                model="HS103",
                name="Candle Warmer",
                kind="plug",
                driver="tplink-cloud",
            ),
        })
        save_config(cfg)

        loaded = load_config()
        assert "tplink-cloud:8006abCD" in loaded.devices
        assert "TPLINK-CLOUD:8006ABCD" not in loaded.devices

        key, device = resolve_device_ref(loaded, "TPLINK-CLOUD:8006ABCD")
        assert key == "tplink-cloud:8006abCD"
        assert device.kind == "plug"

    def test_resolve_device_ref_returns_stored_key_exactly(self, config_path) -> None:
        cfg = GoveeConfig(devices={
            "TpLink-Cloud:8006abCD": DeviceConfig(
                model="HS103",
                kind="plug",
                driver="tplink-cloud",
            ),
        })
        save_config(cfg)

        loaded = load_config()
        key, _ = resolve_device_ref(loaded, "tplink-cloud:8006abcd")

        assert key == "TpLink-Cloud:8006abCD"

    def test_light_mac_resolution_is_unchanged(self, config_path) -> None:
        cfg = GoveeConfig(devices={BARS: DeviceConfig(model="H6056", name="Bars")})
        save_config(cfg)

        key, device = resolve_device_ref(load_config(), BARS.lower())

        assert key == BARS
        assert device.name == "Bars"


class TestLightEntriesUnchanged:
    def test_light_serialization_omits_new_fields(self, config_path) -> None:
        cfg = GoveeConfig(devices={
            BARS: DeviceConfig(model="H6056", name="Bars"),
            SHELF: DeviceConfig(model="H6022", name="Shelf Lamp"),
        })
        save_config(cfg)

        devices = json.loads(config_path.read_text())["devices"]

        for entry in devices.values():
            assert "kind" not in entry
            assert "driver" not in entry
            assert "driver_options" not in entry

    def test_light_entry_bytes_unchanged_by_roundtrip(self, config_path) -> None:
        """A real-shaped config saved by the old code re-saves byte-identically."""
        cfg = GoveeConfig(
            default_mac=BARS,
            devices={
                BARS: DeviceConfig(model="H6056", name="Light Bars"),
                SHELF: DeviceConfig(
                    model="H6022",
                    name="Shelf Lamp",
                    static_mac="50:CE:E8:6E:80:C6:50:3F",
                ),
            },
            groups={"bedroom": [BARS, SHELF]},
        )
        save_config(cfg)
        before = config_path.read_text()

        save_config(load_config())
        after = config_path.read_text()

        assert after == before


def test_save_refuses_a_driverless_plug(config_path) -> None:
    """A file load_config would refuse must never be written."""
    from govee_cli.config import DeviceConfig, GoveeConfig, save_config

    cfg = GoveeConfig()
    cfg.devices["tplink-cloud:X"] = DeviceConfig(model="HS103", kind="plug", driver=None)
    with pytest.raises(ValueError, match="has no driver"):
        save_config(cfg)


def test_cli_light_command_survives_a_broken_plug_entry(config_path) -> None:
    """The post-deploy check (and wake-ramp's device) keeps working."""
    from click.testing import CliRunner

    from govee_cli.cli import main

    _write_config(
        config_path,
        {
            "6D:19:DD:6E:86:46:44:0C": {"model": "H6056", "name": "Light Bars"},
            "tplink-cloud:X": _plug(driver=None),
        },
    )
    result = CliRunner().invoke(main, ["info", "--device", "Light Bars"])
    # info goes on to a live cloud read (no API key here); what matters is that
    # config loaded and the light resolved instead of a ValueError on load.
    assert not isinstance(result.exception, ValueError), result.exception
    assert "Device: Light Bars" in result.output
