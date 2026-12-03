"""Room scenes with smart plugs: capture, plan, restore, authored entries.

A plug is not a light. Its state comes from a driver and can be unreadable, its
only command is power, and a Govee plug id is MAC-shaped — so a room path that
hands a stored id to ``resolve_ref``/``resolve_target`` either 400s or, worse,
falls through to the BLE address fallback. Every test here pins the branch on
``kind`` *before* any light resolution.

The honesty rule is the same one the ledger enforces: an unreadable plug is
``unknown`` / ``power=None``, never ``off``. A plug captured unknown is skipped
on restore with a stated reason and nothing is sent for it.
"""

from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("GOVEE_WEBUI_MOCK", "1")
os.environ.setdefault("GOVEE_WEBUI_MOCK_LATENCY", "0-0")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from govee_cli import config as config_mod  # noqa: E402
from govee_cli import room_scenes  # noqa: E402
from govee_cli.commands import plug as plug_cmd  # noqa: E402
from govee_cli.config import DeviceConfig, GoveeConfig  # noqa: E402
from govee_cli.plugs.driver import PlugState  # noqa: E402
from govee_cli.plugs.registry import DriverRegistry, LoadedDriver  # noqa: E402
from govee_cli.plugs.service import PowerResult  # noqa: E402
from govee_cli.room_restore import RestoreClients, restore_scene  # noqa: E402
from govee_cli.room_scenes import CapturedDevice, RoomScene  # noqa: E402
from webui.api.deps import Settings, TTLCache, WriteEcho  # noqa: E402
from webui.api.errors import install_error_handlers  # noqa: E402
from webui.api.mock import MOCK_DEVICES, MockV2  # noqa: E402
from webui.api.mock import install as install_mock  # noqa: E402
from webui.api.mock import uninstall as uninstall_mock  # noqa: E402
from webui.api.routers import rooms  # noqa: E402

PLUG_ID = "tplink-cloud:8006ABCD"
PLUG_NAME = "Candle Warmer"
PLUG_MODEL = "HS103"
LAMP = "50:CE:E8:6E:80:C6:50:3F"
DRIVER = "fake"


# --------------------------------------------------------------------- fixtures


@pytest.fixture
def scene_paths(tmp_path, monkeypatch):
    path = tmp_path / "room-scenes.json"
    lock_path = tmp_path / "room-scenes.json.lock"
    monkeypatch.setattr(room_scenes, "ROOM_SCENES_PATH", path)
    monkeypatch.setattr(room_scenes, "ROOM_SCENES_LOCK_PATH", lock_path)
    return path, lock_path


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A standalone rooms app over the mock sidecar, as tests/test_rooms_api.py."""
    monkeypatch.setattr(room_scenes, "ROOM_SCENES_PATH", tmp_path / "room-scenes.json")
    monkeypatch.setattr(
        room_scenes, "ROOM_SCENES_LOCK_PATH", tmp_path / "room-scenes.json.lock"
    )
    install_mock()
    app = FastAPI()
    app.state.settings = Settings(mock=True, scheduler_enabled=False, port=6057)
    app.state.state_cache = TTLCache()
    app.state.write_echo = WriteEcho()
    app.state.mock_client = MockV2()
    app.state.v2_client = None
    app.include_router(rooms.router, prefix="/api/v1")
    install_error_handlers(app)
    with TestClient(app) as test_client:
        yield test_client
    uninstall_mock()


def _add_plug() -> None:
    """Register a plug beside the mock's three lights (mock install is running)."""
    cfg = config_mod.load_config()
    cfg.devices[PLUG_ID] = DeviceConfig(
        model=PLUG_MODEL, name=PLUG_NAME, kind="plug", driver=DRIVER
    )
    config_mod.save_config(cfg)


def make_driver(*, on: bool | None = True, state_error: Exception | None = None) -> type:
    """A real driver class, constructed through the production registry path."""

    class _Driver:
        api_version = 1
        name = DRIVER
        calls: list[tuple[str, str]] = []
        state_calls = 0

        def __init__(self, ctx) -> None:
            self.ctx = ctx

        def turn_on(self, plug) -> None:
            type(self).calls.append(("on", plug.device_id))

        def turn_off(self, plug) -> None:
            type(self).calls.append(("off", plug.device_id))

        def get_state(self, plug) -> PlugState:
            type(self).state_calls += 1
            if state_error is not None:
                raise state_error
            return PlugState(on=on)

    return _Driver


@pytest.fixture
def install_driver(monkeypatch):
    def _install(driver: type) -> DriverRegistry:
        registry = DriverRegistry(
            loaded={
                DRIVER: LoadedDriver(name=DRIVER, cls=driver, source=f"tests:{DRIVER}")
            }
        )
        monkeypatch.setattr(plug_cmd, "get_registry", lambda: registry)
        return registry

    return _install


# --------------------------------------------------------------------- helpers


def _plug_device(
    mode: str = "basic", power: bool | None = True, brightness: int | None = None
) -> CapturedDevice:
    return CapturedDevice(
        device_id=PLUG_ID,
        model=PLUG_MODEL,
        power=power,
        brightness=brightness,
        color=None,
        color_temp_k=None,
        mode=mode,
        label=None,
        payload=None,
        kind="plug",
    )


def _plug_cfg() -> GoveeConfig:
    return GoveeConfig(
        devices={
            PLUG_ID: DeviceConfig(
                model=PLUG_MODEL, name=PLUG_NAME, kind="plug", driver=DRIVER
            )
        }
    )


class FakePlugService:
    def __init__(self, ok: bool = True, error: str | None = None) -> None:
        self.calls: list[str] = []
        self.sources: list[str] = []
        self.ok = ok
        self.error = error

    def power(self, target, on: bool, *, source: str) -> PowerResult:
        self.calls.append("on" if on else "off")
        self.sources.append(source)
        return PowerResult(
            ok=self.ok,
            state=PlugState(on=on if self.ok else None),
            error=self.error,
        )


class FakeV2:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def turn_on(self, sku, did) -> None:
        self.calls.append("turn_on")

    def turn_off(self, sku, did) -> None:
        self.calls.append("turn_off")


# ------------------------------------------------------------- old files / storage


OLD_SCENE = {
    "version": 1,
    "scenes": {
        "sleep mode": {
            "created_at": "2026-01-01T00:00:00+00:00",
            "source": "captured",
            "devices": [
                {
                    "device_id": LAMP,
                    "model": "H6022",
                    "power": True,
                    "brightness": 30,
                    "color": [1, 2, 3],
                    "color_temp_k": None,
                    "mode": "basic",
                    "label": None,
                    "payload": {"color_rgb": [1, 2, 3]},
                }
            ],
        }
    },
}


def test_old_scene_file_loads_unchanged(scene_paths):
    path, _ = scene_paths
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(OLD_SCENE))

    scene = room_scenes.read_scene("sleep mode")
    assert scene is not None
    device = scene.devices[0]
    assert device.kind == "light"
    assert device.brightness == 30
    assert isinstance(device.brightness, int)
    assert device.power is True

    # Round-trip: a light row re-saves byte-identically, with no new "kind" key.
    room_scenes.save_scene("sleep mode", scene.devices)
    raw = json.loads(path.read_text())
    assert (
        raw["scenes"]["sleep mode"]["devices"][0]
        == OLD_SCENE["scenes"]["sleep mode"]["devices"][0]
    )


def test_plug_scene_round_trips_with_kind_and_null_power(scene_paths):
    path, _ = scene_paths
    room_scenes.save_scene("Plug Scene", [_plug_device("unknown", None)])

    raw = json.loads(path.read_text())
    stored = raw["scenes"]["Plug Scene"]["devices"][0]
    assert stored["kind"] == "plug"
    assert stored["power"] is None
    assert stored["brightness"] is None

    scene = room_scenes.read_scene("Plug Scene")
    device = scene.devices[0]
    assert (device.kind, device.mode, device.power, device.brightness) == (
        "plug",
        "unknown",
        None,
        None,
    )


# ------------------------------------------------------------------ plan_restore


def test_plan_plug_on_is_single_power_step():
    steps = room_scenes.plan_restore(
        RoomScene(created_at="t", devices=[_plug_device("basic", True)])
    )
    assert [s.kind for s in steps] == ["power"]
    assert steps[0].args == {"on": True}
    assert steps[0].device_kind == "plug"
    assert steps[0].skipped_reason is None


def test_plan_plug_off():
    steps = room_scenes.plan_restore(
        RoomScene(created_at="t", devices=[_plug_device("off", False)])
    )
    assert [s.kind for s in steps] == ["power"]
    assert steps[0].args == {"on": False}
    assert steps[0].device_kind == "plug"


def test_plan_plug_unknown_is_skipped_with_reason():
    steps = room_scenes.plan_restore(
        RoomScene(created_at="t", devices=[_plug_device("unknown", None)])
    )
    assert len(steps) == 1
    assert steps[0].skipped_reason == "plug state was unreadable at capture"
    assert steps[0].args == {}
    assert steps[0].device_kind == "plug"


def test_plan_plug_never_emits_brightness_even_if_one_was_stored():
    steps = room_scenes.plan_restore(
        RoomScene(created_at="t", devices=[_plug_device("basic", True, brightness=55)])
    )
    assert [s.kind for s in steps] == ["power"]


def test_plan_light_steps_stay_light_kind():
    light = CapturedDevice(
        LAMP, "H6022", True, 40, [1, 2, 3], None, "basic", None, {"color_rgb": [1, 2, 3]}
    )
    steps = room_scenes.plan_restore(RoomScene(created_at="t", devices=[light]))
    assert steps and all(s.device_kind == "light" for s in steps)


# ---------------------------------------------------------------- authored entries


def test_authored_plug_entry():
    device = room_scenes.captured_from_authored(
        {"device": "Fake", "power": True}, model=PLUG_MODEL
    )
    assert (device.kind, device.mode, device.brightness) == ("plug", "basic", None)
    assert device.device_id == "Fake"
    assert device.power is True


def test_authored_plug_entry_off():
    device = room_scenes.captured_from_authored(
        {"device": "Fake", "power": False}, model=PLUG_MODEL
    )
    assert (device.kind, device.mode, device.power, device.brightness) == (
        "plug",
        "off",
        False,
        None,
    )


def test_authored_light_entry_is_still_a_light():
    device = room_scenes.captured_from_authored(
        {
            "device_id": LAMP,
            "power": True,
            "brightness": 40,
            "mode": "white",
            "color_temp_k": 3000,
        },
        model="H6022",
    )
    assert device.kind == "light"
    assert device.brightness == 40
    assert device.mode == "basic"


# ----------------------------------------------------------------- API capture


class TestCapture:
    def test_capture_plug_on_records_basic_true(
        self, client, install_driver
    ) -> None:
        _add_plug()
        install_driver(make_driver(on=True))

        resp = client.post("/api/v1/rooms", json={"name": "Plugs"})
        assert resp.status_code == 200, resp.text

        scene = room_scenes.read_scene("Plugs")
        plug = next(d for d in scene.devices if d.device_id == PLUG_ID)
        assert (plug.kind, plug.mode, plug.power, plug.brightness) == (
            "plug",
            "basic",
            True,
            None,
        )
        assert plug.color is None and plug.color_temp_k is None
        assert plug.label is None and plug.payload is None

        # The lights are still captured, and are still lights. (Mock mode also
        # seeds plug devices now; filter by kind rather than counting rows.)
        lights = [d for d in scene.devices if d.kind == "light"]
        assert len(lights) == len(MOCK_DEVICES)

    def test_capture_never_resolves_a_plug_through_the_light_path(
        self, client, install_driver, monkeypatch
    ) -> None:
        _add_plug()
        driver = make_driver(on=True)
        install_driver(driver)
        real = rooms.resolve_ref
        seen: list[str] = []

        def spy(cfg, ref):
            seen.append(ref)
            return real(cfg, ref)

        monkeypatch.setattr(rooms, "resolve_ref", spy)

        resp = client.post("/api/v1/rooms", json={"name": "Plugs"})
        assert resp.status_code == 200, resp.text
        assert PLUG_ID not in seen
        assert driver.state_calls == 1

    def test_capture_plug_off_records_off_false(
        self, client, install_driver
    ) -> None:
        _add_plug()
        install_driver(make_driver(on=False))

        resp = client.post("/api/v1/rooms", json={"name": "Plugs"})
        assert resp.status_code == 200, resp.text

        plug = next(
            d for d in room_scenes.read_scene("Plugs").devices if d.device_id == PLUG_ID
        )
        assert (plug.kind, plug.mode, plug.power, plug.brightness) == (
            "plug",
            "off",
            False,
            None,
        )

    def test_capture_unreadable_plug_records_unknown(
        self, client, install_driver
    ) -> None:
        _add_plug()
        install_driver(make_driver(on=None))

        resp = client.post("/api/v1/rooms", json={"name": "Plugs"})
        assert resp.status_code == 200, resp.text

        captured = next(
            d for d in room_scenes.read_scene("Plugs").devices if d.device_id == PLUG_ID
        )
        assert (captured.kind, captured.mode, captured.power) == (
            "plug",
            "unknown",
            None,
        )
        assert captured.power is not False
        assert PLUG_NAME in resp.json()["unknown"]


def test_rooms_api_renders_unknown_plug_power_as_null(client):
    room_scenes.save_scene("Plug Scene", [_plug_device("unknown", None)])

    body = client.get("/api/v1/rooms").json()
    scene = next(s for s in body["scenes"] if s["name"] == "Plug Scene")
    assert scene["unknown_count"] == 1
    plug_row = scene["devices"][0]
    assert plug_row["kind"] == "plug"
    assert plug_row["power"] is None
    assert plug_row["brightness"] is None


class TestAuthoredApi:
    def test_plug_entry_creates_a_plug_row(self, client) -> None:
        _add_plug()

        resp = client.post(
            "/api/v1/rooms/authored",
            json={"name": "Plugs", "devices": [{"device": PLUG_ID, "power": False}]},
        )
        assert resp.status_code == 201, resp.text

        device = room_scenes.read_scene("Plugs").devices[0]
        assert (device.kind, device.mode, device.power, device.brightness) == (
            "plug",
            "off",
            False,
            None,
        )

    def test_plug_entry_carries_only_device_and_power(self, client) -> None:
        _add_plug()

        resp = client.post(
            "/api/v1/rooms/authored",
            json={
                "name": "Plugs",
                "devices": [{"device": PLUG_ID, "power": True, "brightness": 40}],
            },
        )
        # The sidecar's own contract pins bad input at 400 (errors.py), and the
        # schema rejects the mixed shape before the route runs.
        assert resp.status_code == 400
        assert "only device and power" in resp.json()["error"]["message"]

    def test_plug_reached_via_device_id_is_refused(self, client) -> None:
        _add_plug()

        resp = client.post(
            "/api/v1/rooms/authored",
            json={
                "name": "Plugs",
                "devices": [
                    {
                        "device_id": PLUG_ID,
                        "power": True,
                        "brightness": 40,
                        "mode": "white",
                        "color_temp_k": 3000,
                    }
                ],
            },
        )
        assert resp.status_code == 422
        assert "plug" in resp.json()["error"]["message"]

    def test_light_reached_via_device_key_is_refused(self, client) -> None:
        resp = client.post(
            "/api/v1/rooms/authored",
            json={"name": "Lights", "devices": [{"device": LAMP, "power": True}]},
        )
        assert resp.status_code == 422


# ----------------------------------------------------------------- API restore


def test_restore_routes_plug_step_to_service(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("resolve_target must never see a plug")

    monkeypatch.setattr("govee_cli.transport.resolve_target", boom)
    fake = FakePlugService()
    scene = RoomScene(created_at="t", devices=[_plug_device("off", False)])

    result = restore_scene(
        "s",
        scene,
        cfg=_plug_cfg(),
        clients=RestoreClients(v2=None, plug_service=fake),
        source="cli",
    )

    assert result.ok and result.results[0].ok
    assert fake.calls == ["off"]
    assert fake.sources == ["cli"]


def test_restore_plug_failure_reported_not_raised():
    fake = FakePlugService(ok=False, error="plug is offline")
    light = CapturedDevice(LAMP, "H6022", False, 50, None, None, "off", None, None)
    scene = RoomScene(created_at="t", devices=[_plug_device("basic", True), light])
    cfg = GoveeConfig(
        devices={
            PLUG_ID: DeviceConfig(
                model=PLUG_MODEL, name=PLUG_NAME, kind="plug", driver=DRIVER
            ),
            LAMP: DeviceConfig(model="H6022", name="Shelf Lamp"),
        }
    )
    client = FakeV2()

    result = restore_scene(
        "s",
        scene,
        cfg=cfg,
        clients=RestoreClients(v2=client, plug_service=fake),
        source="cli",
    )

    plug_result, light_result = result.results
    assert plug_result.ok is False
    assert plug_result.error == "plug is offline"
    assert light_result.ok is True
    assert not result.ok
    # The failed plug never aborted the other device.
    assert client.calls == ["turn_off"]


def test_restore_skips_unknown_plug_without_calling_the_service():
    fake = FakePlugService()
    scene = RoomScene(created_at="t", devices=[_plug_device("unknown", None)])

    result = restore_scene(
        "s",
        scene,
        cfg=_plug_cfg(),
        clients=RestoreClients(v2=None, plug_service=fake),
        source="cli",
    )

    assert result.ok
    assert result.results[0].skipped_reason == "plug state was unreadable at capture"
    assert fake.calls == []


def test_authored_plug_without_power_is_unknown_not_off() -> None:
    from govee_cli.room_scenes import captured_from_authored

    d = captured_from_authored({"device": "Fake", "power": None}, model="HS103")
    assert (d.mode, d.power) == ("unknown", None)


def test_plug_row_with_basic_mode_but_null_power_is_not_restored_on() -> None:
    from govee_cli.room_scenes import CapturedDevice, _plan_device

    row = CapturedDevice(
        device_id="tplink-cloud:X", model="HS103", power=None, brightness=None,
        color=None, color_temp_k=None, mode="basic", label=None, payload=None,
        kind="plug",
    )
    steps = _plan_device(row)
    assert [s.kind for s in steps] == ["unknown"] and steps[0].skipped_reason
