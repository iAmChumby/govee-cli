"""The ``tplink-cloud`` plug driver: a port of pop-os's ``candle-warmer``.

The reference script talks to the Kasa HS103 through TP-Link's cloud because the
plug sits on an apartment Wi-Fi the host cannot reach. Every behaviour worth
keeping is pinned here, and every behaviour that had to change is pinned too:

- the token is cached in the driver's own ``state_dir`` with a 0600 file, so the
  CLI, the sidecar and a scheduler firing share one login;
- an expired token is refreshed **once**, under a lock, and two threads that
  both hit the expired token produce exactly one re-login (the second sees the
  first's fresh token);
- a device is located by the stored ``cloud_device_id``, never by alias;
- ``status != 1`` is offline, and offline is ``on=None`` — never ``off``;
- credentials and tokens never appear in an exception (the login body carries a
  password and every URL carries a token).

All network goes through the single ``_post(url, body)`` seam, which the
``FakeCloud`` below stands in for.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from govee_cli.plugs import drivers as drivers_pkg  # noqa: F401  (package must exist)
from govee_cli.plugs.driver import DriverContext, DriverError, PlugRef
from govee_cli.plugs.drivers import tplink_cloud
from govee_cli.plugs.drivers.tplink_cloud import (
    CLOUD_URL,
    TplinkCloudDriver,
)

DEVICE_ID = "8006ABCD"
ALIAS = "Candle Warmer"
PLUG = PlugRef(
    device_id=f"tplink-cloud:{DEVICE_ID}",
    name=ALIAS,
    model="HS103",
    options={"cloud_device_id": DEVICE_ID},
)
CREDS = {"email": "luke@example.com", "password": "correct-horse-battery"}


class FakeSecrets:
    """The read-only view a driver gets, without touching the real secrets file."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = dict(CREDS if values is None else values)

    def get(self, key: str) -> str | None:
        return self.values.get(key)


def token_from_url(url: str) -> str:
    return parse_qs(urlsplit(url).query).get("token", [""])[0]


class FakeCloud:
    """A stateful stand-in for ``_post``, using the real wire formats.

    ``requestData`` goes out as a JSON *string* and ``responseData`` comes back
    as one, exactly as TP-Link does it. The hooks let a test override one reply
    without reimplementing the envelope.
    """

    def __init__(
        self,
        *,
        devices: list[dict[str, Any]] | None = None,
        sysinfo: dict[str, Any] | None | object = ...,
        login_error: dict[str, Any] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.devices = (
            [
                {
                    "deviceId": DEVICE_ID,
                    "alias": ALIAS,
                    "deviceModel": "HS103(US)",
                    "status": 1,
                    "appServerUrl": "https://use1-wap.tplinkcloud.com",
                }
            ]
            if devices is None
            else devices
        )
        self.sysinfo = (
            {"relay_state": 1, "rssi": -52, "on_time": 120} if sysinfo is ... else sysinfo
        )
        self.login_error = login_error
        self.token_seq = 0
        self.tokens: list[str] = []
        self.get_device_list_hook: Any = None
        self.passthrough_hook: Any = None

    # -- assertions helpers ------------------------------------------------

    def login_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [call for call in self.calls if call[1].get("method") == "login"]

    def passthrough_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [call for call in self.calls if call[1].get("method") == "passthrough"]

    def last_request_data(self) -> dict[str, Any]:
        return json.loads(self.passthrough_calls()[-1][1]["params"]["requestData"])

    # -- the seam ----------------------------------------------------------

    def __call__(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((url, body))
        method = body.get("method")

        if method == "login":
            if self.login_error is not None:
                return self.login_error
            self.token_seq += 1
            token = f"tok-{self.token_seq}"
            self.tokens.append(token)
            return {"error_code": 0, "result": {"token": token}}

        token = token_from_url(url)
        if method == "getDeviceList":
            if self.get_device_list_hook is not None:
                override = self.get_device_list_hook(token)
                if override is not None:
                    return override
            return {"error_code": 0, "result": {"deviceList": self.devices}}

        if method == "passthrough":
            request_data = json.loads(body["params"]["requestData"])
            if self.passthrough_hook is not None:
                override = self.passthrough_hook(token, request_data)
                if override is not None:
                    return override
            if "get_sysinfo" in request_data.get("system", {}):
                response = {"system": {"get_sysinfo": self.sysinfo}}
            else:
                response = {"system": {"set_relay_state": {"err_code": 0}}}
            return {"error_code": 0, "result": {"responseData": json.dumps(response)}}

        raise AssertionError(f"unexpected TP-Link method {method!r}")


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    # The real path is ~/.config/govee-cli/driver-state/tplink-cloud; conftest
    # redirects the parent, and the driver creates the leaf on demand.
    return tmp_path / "driver-state" / "tplink-cloud"


@pytest.fixture
def cloud() -> FakeCloud:
    return FakeCloud()


def make_driver(
    state_dir: Path,
    *,
    cloud: FakeCloud | None = None,
    creds: dict[str, str] | None = None,
    options: dict[str, Any] | None = None,
) -> TplinkCloudDriver:
    ctx = DriverContext(
        options=options or {},
        secrets=FakeSecrets(creds),  # type: ignore[arg-type]
        state_dir=state_dir,
        log=logging.getLogger("test.tplink-cloud"),
    )
    driver = TplinkCloudDriver(ctx)
    if cloud is not None:
        driver._post = cloud  # type: ignore[method-assign]
    return driver


# ---------------------------------------------------------------------------
# Relay commands
# ---------------------------------------------------------------------------


def test_turn_on_sends_relay_state_1(state_dir: Path, cloud: FakeCloud) -> None:
    drv = make_driver(state_dir, cloud=cloud)
    drv.turn_on(PLUG)

    assert cloud.last_request_data() == {"system": {"set_relay_state": {"state": 1}}}
    assert len(cloud.passthrough_calls()) == 1


def test_turn_off_sends_relay_state_0(state_dir: Path, cloud: FakeCloud) -> None:
    drv = make_driver(state_dir, cloud=cloud)
    drv.turn_off(PLUG)

    assert cloud.last_request_data() == {"system": {"set_relay_state": {"state": 0}}}


def test_relay_command_failure_is_a_driver_error(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.passthrough_hook = lambda token, data: {
        "error_code": 0,
        "result": {
            "responseData": json.dumps({"system": {"set_relay_state": {"err_code": -1}}})
        },
    }
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError, match="err_code -1"):
        drv.turn_on(PLUG)


def test_relay_command_without_confirmation_is_a_driver_error(
    state_dir: Path, cloud: FakeCloud
) -> None:
    cloud.passthrough_hook = lambda token, data: {
        "error_code": 0,
        "result": {"responseData": json.dumps({})},
    }
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError, match="confirm"):
        drv.turn_on(PLUG)


def test_offline_plug_refuses_a_relay_command(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.devices[0]["status"] = 0
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError, match="offline"):
        drv.turn_off(PLUG)
    assert cloud.passthrough_calls() == []


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def test_get_state_maps_relay_state(state_dir: Path, cloud: FakeCloud) -> None:
    drv = make_driver(state_dir, cloud=cloud)

    state = drv.get_state(PLUG)

    assert state.on is True
    assert state.online is True
    assert state.detail == "rssi -52dBm"
    assert cloud.last_request_data() == {"system": {"get_sysinfo": {}}}


def test_get_state_maps_relay_state_0_to_false(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.sysinfo = {"relay_state": 0, "rssi": -70}
    drv = make_driver(state_dir, cloud=cloud)

    state = drv.get_state(PLUG)

    assert state.on is False
    assert state.online is True
    assert state.detail == "rssi -70dBm"


def test_offline_device_is_unknown_not_off(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.devices[0]["status"] = 0
    drv = make_driver(state_dir, cloud=cloud)

    state = drv.get_state(PLUG)

    assert (state.on, state.online) == (None, False)
    assert "offline" in (state.detail or "").lower()
    assert cloud.passthrough_calls() == []


def test_unparseable_sysinfo_is_unknown(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.sysinfo = {"relay_state": "on", "rssi": -52}
    drv = make_driver(state_dir, cloud=cloud)

    state = drv.get_state(PLUG)

    assert state.on is None
    assert state.online is True


def test_missing_sysinfo_is_unknown(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.passthrough_hook = lambda token, data: {
        "error_code": 0,
        "result": {"responseData": json.dumps({})},
    }
    drv = make_driver(state_dir, cloud=cloud)

    state = drv.get_state(PLUG)

    assert state.on is None
    assert state.online is True


def test_sysinfo_without_rssi_has_no_detail(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.sysinfo = {"relay_state": 1}
    drv = make_driver(state_dir, cloud=cloud)

    assert drv.get_state(PLUG).detail is None


# ---------------------------------------------------------------------------
# Credentials and the device option
# ---------------------------------------------------------------------------


def test_missing_secrets_names_the_fix(state_dir: Path) -> None:
    drv = make_driver(state_dir, cloud=FakeCloud(), creds={})

    with pytest.raises(DriverError, match="govee-cli plug secret set tplink-cloud email"):
        drv.turn_on(PLUG)


def test_missing_password_names_the_fix(state_dir: Path) -> None:
    drv = make_driver(state_dir, cloud=FakeCloud(), creds={"email": CREDS["email"]})

    with pytest.raises(DriverError, match="govee-cli plug secret set tplink-cloud password"):
        drv.turn_on(PLUG)


def test_missing_secret_error_never_contains_the_other_credential(state_dir: Path) -> None:
    drv = make_driver(state_dir, cloud=FakeCloud(), creds={"password": CREDS["password"]})

    with pytest.raises(DriverError) as excinfo:
        drv.get_state(PLUG)

    assert CREDS["password"] not in str(excinfo.value)


def test_missing_cloud_device_id_names_the_option(state_dir: Path, cloud: FakeCloud) -> None:
    ref = PlugRef(
        device_id="tplink-cloud:unknown",
        name=ALIAS,
        model="HS103",
        options={},
    )
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError, match="cloud_device_id"):
        drv.get_state(ref)
    assert cloud.calls == []


def test_cloud_device_id_wins_over_alias(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.devices = [
        {
            "deviceId": "1111AAAA",
            "alias": ALIAS,
            "deviceModel": "HS103(US)",
            "status": 1,
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
        {
            "deviceId": DEVICE_ID,
            "alias": "Something Else",
            "deviceModel": "HS103(US)",
            "status": 1,
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
    ]
    drv = make_driver(state_dir, cloud=cloud)

    drv.turn_on(PLUG)

    assert cloud.passthrough_calls()[-1][1]["params"]["deviceId"] == DEVICE_ID


def test_unknown_device_id_is_a_driver_error(state_dir: Path, cloud: FakeCloud) -> None:
    drv = make_driver(state_dir, cloud=cloud)
    ref = PlugRef(
        device_id="tplink-cloud:gone",
        name=ALIAS,
        model="HS103",
        options={"cloud_device_id": "gone"},
    )

    with pytest.raises(DriverError, match="not on the TP-Link account"):
        drv.get_state(ref)


# ---------------------------------------------------------------------------
# Token cache and refresh
# ---------------------------------------------------------------------------


def test_token_cached_in_state_dir(state_dir: Path, cloud: FakeCloud) -> None:
    drv = make_driver(state_dir, cloud=cloud)

    drv.get_state(PLUG)

    token_file = state_dir / "token.json"
    assert token_file.exists()
    cached = json.loads(token_file.read_text(encoding="utf-8"))
    assert cached["token"] == "tok-1"
    assert cached["expiry"] > time.time()

    # A second read uses the cache: still exactly one login.
    drv.get_state(PLUG)
    assert len(cloud.login_calls()) == 1


def test_token_file_is_0600(state_dir: Path, cloud: FakeCloud) -> None:
    if os.name != "posix":
        pytest.skip("POSIX permission bits only")
    drv = make_driver(state_dir, cloud=cloud)

    drv.get_state(PLUG)

    mode = stat.S_IMODE((state_dir / "token.json").stat().st_mode)
    assert mode == 0o600


def test_expired_cache_forces_login(state_dir: Path, cloud: FakeCloud) -> None:
    state_dir.mkdir(parents=True)
    (state_dir / "token.json").write_text(
        json.dumps({"token": "stale", "expiry": time.time() - 10}), encoding="utf-8"
    )
    drv = make_driver(state_dir, cloud=cloud)

    drv.get_state(PLUG)

    assert len(cloud.login_calls()) == 1
    assert cloud.tokens == ["tok-1"]


def test_cached_token_from_another_instance_is_reused(state_dir: Path, cloud: FakeCloud) -> None:
    make_driver(state_dir, cloud=cloud).get_state(PLUG)
    assert len(cloud.login_calls()) == 1

    second = make_driver(state_dir, cloud=cloud)
    second.get_state(PLUG)

    assert len(cloud.login_calls()) == 1


def test_expired_token_relogs_once(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.get_device_list_hook = lambda token: (
        {"error_code": -20651, "msg": "Token expired"} if token == "tok-1" else None
    )
    drv = make_driver(state_dir, cloud=cloud)

    state = drv.get_state(PLUG)

    assert state.on is True
    assert len(cloud.login_calls()) == 2
    assert cloud.tokens == ["tok-1", "tok-2"]


@pytest.mark.parametrize(
    "reply",
    [
        {"error_code": -20651, "msg": "Token expired"},
        {"error_code": -20675, "msg": ""},
        {"error_code": -12345, "msg": "invalid token, log in again"},
    ],
)
def test_token_error_shapes_all_trigger_one_refresh(
    state_dir: Path, cloud: FakeCloud, reply: dict[str, Any]
) -> None:
    cloud.get_device_list_hook = lambda token: reply if token == "tok-1" else None
    drv = make_driver(state_dir, cloud=cloud)

    drv.get_state(PLUG)

    assert len(cloud.login_calls()) == 2


def test_token_error_after_the_retry_is_reported(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.get_device_list_hook = lambda token: {
        "error_code": -20651,
        "msg": "Token expired",
    }
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError, match="Token expired") as excinfo:
        drv.get_state(PLUG)

    assert len(cloud.login_calls()) == 2
    assert "tok-2" not in str(excinfo.value)


def test_expired_token_relogs_once_under_concurrency(
    state_dir: Path, cloud: FakeCloud
) -> None:
    """Two threads both hit the expired token -> exactly one re-login.

    The barrier is the determinism: both threads must be past the first
    ``getDeviceList`` (i.e. both hold the expired reply) before either can
    refresh. Without the lock each would log in, giving three logins in total.
    ``timeout=5`` makes a broken barrier fail loudly instead of hanging.
    """
    barrier = threading.Barrier(2)

    def get_device_list(token: str) -> dict[str, Any] | None:
        if token == "tok-1":
            barrier.wait(timeout=5)
            return {"error_code": -20651, "msg": "Token expired"}
        return None

    cloud.get_device_list_hook = get_device_list
    drv = make_driver(state_dir, cloud=cloud)

    failures: list[BaseException] = []

    def call() -> None:
        try:
            drv.get_state(PLUG)
        except BaseException as exc:  # pragma: no cover - reported below
            failures.append(exc)

    threads = [threading.Thread(target=call, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads), "a worker hung"
    assert failures == []
    assert len(cloud.login_calls()) == 2  # initial login + exactly one refresh


def test_terminal_uuid_is_generated_once_and_persisted(
    state_dir: Path, cloud: FakeCloud
) -> None:
    drv = make_driver(state_dir, cloud=cloud)
    drv.get_state(PLUG)

    first = cloud.login_calls()[0][1]["params"]["terminalUUID"]
    uuid.UUID(first)  # a real UUID, not a constant
    assert (state_dir / "terminal_uuid").exists()

    # Force a fresh login from a new instance sharing the state dir.
    (state_dir / "token.json").unlink()
    make_driver(state_dir, cloud=cloud).get_state(PLUG)

    second = cloud.login_calls()[-1][1]["params"]["terminalUUID"]
    assert second == first


def test_login_body_uses_kasa_app_type(state_dir: Path, cloud: FakeCloud) -> None:
    drv = make_driver(state_dir, cloud=cloud)
    drv.get_state(PLUG)

    url, body = cloud.login_calls()[0]
    assert url == CLOUD_URL
    assert body["params"]["appType"] == "Kasa_Android"
    assert body["params"]["cloudUserName"] == CREDS["email"]
    assert body["params"]["cloudPassword"] == CREDS["password"]


# ---------------------------------------------------------------------------
# Cloud errors
# ---------------------------------------------------------------------------


def test_cloud_error_code_is_a_driver_error_with_code_and_msg(
    state_dir: Path, cloud: FakeCloud
) -> None:
    cloud.get_device_list_hook = lambda token: {
        "error_code": -20571,
        "msg": "Device is offline",
    }
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError) as excinfo:
        drv.get_state(PLUG)

    text = str(excinfo.value)
    assert "-20571" in text
    assert "Device is offline" in text


def test_login_error_is_a_driver_error_with_code_and_msg(state_dir: Path) -> None:
    cloud = FakeCloud(login_error={"error_code": -20651, "msg": "Invalid credentials"})
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError) as excinfo:
        drv.get_state(PLUG)

    text = str(excinfo.value)
    assert "-20651" in text
    assert "Invalid credentials" in text
    assert CREDS["password"] not in text


def test_login_without_a_token_is_a_driver_error(state_dir: Path) -> None:
    cloud = FakeCloud(login_error={"error_code": 0, "result": {}})
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError, match="token"):
        drv.get_state(PLUG)


def test_passthrough_without_response_data_is_a_driver_error(
    state_dir: Path, cloud: FakeCloud
) -> None:
    cloud.passthrough_hook = lambda token, data: {"error_code": 0, "result": {}}
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError, match="responseData"):
        drv.get_state(PLUG)


def test_device_without_app_server_url_is_a_driver_error(
    state_dir: Path, cloud: FakeCloud
) -> None:
    cloud.devices[0].pop("appServerUrl")
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError, match="appServerUrl"):
        drv.get_state(PLUG)


# ---------------------------------------------------------------------------
# The _post seam
# ---------------------------------------------------------------------------


def test_post_wraps_network_failure_without_leaking_the_url_token(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise requests.Timeout("timed out: https://wap.tplinkcloud.com?token=tok-secret")

    monkeypatch.setattr(tplink_cloud.requests, "post", fail)
    drv = make_driver(state_dir)

    with pytest.raises(DriverError) as excinfo:
        drv._post(f"{CLOUD_URL}?token=tok-secret", {"method": "getDeviceList"})

    assert "tok-secret" not in str(excinfo.value)


def test_post_wraps_non_json_reply(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Response:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> Any:
            raise ValueError("not JSON")

    monkeypatch.setattr(tplink_cloud.requests, "post", lambda *a, **k: Response())
    drv = make_driver(state_dir)

    with pytest.raises(DriverError, match="JSON"):
        drv._post(CLOUD_URL, {"method": "getDeviceList"})


def test_post_sends_a_default_ten_second_timeout(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> Any:
            return {"error_code": 0}

    def fake_post(url: str, *, json: Any, timeout: float) -> Response:
        seen.update(url=url, json=json, timeout=timeout)
        return Response()

    monkeypatch.setattr(tplink_cloud.requests, "post", fake_post)
    drv = make_driver(state_dir)

    assert drv._post(CLOUD_URL, {"method": "getDeviceList"}) == {"error_code": 0}
    assert seen["timeout"] == 10.0


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_discover_lists_devices_with_cloud_ids(state_dir: Path, cloud: FakeCloud) -> None:
    drv = make_driver(state_dir, cloud=cloud)

    plugs = drv.discover()

    assert len(plugs) == 1
    assert plugs[0].device_id == f"tplink-cloud:{DEVICE_ID}"
    assert plugs[0].name == ALIAS
    assert plugs[0].model == "HS103(US)"
    assert plugs[0].options == {"cloud_device_id": DEVICE_ID}


def test_discover_keeps_every_device_even_offline(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.devices = [
        {
            "deviceId": "AAAA1111",
            "alias": "One",
            "deviceModel": "HS103(US)",
            "status": 1,
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
        {
            "deviceId": "BBBB2222",
            "alias": "Two",
            "deviceModel": "HS100(US)",
            "status": 0,
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
    ]
    drv = make_driver(state_dir, cloud=cloud)

    plugs = drv.discover()

    assert [p.options["cloud_device_id"] for p in plugs] == ["AAAA1111", "BBBB2222"]


def test_discover_tolerates_missing_model_and_alias(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.devices = [
        {
            "deviceId": "AAAA1111",
            "status": 1,
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        }
    ]
    drv = make_driver(state_dir, cloud=cloud)

    plugs = drv.discover()

    assert plugs[0].name is None
    assert plugs[0].model == ""


def test_discover_skips_entries_without_a_device_id(state_dir: Path, cloud: FakeCloud) -> None:
    cloud.devices = [
        {"alias": "No id", "status": 1},
        {
            "deviceId": "AAAA1111",
            "alias": "Real",
            "status": 1,
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
    ]
    drv = make_driver(state_dir, cloud=cloud)

    assert [p.options["cloud_device_id"] for p in drv.discover()] == ["AAAA1111"]


# ---------------------------------------------------------------------------
# Driver shape
# ---------------------------------------------------------------------------


def test_driver_declares_the_registry_contract() -> None:
    assert TplinkCloudDriver.name == "tplink-cloud"
    assert TplinkCloudDriver.api_version == 1


def test_expired_token_relogs_once_across_two_instances(
    state_dir: Path, cloud: FakeCloud
) -> None:
    """The sidecar can hold two driver instances (console + scheduler).

    They share a state_dir, so they must share the re-login lock too:
    exactly one refresh, both calls succeed.
    """
    barrier = threading.Barrier(2)

    def get_device_list(token: str) -> dict[str, Any] | None:
        if token == "tok-1":
            barrier.wait(timeout=5)
            return {"error_code": -20651, "msg": "Token expired"}
        return None

    cloud.get_device_list_hook = get_device_list
    drivers = [make_driver(state_dir, cloud=cloud), make_driver(state_dir, cloud=cloud)]
    failures: list[BaseException] = []

    def call(drv: Any) -> None:
        try:
            drv.get_state(PLUG)
        except BaseException as exc:  # pragma: no cover - reported below
            failures.append(exc)

    threads = [threading.Thread(target=call, args=(d,), daemon=True) for d in drivers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads), "a worker hung"
    assert failures == []
    assert len(cloud.login_calls()) == 2  # initial login + exactly one refresh


def test_failed_login_names_the_fix_without_the_values(state_dir: Path) -> None:
    cloud = FakeCloud(login_error={"error_code": -20601, "msg": "Incorrect email or password"})
    drv = make_driver(state_dir, cloud=cloud)

    with pytest.raises(DriverError) as excinfo:
        drv.get_state(PLUG)

    text = str(excinfo.value)
    assert "govee-cli plug secret set tplink-cloud password" in text
    assert CREDS["password"] not in text
    assert CREDS["email"] not in text
