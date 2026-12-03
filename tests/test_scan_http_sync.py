"""``scan-http`` is read-only unless asked, and its sync merges, never replaces.

Two separate hazards, both about the local registry being real state:

* A bare ``scan-http`` used to write ``config.json``. A discovery command that
  rewrites state on the strength of a network round-trip is a surprise, so the
  default is now a read-only listing and ``--sync`` is explicit.
* ``--sync`` used to build a fresh ``DeviceConfig(model=..., name=...)`` per
  device, silently discarding everything else the registry had learned — the
  H6022's segment calibration above all. Sync now merges into the existing
  entry and touches only the two fields the cloud actually owns.

The cloud client is faked at the name ``scan_http`` imports, so no test here
reaches the network.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from govee_cli import config as config_mod
from govee_cli.cli import main
from govee_cli.commands.scan_http import merge_cloud_device
from govee_cli.config import (
    DeviceConfig,
    GoveeConfig,
    SegmentCalibration,
    load_config,
    save_config,
)
from govee_cli.http_v2 import Capability, V2Device

# Shelf Lamp, the H6022 whose calibration the old sync used to erase.
SHELF = "50:CE:E8:6E:80:C6:50:3F"
STATIC_MAC = "AA:BB:CC:DD:EE:FF"

CALIBRATION = SegmentCalibration(
    boundaries=[0, 66, 132],
    permutation=[0, 1, 2],
    calibrated_at="2026-12-02T00:00:00+00:00",
)


def _device(sku: str = "H6022", name: str | None = "Shelf Lamp") -> V2Device:
    return V2Device(
        sku=sku,
        device_id=SHELF,
        name=name,
        type="devices.types.light",
        capabilities=[
            Capability(type="devices.capabilities.on_off", instance="powerSwitch"),
            Capability(type="devices.capabilities.range", instance="brightness"),
        ],
    )


class _FakeV2:
    def __init__(self, devices: list[V2Device]) -> None:
        self._devices = devices

    def get_devices(self) -> list[V2Device]:
        return self._devices


# The Govee plug settled on real hardware 2026-12-02: an H5083 socket.
SOCKET_ID = "16:DA:7C:E8:B1:18:F2:9C"


def _socket(name: str | None = "Christmas Tree") -> V2Device:
    return V2Device(
        sku="H5083",
        device_id=SOCKET_ID,
        name=name,
        type="devices.types.socket",
        capabilities=[
            Capability(type="devices.capabilities.on_off", instance="powerSwitch"),
        ],
    )


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> list[V2Device]:
    """Fake the v2 client scan_http constructs; returns the device list so a
    test can name a device differently from the one on disk."""
    devices = [_device()]
    monkeypatch.setattr(
        "govee_cli.commands.scan_http.GoveeHTTPv2",
        lambda *a, **kw: _FakeV2(devices),
    )
    return devices


@pytest.fixture
def seeded_config() -> str:
    """Write a registry entry with local-only fields set, return its bytes."""
    save_config(
        GoveeConfig(
            devices={
                SHELF: DeviceConfig(
                    model="H6022",
                    name="Shelf Lamp",
                    static_mac=STATIC_MAC,
                    segment_calibration=CALIBRATION,
                )
            }
        )
    )
    return config_mod._CONFIG_PATH.read_bytes().decode()


class TestReadOnlyByDefault:
    def test_default_invocation_lists_without_writing(
        self, cloud: list[V2Device], seeded_config: str
    ) -> None:
        before = config_mod._CONFIG_PATH.read_bytes()

        result = CliRunner().invoke(main, ["scan-http"])

        assert result.exit_code == 0, result.output
        assert config_mod._CONFIG_PATH.read_bytes() == before
        # It still has to do the job it exists for.
        assert SHELF in result.output
        assert "H6022" in result.output

    def test_default_invocation_does_not_print_synced(
        self, cloud: list[V2Device]
    ) -> None:
        result = CliRunner().invoke(main, ["scan-http"])

        assert result.exit_code == 0, result.output
        assert "Synced" not in result.output

    def test_default_invocation_creates_no_config_file(
        self, cloud: list[V2Device]
    ) -> None:
        assert not config_mod._CONFIG_PATH.exists()

        result = CliRunner().invoke(main, ["scan-http"])

        assert result.exit_code == 0, result.output
        assert not config_mod._CONFIG_PATH.exists()

    def test_explicit_no_sync_is_also_read_only(
        self, cloud: list[V2Device], seeded_config: str
    ) -> None:
        before = config_mod._CONFIG_PATH.read_bytes()

        result = CliRunner().invoke(main, ["scan-http", "--no-sync"])

        assert result.exit_code == 0, result.output
        assert config_mod._CONFIG_PATH.read_bytes() == before
        assert "Synced" not in result.output


class TestSyncWrites:
    def test_sync_registers_a_new_device(self, cloud: list[V2Device]) -> None:
        result = CliRunner().invoke(main, ["scan-http", "--sync"])

        assert result.exit_code == 0, result.output
        assert "Synced 1 device(s) to config." in result.output
        device = load_config().devices[SHELF]
        assert device.model == "H6022"
        assert device.name == "Shelf Lamp"

    def test_sync_updates_cloud_name(self, cloud: list[V2Device], seeded_config: str) -> None:
        cloud[0].name = "Shelf Lamp 2"

        result = CliRunner().invoke(main, ["scan-http", "--sync"])

        assert result.exit_code == 0, result.output
        assert load_config().devices[SHELF].name == "Shelf Lamp 2"

    def test_sync_leaves_unsupported_models_unregistered(
        self, cloud: list[V2Device]
    ) -> None:
        cloud.append(_device(sku="H9999", name="Mystery"))

        result = CliRunner().invoke(main, ["scan-http", "--sync"])

        assert result.exit_code == 0, result.output
        devices = load_config().devices
        assert SHELF in devices
        assert "H9999" in result.output


class TestSockets:
    """Plugs are not lights: scan-http points at `plug scan` and registers none."""

    def test_scan_prints_the_plug_hint_and_not_unsupported(
        self, cloud: list[V2Device]
    ) -> None:
        cloud.append(_socket())

        result = CliRunner().invoke(main, ["scan-http"])

        assert result.exit_code == 0, result.output
        assert "plug — register with: govee-cli plug scan --sync" in result.output
        assert SOCKET_ID in result.output
        assert "unsupported model" not in result.output

    def test_sync_never_registers_a_socket(self, cloud: list[V2Device]) -> None:
        cloud.append(_socket())

        result = CliRunner().invoke(main, ["scan-http", "--sync"])

        assert result.exit_code == 0, result.output
        devices = load_config().devices
        assert SOCKET_ID not in devices
        assert SHELF in devices
        assert "Synced 1 device(s) to config." in result.output

    def test_socket_is_not_reported_as_a_skipped_model(
        self, cloud: list[V2Device]
    ) -> None:
        cloud.append(_socket())

        result = CliRunner().invoke(main, ["scan-http", "--sync"])

        assert result.exit_code == 0, result.output
        assert "Skipped unsupported model(s)" not in result.output


class TestSyncMergePreservesLocalState:
    """The regression that motivated this task: sync used to erase calibration."""

    def test_sync_preserves_calibration_static_mac_and_untouched_fields(
        self, cloud: list[V2Device], seeded_config: str
    ) -> None:
        cloud[0].name = "Shelf Lamp 2"

        result = CliRunner().invoke(main, ["scan-http", "--sync"])

        assert result.exit_code == 0, result.output
        device = load_config().devices[SHELF]
        assert device.name == "Shelf Lamp 2"       # cloud owns this
        assert device.model == "H6022"             # cloud owns this
        assert device.segment_calibration == CALIBRATION  # local truth, kept
        assert device.static_mac == STATIC_MAC            # local truth, kept

    def test_sync_keeps_local_name_when_cloud_has_none(
        self, cloud: list[V2Device], seeded_config: str
    ) -> None:
        cloud[0].name = None

        result = CliRunner().invoke(main, ["scan-http", "--sync"])

        assert result.exit_code == 0, result.output
        assert load_config().devices[SHELF].name == "Shelf Lamp"


class TestMergeCloudDevice:
    """Unit-level: the merge rule, without a config file or a CLI in the way."""

    def test_preserves_every_other_field(self) -> None:
        existing = DeviceConfig(
            model="H6022",
            name="Shelf Lamp",
            segment_calibration=CALIBRATION,
            static_mac=STATIC_MAC,
        )

        merged = merge_cloud_device(existing, "H6022", "Shelf Lamp 2")

        assert merged.name == "Shelf Lamp 2"
        assert merged.model == "H6022"
        assert merged.segment_calibration == CALIBRATION
        assert merged.static_mac == STATIC_MAC

    def test_preserves_plug_kind_and_driver_fields(self) -> None:
        existing = DeviceConfig(
            model="H5083",
            name="Christmas Tree",
            kind="plug",
            driver="govee",
            driver_options={"cloud_device_id": "16:DA:7C:E8:B1:18:F2:9C"},
        )

        merged = merge_cloud_device(existing, "H5083", "Christmas Tree")

        assert merged.kind == "plug"
        assert merged.driver == "govee"
        assert merged.driver_options == {"cloud_device_id": "16:DA:7C:E8:B1:18:F2:9C"}

    def test_keeps_local_name_when_cloud_has_none(self) -> None:
        existing = DeviceConfig(model="H6004", name="Hall")

        assert merge_cloud_device(existing, "H6004", None).name == "Hall"

    def test_keeps_local_name_when_cloud_name_is_blank(self) -> None:
        existing = DeviceConfig(model="H6004", name="Hall")

        assert merge_cloud_device(existing, "H6004", "   ").name == "Hall"

    def test_new_device_gets_uppercased_model(self) -> None:
        merged = merge_cloud_device(None, "h6004", "Hall Lamp")

        assert merged.model == "H6004"
        assert merged.name == "Hall Lamp"
        assert merged.segment_calibration is None
        assert merged.static_mac is None

    def test_new_device_without_cloud_name_has_no_name(self) -> None:
        merged = merge_cloud_device(None, "H6004", None)

        assert merged.model == "H6004"
        assert merged.name is None

    def test_does_not_mutate_the_existing_entry(self) -> None:
        existing = DeviceConfig(model="H6022", name="Shelf Lamp")

        merged = merge_cloud_device(existing, "H6022", "Shelf Lamp 2")

        assert existing.name == "Shelf Lamp"
        assert merged is not existing
