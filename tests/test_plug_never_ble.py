"""A plug id must never enter the light path or the BLE fallback.

Govee plug cloud ids are MAC-shaped (``16:DA:7C:E8:B1:18:F2:9C``), and
``resolve_target``/``resolve_ref`` treat any MAC-shaped string that is not in
the config as an ad-hoc BLE address. That fallback has already sent GATT packets
to real bedroom hardware once. Resolution therefore branches on ``kind`` before
any transport or BLE logic, and these tests pin it with a Govee-shaped id: the
light path raises, the plug path resolves, and no BLE client is ever built.
"""

from __future__ import annotations

import types

import bleak
import pytest

from govee_cli import transport
from govee_cli.commands import _common
from govee_cli.config import DeviceConfig, GoveeConfig
from govee_cli.plugs.service import resolve_plug
from govee_cli.transport import PlugNotLightError
from webui.api import deps
from webui.api.errors import ApiError

PLUG_ID = "16:DA:7C:E8:B1:18:F2:9C"
PLUG_NAME = "Christmas Tree"
PLUG_MESSAGE = f'"{PLUG_NAME}" is a plug; it only supports power.'


def cfg_with_plug() -> GoveeConfig:
    return GoveeConfig(
        devices={
            PLUG_ID: DeviceConfig(
                model="H5083",
                name=PLUG_NAME,
                kind="plug",
                driver="govee",
            )
        }
    )


@pytest.fixture
def ble_client_spy(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    """Count every attempt to construct the BLE client the light path uses.

    ``govee_cli.ble.gatt`` and ``govee_cli.scenes.capture`` both reach
    ``bleak.BleakClient`` through the module, so patching the module attribute
    covers both.
    """
    spy = types.SimpleNamespace(constructed=0)

    class RecordingBleakClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            spy.constructed += 1
            raise AssertionError("BLE client constructed for a plug")

    monkeypatch.setattr(bleak, "BleakClient", RecordingBleakClient)
    return spy


@pytest.mark.parametrize("ref", [PLUG_ID, PLUG_NAME])
def test_govee_shaped_plug_id_never_resolves_to_ble(
    ref: str, ble_client_spy: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = cfg_with_plug()

    # 1. The light transport must refuse it, naming the device.
    with pytest.raises(PlugNotLightError) as exc:
        transport.resolve_target(cfg, ref)
    assert str(exc.value) == PLUG_MESSAGE

    # 2. Kind is the only signal needed; the SKU lookup on its own would say BLE.
    assert transport.transport_for("H5083", kind="plug") == "plug"
    assert transport.transport_for("H5083") == transport.BLE

    # 3. The CLI's light-resolution helper turns that into a ClickException.
    monkeypatch.setattr(_common, "load_config", lambda: cfg)
    with pytest.raises(_common.NotALightError) as click_exc:
        _common.resolve(None, ref)  # type: ignore[arg-type]
    assert click_exc.value.format_message() == PLUG_MESSAGE

    # 4. The sidecar maps it to a 400 with the same message.
    with pytest.raises(ApiError) as api_exc:
        deps.resolve_ref(cfg, ref)
    assert api_exc.value.status == 400
    assert api_exc.value.message == PLUG_MESSAGE

    # 5. The plug path resolves the very same reference.
    target = resolve_plug(cfg, ref)
    assert target is not None
    assert target.device_id == PLUG_ID
    assert target.ref.model == "H5083"

    # 6. Nothing above built a BLE client.
    assert ble_client_spy.constructed == 0


def test_an_unnamed_plug_is_named_by_its_key(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = GoveeConfig(
        devices={
            PLUG_ID: DeviceConfig(model="H5083", kind="plug", driver="govee")
        }
    )
    with pytest.raises(PlugNotLightError) as exc:
        transport.resolve_target(cfg, PLUG_ID)
    assert str(exc.value) == f'"{PLUG_ID}" is a plug; it only supports power.'


def test_the_ad_hoc_ble_fallback_still_works_for_unregistered_refs(
    ble_client_spy: types.SimpleNamespace,
) -> None:
    # The guard must not break the behaviour it exists alongside: an
    # unregistered MAC is still drivable over BLE when nothing claims it.
    assert transport.resolve_target(GoveeConfig(), "AA:BB:CC:DD:EE:FF") == (
        "AA:BB:CC:DD:EE:FF",
        None,
        transport.BLE,
    )
    assert ble_client_spy.constructed == 0


def test_sidecar_refuses_an_unregistered_cloud_id_instead_of_ble() -> None:
    """A deleted plug's id (8 octets) must 404, never become an ad-hoc BLE address."""
    from webui.api.deps import resolve_ref

    with pytest.raises(Exception) as excinfo:
        resolve_ref(GoveeConfig(), "16:DA:7C:E8:B1:18:F2:9C")
    assert getattr(excinfo.value, "status", None) == 404


def test_sidecar_still_accepts_an_ad_hoc_six_octet_mac() -> None:
    from webui.api.deps import resolve_ref

    resolved = resolve_ref(GoveeConfig(), "AA:BB:CC:DD:EE:FF")
    assert resolved.device_cfg is None and resolved.transport == "ble"


def test_cli_refuses_an_unregistered_cloud_id_instead_of_ble() -> None:
    import click

    from govee_cli import transport

    with pytest.raises(click.ClickException, match="not registered"):
        transport.resolve_target(GoveeConfig(), "16:DA:7C:E8:B1:18:F2:9C")
    # A bare 6-octet MAC keeps its ad-hoc BLE fallback.
    assert transport.resolve_target(GoveeConfig(), "AA:BB:CC:DD:EE:FF")[2] == "ble"
