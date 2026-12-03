"""Plugs in the sidecar: listing, detail, power, drivers, mock seeds, polling.

The honesty rule gets its own tests here because the sidecar is where the
console reads state: a plug that cannot be read must arrive as ``on: null``
with a reason, never ``off``, and a plug whose driver failed to import must say
so while every other plug keeps working (plan Review Focus 3).

Polling cost is asserted, not assumed: ``GET /devices`` is polled constantly, so
two 0.5 s plug reads must overlap, and a second read inside the TTL must not
call a driver at all.

Runs entirely in mock mode. ``mock.install()`` redirects every state file, so
nothing here can touch the real ``~/.config/govee-cli``.
"""

from __future__ import annotations

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("GOVEE_WEBUI_MOCK", "1")
os.environ.setdefault("GOVEE_WEBUI_MOCK_LATENCY", "0-0")
os.environ.setdefault("GOVEE_WEBUI_SCHEDULER", "0")

from govee_cli import ledger  # noqa: E402
from webui.api import mock as mock_mod  # noqa: E402
from webui.api.deps import TTLCache  # noqa: E402
from webui.api.main import create_app  # noqa: E402
from webui.api.mock import uninstall as uninstall_mock  # noqa: E402

PLUG_ON = "Mock Plug On"
PLUG_OFF = "Mock Plug Off"
PLUG_UNKNOWN = "Mock Plug Unknown"
PLUG_OFFLINE = "Mock Plug Offline"
PLUG_SLOW = "Mock Plug Slow"
PLUG_ORPHAN = "Mock Plug Orphan"
PLUG_UNKNOWN_ID = "mock:plug-unknown"


@pytest.fixture(scope="module")
def client() -> TestClient:
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    uninstall_mock()


@pytest.fixture(autouse=True)
def _clean_state(client: TestClient) -> None:
    """Every test starts with an empty cache and the seeded plug states."""
    client.app.state.state_cache = TTLCache()
    mock_mod.reset_plug_states()
    mock_mod.MockPlugDriver.calls = 0


def by_name(devices: dict, name: str) -> dict:
    return next(d for d in devices["devices"] if d["name"] == name)


def devices(client: TestClient) -> dict:
    resp = client.get("/api/v1/devices")
    assert resp.status_code == 200
    return resp.json()


# ------------------------------------------------------------------ listing


def test_devices_lists_plug_with_state(client: TestClient) -> None:
    plug = by_name(devices(client), PLUG_ON)

    assert plug["kind"] == "plug"
    assert plug["driver"] == "mock"
    assert plug["transport"] == "plug"
    assert plug["plug_state"]["on"] is True
    assert plug["plug_state"]["online"] is True
    assert plug["plug_state"]["assumed_from_ledger"] is False
    assert plug["plug_state"]["ledger_at"] is None
    assert plug["brightness"] is None
    assert plug["color"] is None
    assert plug["color_temp_k"] is None
    assert plug["active"] is None


def test_devices_lists_lights_unchanged(client: TestClient) -> None:
    lamp = by_name(devices(client), "Shelf Lamp")

    assert lamp["kind"] == "light"
    assert lamp["driver"] is None
    assert lamp["plug_state"] is None
    assert lamp["power"] is True


def test_unknown_and_offline_plugs_are_null_not_off(client: TestClient) -> None:
    rows = devices(client)

    unknown = by_name(rows, PLUG_UNKNOWN)
    assert unknown["plug_state"]["on"] is None
    assert unknown["plug_state"]["detail"] == "state unreadable"

    offline = by_name(rows, PLUG_OFFLINE)
    assert offline["plug_state"]["on"] is None
    assert offline["plug_state"]["online"] is False
    assert offline["plug_state"]["detail"] == "plug is offline"


def test_slow_plug_reports_timeout_not_off(client: TestClient) -> None:
    slow = by_name(devices(client), PLUG_SLOW)

    assert slow["plug_state"]["on"] is None
    assert "timed out after 0.2s" in slow["plug_state"]["detail"]


# --------------------------------------------------------------- focus 3


def test_orphan_plug_reports_driver_failure_not_off(client: TestClient) -> None:
    orphan = by_name(devices(client), PLUG_ORPHAN)

    assert orphan["plug_state"]["on"] is None
    assert orphan["plug_state"]["online"] is None
    assert orphan["plug_state"]["detail"].startswith("driver failed to load: ")
    assert "ImportError" in orphan["plug_state"]["detail"]


def test_other_plugs_still_work_with_broken_driver(client: TestClient) -> None:
    rows = devices(client)
    assert by_name(rows, PLUG_ON)["plug_state"]["on"] is True
    assert by_name(rows, PLUG_ORPHAN)["plug_state"]["on"] is None

    resp = client.put(
        f"/api/v1/devices/{PLUG_OFF}/power", json={"on": True}
    )
    assert resp.status_code == 200
    assert resp.json()["plug_state"]["on"] is True


# ------------------------------------------------------------------- detail


def test_plug_detail_and_state_return_the_plug_block(client: TestClient) -> None:
    for suffix in ("", "/state"):
        resp = client.get(f"/api/v1/devices/{PLUG_ON}{suffix}")
        assert resp.status_code == 200, suffix
        body = resp.json()
        assert body["kind"] == "plug"
        assert body["plug_state"]["on"] is True
        assert body["capabilities"] is None
        assert body["brightness"] is None


def test_ledger_assumption_is_labelled(client: TestClient) -> None:
    ledger.record_mode(PLUG_UNKNOWN_ID, "basic", None, None, source="webui")

    shown = by_name(devices(client), PLUG_UNKNOWN)["plug_state"]
    assert shown["on"] is True
    assert shown["assumed_from_ledger"] is True
    assert shown["ledger_at"] is not None


# -------------------------------------------------------------------- power


def test_put_power_on_plug(client: TestClient) -> None:
    resp = client.put(f"/api/v1/devices/{PLUG_OFF}/power", json={"on": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "plug"
    assert body["plug_state"]["on"] is True
    assert body["plug_state"]["assumed_from_ledger"] is False

    readback = client.get(f"/api/v1/devices/{PLUG_OFF}/state").json()
    assert readback["plug_state"]["on"] is True

    off = client.put(f"/api/v1/devices/{PLUG_OFF}/power", json={"on": False})
    assert off.status_code == 200
    assert off.json()["plug_state"]["on"] is False


def test_put_power_on_orphan_plug_is_502(client: TestClient) -> None:
    resp = client.put(f"/api/v1/devices/{PLUG_ORPHAN}/power", json={"on": True})
    assert resp.status_code == 502
    assert "not loaded" in resp.text


def test_power_write_invalidates_cached_plug_state(client: TestClient) -> None:
    assert by_name(devices(client), PLUG_OFF)["plug_state"]["on"] is False

    assert client.put(
        f"/api/v1/devices/{PLUG_OFF}/power", json={"on": True}
    ).status_code == 200

    # Inside the TTL: only a dropped cache entry can show the write.
    assert by_name(devices(client), PLUG_OFF)["plug_state"]["on"] is True


# ---------------------------------------------------------------- drivers


def test_drivers_endpoint_lists_failed(client: TestClient) -> None:
    resp = client.get("/api/v1/plugs/drivers")
    assert resp.status_code == 200
    body = resp.json()

    loaded = {d["name"]: d for d in body["loaded"]}
    assert {"mock", "mock-slow"} <= set(loaded)
    # Mock mode must never import the real drivers or their entry points.
    assert "govee" not in loaded
    assert "tplink-cloud" not in loaded
    assert loaded["mock"]["api_version"] == 1
    assert loaded["mock"]["source"]
    assert set(loaded["mock"]) == {"name", "source", "api_version"}

    failed = {f["name"]: f for f in body["failed"]}
    assert "broken" in failed
    assert "ImportError" in failed["broken"]["error"]
    assert failed["broken"]["source"].endswith("broken.py")


# --------------------------------------------------------- light-only routes

LIGHT_ONLY_ROUTES = [
    ("put", "/brightness", {"value": 50}),
    ("put", "/color", {"hex": "FF0000"}),
    ("put", "/temperature", {"kelvin": 4000}),
    ("get", "/scenes", None),
    ("put", "/scenes", {"name": "Ocean"}),
    ("get", "/diy", None),
    ("put", "/diy", {"name": "Sunrise Circuit"}),
    ("get", "/snapshots", None),
    ("put", "/snapshots", {"name_or_id": "Cozy"}),
    ("get", "/music", None),
    ("put", "/music", {"mode": "rhythm"}),
    ("get", "/toggles", None),
    ("put", "/toggles", {"instance": "gradientToggle", "on": True}),
    ("post", "/segments", {"segments": "all", "hex": "FF0000"}),
]


def test_brightness_on_plug_is_400(client: TestClient) -> None:
    resp = client.put(f"/api/v1/devices/{PLUG_ON}/brightness", json={"value": 50})
    assert resp.status_code == 400
    assert "only supports power" in resp.text


@pytest.mark.parametrize(("method", "suffix", "body"), LIGHT_ONLY_ROUTES)
def test_light_only_routes_refuse_a_plug(
    client: TestClient, method: str, suffix: str, body: dict | None
) -> None:
    resp = client.request(
        method, f"/api/v1/devices/{PLUG_ON}{suffix}", json=body
    )
    assert resp.status_code == 400, f"{method} {suffix}: {resp.text}"
    assert "only supports power" in resp.text


# ------------------------------------------------------------------ polling


def test_uncached_plug_reads_run_concurrently(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = mock_mod.MockPlugDriver.get_state
    delayed = {"mock:plug-on", "mock:plug-off"}

    def delaying_get_state(self, plug):  # type: ignore[no-untyped-def]
        if plug.device_id in delayed:
            time.sleep(0.5)
        return original(self, plug)

    monkeypatch.setattr(
        mock_mod.MockPlugDriver, "get_state", delaying_get_state
    )

    started = time.monotonic()
    resp = client.get("/api/v1/devices")
    elapsed = time.monotonic() - started

    assert resp.status_code == 200
    # Serial reads would be >= 1.2 s (two 0.5 s plugs plus the slow plug's
    # 0.2 s deadline); overlapping them lands near 0.5 s.
    assert elapsed < 0.9, f"GET /devices took {elapsed:.2f}s"


def test_second_devices_read_within_ttl_makes_no_driver_calls(
    client: TestClient,
) -> None:
    assert client.get("/api/v1/devices").status_code == 200
    calls = mock_mod.MockPlugDriver.calls
    assert calls > 0

    assert client.get("/api/v1/devices").status_code == 200
    assert mock_mod.MockPlugDriver.calls == calls


# ------------------------------------------------------------------ OpenAPI


def test_openapi_includes_plug_state(client: TestClient) -> None:
    resp = client.get("/api/v1/openapi.json")
    assert resp.status_code == 200
    document = json.dumps(resp.json())
    assert "plug_state" in document
    assert "assumed_from_ledger" in document
    assert "/api/v1/plugs/drivers" in document


def test_five_plugs_on_one_driver_never_read_as_busy(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list bounds each driver to the service's four in-flight calls."""
    from dataclasses import replace

    from govee_cli.config import DeviceConfig, load_config, save_config

    cfg = load_config()
    before = replace(cfg, devices=dict(cfg.devices))
    cfg.devices["mock:plug-extra"] = DeviceConfig(
        model="MOCK", name="Mock Plug Extra", kind="plug", driver="mock"
    )
    save_config(cfg)

    original = mock_mod.MockPlugDriver.get_state

    def slow_get_state(self, plug):  # type: ignore[no-untyped-def]
        time.sleep(0.3)  # long enough that every read overlaps
        return original(self, plug)

    monkeypatch.setattr(mock_mod.MockPlugDriver, "get_state", slow_get_state)
    try:
        on_mock = [
            d for d in devices(client)["devices"]
            if d.get("kind") == "plug" and d.get("driver") == "mock"
        ]
        assert len(on_mock) >= 5
        details = [d["plug_state"]["detail"] or "" for d in on_mock]
        assert not any("driver busy" in x for x in details), details
    finally:
        save_config(before)
