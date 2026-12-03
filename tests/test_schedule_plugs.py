"""Native schedule rules that switch plugs (spec: Schedules, fire-time honesty).

A rule's kind is looked up from config **at fire time**, not stored on the rule,
so a plug deleted from config after the rule was saved is a recorded failed
firing naming it — the same as an unregistered light id today — never a quiet
no-op and never a BLE fallback. Only ``power on`` / ``power off`` are plug
commands; both the CLI and the sidecar refuse anything else at save, and the
firing path refuses it again in case an old rule file disagrees.

The last test proves the existing cycle machinery records a plug firing in
``schedule-state.json``; no new state file exists for plugs.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from govee_cli.commands import daemon as daemon_mod
from govee_cli.commands.schedule import schedule as schedule_group
from govee_cli.plugs.driver import PlugState
from govee_cli.plugs.service import PowerResult, validate_plug_rule
from govee_cli.schedule import scheduler
from govee_cli.schedule.scheduler import ScheduleRule
from webui.api.deps import Settings
from webui.api.main import create_app

PLUG_ID = "TPLINK-CLOUD:8006ABCD"
PLUG_NAME = "Candle Warmer"
LIGHT_ID = "50:CE:E8:6E:80:C6:50:3F"
LIGHT_NAME = "Shelf Lamp"
PLUG_COMMAND_ERROR = "a plug rule takes 'power on' or 'power off'"


# -------------------------------------------------------------------- config


@pytest.fixture
def cfg_file(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """A config with one plug and one light, redirected like every state file."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "version": 2,
        "default_mac": LIGHT_ID,
        "groups": {},
        "devices": {
            PLUG_ID: {
                "model": "HS103",
                "name": PLUG_NAME,
                "kind": "plug",
                "driver": "fake-driver",
            },
            LIGHT_ID: {"model": "H6022", "name": LIGHT_NAME},
        },
    }))
    monkeypatch.setattr("govee_cli.config._CONFIG_PATH", path)
    return path


def rule(command: str = "power on", device: str | None = PLUG_NAME) -> ScheduleRule:
    return ScheduleRule(
        id="plug0001", name="Warmer", time="05:00", days=["Mon"],
        command=command, device=device,
    )


# ------------------------------------------------------------ fire: the happy path


class FakePlug:
    """Stands in for ``PlugService``; records what the firing path asked for."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.sources: list[str] = []
        self.result = PowerResult(ok=True, state=PlugState(on=True), error=None)
        self.raises: Exception | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = self

        class _Service:
            def __init__(self, cfg: Any) -> None:
                self.cfg = cfg

            def power(self, target: Any, on: bool, *, source: str) -> PowerResult:
                fake.calls.append("on" if on else "off")
                fake.sources.append(source)
                if fake.raises is not None:
                    raise fake.raises
                return fake.result

        monkeypatch.setattr("govee_cli.plugs.service.PlugService", _Service)


def test_plug_rule_fires_through_service(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakePlug()
    fake.install(monkeypatch)
    result, msg = daemon_mod.fire_rule(rule(), dry_run=False)
    assert result == "ok"
    assert msg == "Candle Warmer: on"
    assert fake.calls == ["on"]
    # The ledger entry must say it was the scheduler, not the CLI or console.
    assert fake.sources == ["schedule"]


def test_plug_rule_power_off_reaches_the_service(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakePlug()
    fake.result = PowerResult(ok=True, state=PlugState(on=False), error=None)
    fake.install(monkeypatch)
    assert daemon_mod.fire_rule(rule("power off"), dry_run=False) == (
        "ok", "Candle Warmer: off")
    assert fake.calls == ["off"]


def test_plug_rule_dry_run_sends_nothing(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakePlug()
    fake.install(monkeypatch)
    result, msg = daemon_mod.fire_rule(rule(), dry_run=True)
    assert fake.calls == []
    assert result == "would_fire"
    assert msg == "dry run: would send 'power on' to 'Candle Warmer'"


def test_plug_rule_readback_unknown_is_ok_and_says_so(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakePlug()
    fake.result = PowerResult(
        ok=True, state=PlugState(on=None, detail="timed out after 10.0s"), error=None)
    fake.install(monkeypatch)
    result, msg = daemon_mod.fire_rule(rule(), dry_run=False)
    assert result == "ok"
    assert msg == "Candle Warmer: commanded on, state unread (timed out after 10.0s)"


def test_service_failure_is_recorded_as_error(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakePlug()
    fake.result = PowerResult(
        ok=False, state=PlugState(on=None, detail="auth failed"), error="auth failed")
    fake.install(monkeypatch)
    assert daemon_mod.fire_rule(rule(), dry_run=False) == ("error", "auth failed")


def test_service_raising_never_escapes_fire_rule(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakePlug()
    fake.raises = RuntimeError("driver exploded")
    fake.install(monkeypatch)
    assert daemon_mod.fire_rule(rule(), dry_run=False) == ("error", "driver exploded")


# ------------------------------------------------------- fire: the honest failures


def test_missing_driver_at_fire_time_is_error(
    cfg_file, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # A real service with an empty registry: the driver name cannot be loaded.
    path = tmp_path / "config.json"
    data = json.loads(path.read_text())
    data["devices"][PLUG_ID]["driver"] = "ghost-driver"
    path.write_text(json.dumps(data))

    result, msg = daemon_mod.fire_rule(rule(), dry_run=False)
    assert result == "error"
    assert "not loaded" in msg


def test_deleted_plug_at_fire_time_is_error(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    from govee_cli.config import GoveeConfig

    def boom(*a: object, **k: object) -> None:
        raise AssertionError("BLE or cloud touched for a deleted plug")

    # The plug is gone from config; the rule still names its id.
    monkeypatch.setattr("govee_cli.config.load_config", lambda: GoveeConfig())
    monkeypatch.setattr("govee_cli.ble.GoveeBLE", boom)
    monkeypatch.setattr("govee_cli.http_v2.GoveeHTTPv2", boom)

    result, msg = daemon_mod.fire_rule(rule(device=PLUG_ID), dry_run=False)
    assert result == "error"
    assert PLUG_ID in msg
    assert "not registered" in msg


def test_light_command_on_a_plug_rule_is_error_at_fire_time(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakePlug()
    fake.install(monkeypatch)
    result, msg = daemon_mod.fire_rule(rule("color FF0000"), dry_run=False)
    assert result == "error"
    assert msg == PLUG_COMMAND_ERROR
    assert fake.calls == []


def test_light_rule_still_reaches_the_light_path(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A light rule must not be diverted; the plug branch keys off resolve_plug."""
    seen: list[str] = []

    async def fake_detail(self: Any, r: ScheduleRule) -> tuple[bool, str]:
        seen.append(r.device or "")
        return True, "ok"

    monkeypatch.setattr(daemon_mod.SchedulerDaemon, "_execute_rule_detail", fake_detail)
    assert daemon_mod.fire_rule(rule("color FF0000", LIGHT_NAME), dry_run=False) == (
        "ok", "ok")
    assert seen == [LIGHT_NAME]


# ------------------------------------------------------------- save validation


def test_saving_plug_rule_with_light_command_rejected(cfg_file) -> None:
    from govee_cli.config import load_config

    cfg = load_config()
    assert validate_plug_rule(cfg, PLUG_NAME, "color FF0000") == PLUG_COMMAND_ERROR
    assert validate_plug_rule(cfg, PLUG_NAME, "") == PLUG_COMMAND_ERROR


def test_plug_commands_validate_case_and_whitespace_insensitively(cfg_file) -> None:
    from govee_cli.config import load_config

    cfg = load_config()
    assert validate_plug_rule(cfg, PLUG_NAME, "power on") is None
    assert validate_plug_rule(cfg, PLUG_NAME, "power off") is None
    assert validate_plug_rule(cfg, PLUG_NAME, "  Power   OFF ") is None
    # The id resolves too, matching how a rule may store either.
    assert validate_plug_rule(cfg, PLUG_ID, "power on") is None


def test_light_commands_are_not_this_validators_business(cfg_file) -> None:
    from govee_cli.config import load_config

    cfg = load_config()
    assert validate_plug_rule(cfg, LIGHT_NAME, "color FF0000") is None
    assert validate_plug_rule(cfg, None, "color FF0000") is None
    assert validate_plug_rule(cfg, "Nowhere", "color FF0000") is None


def test_cli_add_refuses_a_light_command_on_a_plug(cfg_file) -> None:
    result = CliRunner().invoke(schedule_group, [
        "add", "--name", "Warmer", "--time", "05:00", "--days", "Mon",
        "--command", "color FF0000", "--device", PLUG_NAME,
    ])
    assert result.exit_code == 1, result.output
    assert PLUG_COMMAND_ERROR in result.output
    assert scheduler.list_rules() == []


def test_cli_add_saves_a_plug_power_rule(cfg_file) -> None:
    result = CliRunner().invoke(schedule_group, [
        "add", "--name", "Warmer", "--time", "05:00", "--days", "Mon",
        "--command", "power on", "--device", PLUG_NAME,
    ])
    assert result.exit_code == 0, result.output
    stored = scheduler.list_rules()
    assert len(stored) == 1
    assert stored[0].command == "power on" and stored[0].device == PLUG_NAME


def test_cli_edit_refuses_a_light_command_on_a_plug(cfg_file) -> None:
    scheduler.add_rule(rule())
    result = CliRunner().invoke(schedule_group, [
        "edit", "plug0001", "--command", "brightness 40",
    ])
    assert result.exit_code == 1, result.output
    assert PLUG_COMMAND_ERROR in result.output
    stored = scheduler.get_rule("plug0001")
    assert stored is not None and stored.command == "power on"


# --------------------------------------------------------------- sidecar saves


@pytest.fixture
def client() -> TestClient:
    # No lifespan and no mock: the routes under test only read the tmp config.
    app = create_app(Settings(mock=False, scheduler_enabled=False, port=0))
    return TestClient(app)


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "Warmer", "time": "05:00", "days": ["Mon"],
        "command": "power on", "device": PLUG_NAME, "enabled": True,
    }
    body.update(overrides)
    return body


def test_api_post_refuses_a_light_command_on_a_plug(
    client: TestClient, cfg_file
) -> None:
    resp = client.post("/api/v1/schedules", json=_body(command="color FF0000"))
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["message"] == PLUG_COMMAND_ERROR
    assert scheduler.list_rules() == []


def test_api_post_saves_a_plug_power_rule(client: TestClient, cfg_file) -> None:
    resp = client.post("/api/v1/schedules", json=_body(command="power off"))
    assert resp.status_code == 200, resp.text
    stored = scheduler.get_rule(resp.json()["id"])
    assert stored is not None
    assert stored.command == "power off" and stored.device == PLUG_NAME


def test_api_put_refuses_a_light_command_on_a_plug(
    client: TestClient, cfg_file
) -> None:
    rule_id = client.post("/api/v1/schedules", json=_body()).json()["id"]
    resp = client.put(f"/api/v1/schedules/{rule_id}", json=_body(command="temp 4000"))
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["message"] == PLUG_COMMAND_ERROR


# ------------------------------------------------------ recorded by the existing cycle


class _Lock:
    def __init__(self) -> None:
        self.beats: list[dt.datetime] = []

    def heartbeat(self, now: dt.datetime) -> None:
        self.beats.append(now)


def test_plug_firing_is_recorded_in_schedule_state(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cycle's own state write records the plug result; no new state file."""
    fake = FakePlug()
    fake.install(monkeypatch)
    now = dt.datetime(2026, 12, 2, 5, 0, tzinfo=dt.timezone.utc)
    written: list[dict[str, Any]] = []
    r = rule()

    monkeypatch.setattr(daemon_mod, "_now_in_zone",
                        lambda: (now, daemon_mod.Location(None, None, "UTC", "host")))
    monkeypatch.setattr(daemon_mod, "list_rules", lambda: [r])
    monkeypatch.setattr(daemon_mod, "read_state", lambda: {})
    monkeypatch.setattr(daemon_mod, "write_state", lambda s: written.append(dict(s)))
    monkeypatch.setattr(
        daemon_mod.engine, "due_rules", lambda rules, n, loc, state: [(r, now)])
    monkeypatch.setattr(daemon_mod.engine, "detect_missed", lambda *a: {})
    monkeypatch.setattr(daemon_mod, "_FIRED_THIS_PROCESS", {})
    monkeypatch.setattr(daemon_mod, "_last_cycle_start", None)

    assert daemon_mod.run_cycle(_Lock(), dry_run=False) == 1
    entry = written[-1]["plug0001"]
    assert entry.last_result == "ok"
    assert entry.last_detail == "Candle Warmer: on"
    assert entry.rule_name == "Warmer"


def test_contradicting_readback_is_an_error_not_ok(
    cfg_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Driver accepted 'on' but the plug reads back off: a failed firing."""
    fake = FakePlug()
    fake.result = PowerResult(ok=True, state=PlugState(on=False), error=None)
    fake.install(monkeypatch)
    assert daemon_mod.fire_rule(rule("power on"), dry_run=False) == (
        "error", "Candle Warmer: commanded on, plug reports off")
