"""The plug service: deadlines, per-driver isolation, and honest state.

The service is the only place that calls a driver method. Everything that
carries weight here follows from one rule: a plug whose state cannot be read is
**unknown**, never ``off``. A timeout is an error for on/off and an unknown for
state; a driver that returns something that is not a bool does not get promoted
to a bool; and the ledger only ever supplies an *assumed* answer, labelled as
one.

Isolation is per driver name, not per plug and not per service instance: one
hung custom driver may burn its own four workers, and every other driver (and
the sidecar and scheduler, which share the module-level pools) must still answer
promptly. Timed-out calls keep counting until they actually return, because
Python cannot kill a thread.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any

import pytest

from govee_cli import ledger
from govee_cli.config import DeviceConfig, GoveeConfig
from govee_cli.plugs.driver import DriverError, PlugState
from govee_cli.plugs.registry import DriverRegistry, LoadedDriver
from govee_cli.plugs.service import (
    MAX_INFLIGHT_PER_DRIVER,
    PLUG_COMMANDS,
    PlugService,
    PlugTarget,
    resolve_plug,
)

PLUG_ID = "16:DA:7C:E8:B1:18:F2:9C"
PLUG_NAME = "Christmas Tree"
_UNSET = object()


@pytest.fixture
def driver_name(request: pytest.FixtureRequest) -> str:
    """A unique driver name per test, so one test's pool and counter never
    bleed into another's assertions."""
    return re.sub(r"[^a-z0-9]+", "-", request.node.name.lower()).strip("-")


def make_driver(
    name: str,
    *,
    on: bool | None = True,
    state_result: Any = _UNSET,
    turn_error: Exception | None = None,
    state_error: Exception | None = None,
    delay: float = 0.0,
    gate: threading.Event | None = None,
) -> type:
    """A real driver class, not a mock: constructed by the registry like any other."""

    class _Driver:
        api_version = 1

        def __init__(self, ctx: Any) -> None:
            self.ctx = ctx

        def _block(self) -> None:
            if gate is not None:
                # Released by the test in a finally block; never let a hung
                # worker outlive the suite.
                gate.wait(5)
            if delay:
                time.sleep(delay)

        def turn_on(self, plug: Any) -> None:
            self._block()
            if turn_error is not None:
                raise turn_error

        def turn_off(self, plug: Any) -> None:
            self._block()
            if turn_error is not None:
                raise turn_error

        def get_state(self, plug: Any) -> PlugState:
            self._block()
            if state_error is not None:
                raise state_error
            if state_result is not _UNSET:
                return state_result
            return PlugState(on=on)

    _Driver.name = name  # type: ignore[attr-defined]
    _Driver.__name__ = f"Fake_{name.replace('-', '_')}"
    return _Driver


def build_service(
    name: str,
    *,
    timeout_s: float | None = None,
    plug_id: str = PLUG_ID,
    plug_name: str = PLUG_NAME,
    registry: DriverRegistry | None = None,
    **driver_kwargs: Any,
) -> tuple[PlugService, PlugTarget, GoveeConfig]:
    cfg = GoveeConfig(
        devices={
            plug_id: DeviceConfig(
                model="H5083", name=plug_name, kind="plug", driver=name
            )
        },
        plug_drivers={name: {"timeout_s": timeout_s}} if timeout_s is not None else {},
    )
    if registry is None:
        cls = make_driver(name, **driver_kwargs)
        registry = DriverRegistry(
            loaded={name: LoadedDriver(name=name, cls=cls, source="tests")}
        )
    target = resolve_plug(cfg, plug_name)
    assert target is not None
    return PlugService(cfg, registry=registry), target, cfg


class TestResolvePlug:
    def test_matches_a_key_case_insensitively(self) -> None:
        cfg = GoveeConfig(
            devices={
                PLUG_ID: DeviceConfig(
                    model="H5083", name=PLUG_NAME, kind="plug", driver="govee"
                )
            }
        )
        target = resolve_plug(cfg, PLUG_ID.lower())
        assert target is not None
        assert target.device_id == PLUG_ID

    def test_matches_a_name_case_insensitively(self) -> None:
        cfg = GoveeConfig(
            devices={
                PLUG_ID: DeviceConfig(
                    model="H5083", name=PLUG_NAME, kind="plug", driver="govee"
                )
            }
        )
        target = resolve_plug(cfg, "christmas tree")
        assert target is not None
        assert target.device_id == PLUG_ID

    def test_ref_carries_name_model_and_driver_options(self) -> None:
        cfg = GoveeConfig(
            devices={
                "tplink-cloud:8006ABCD": DeviceConfig(
                    model="HS103",
                    name="Desk Lamp",
                    kind="plug",
                    driver="tplink-cloud",
                    driver_options={"cloud_device_id": "8006ABCD"},
                )
            }
        )
        target = resolve_plug(cfg, "TPLink-Cloud:8006abcd")
        assert target is not None
        assert target.ref.name == "Desk Lamp"
        assert target.ref.model == "HS103"
        assert target.ref.options == {"cloud_device_id": "8006ABCD"}

    def test_an_unconfigured_mac_shaped_ref_is_not_a_plug(self) -> None:
        # Resolution is config-driven and never inspects the ref's shape: an
        # arbitrary MAC is not silently claimed as a plug.
        assert resolve_plug(GoveeConfig(), PLUG_ID) is None

    def test_a_light_is_not_a_plug(self) -> None:
        cfg = GoveeConfig(
            devices={PLUG_ID: DeviceConfig(model="H6056", name="Light Bars")}
        )
        assert resolve_plug(cfg, "Light Bars") is None
        assert resolve_plug(cfg, PLUG_ID) is None


class TestPower:
    def test_power_on_writes_basic_ledger(self, driver_name: str) -> None:
        svc, target, _ = build_service(driver_name, on=True)
        result = svc.power(target, True, source="cli")
        assert result.ok is True
        assert result.error is None
        assert result.state.on is True
        entry = ledger.read_one(target.device_id)
        assert entry is not None
        assert entry.mode == "basic"
        assert entry.source == "cli"

    def test_power_off_writes_off_ledger(self, driver_name: str) -> None:
        svc, target, _ = build_service(driver_name, on=False)
        result = svc.power(target, False, source="webui")
        assert result.ok is True
        assert result.state.on is False
        entry = ledger.read_one(target.device_id)
        assert entry is not None
        assert entry.mode == "off"
        assert entry.source == "webui"

    def test_driver_error_is_failure_and_state_unknown(self, driver_name: str) -> None:
        svc, target, _ = build_service(
            driver_name, turn_error=DriverError("boom")
        )
        result = svc.power(target, True, source="cli")
        assert (result.ok, result.state.on) == (False, None)
        assert "boom" in (result.error or "")
        # A command that failed must leave no ledger claim behind.
        assert ledger.read_one(target.device_id) is None

    def test_timeout_is_an_error(self, driver_name: str) -> None:
        svc, target, _ = build_service(driver_name, delay=0.6, timeout_s=0.2)
        result = svc.power(target, True, source="cli")
        assert result.ok is False
        assert result.state.on is None
        assert "timed out after 0.2s" in (result.error or "")
        assert ledger.read_one(target.device_id) is None

    def test_a_driver_that_did_not_load_is_a_failure_with_the_reason(
        self, driver_name: str
    ) -> None:
        svc, target, _ = build_service(
            "ghost-driver", registry=DriverRegistry()
        )
        result = svc.power(target, True, source="cli")
        assert result.ok is False
        assert result.state.on is None
        assert "driver 'ghost-driver' is not loaded" in (result.error or "")
        assert ledger.read_one(target.device_id) is None

    def test_ledger_failure_does_not_fail_the_command(
        self, driver_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc, target, _ = build_service(driver_name, on=True)

        def raise_(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(ledger, "record_mode", raise_)
        result = svc.power(target, True, source="cli")
        assert result.ok is True
        assert result.state.on is True

    def test_unknown_readback_after_a_successful_command_stays_unknown(
        self, driver_name: str
    ) -> None:
        svc, target, _ = build_service(
            driver_name, state_result=PlugState(on=None)
        )
        result = svc.power(target, True, source="cli")
        assert result.ok is True
        assert result.error is None
        assert result.state.on is None
        # The command did land, so the ledger records it; the *state* is what
        # remains unknown.
        entry = ledger.read_one(target.device_id)
        assert entry is not None and entry.mode == "basic"


class TestState:
    def test_timeout_is_unknown_with_the_reason(self, driver_name: str) -> None:
        svc, target, _ = build_service(driver_name, delay=0.6, timeout_s=0.2)
        state = svc.state(target)
        assert state.on is None
        assert "timed out after 0.2s" in (state.detail or "")

    def test_none_never_becomes_false(self, driver_name: str) -> None:
        svc, target, _ = build_service(
            driver_name, state_result=PlugState(on=None, detail="token expired")
        )
        state = svc.state(target)
        assert state.on is None
        assert state.detail == "token expired"

    def test_a_non_plugstate_result_is_unknown(self, driver_name: str) -> None:
        svc, target, _ = build_service(driver_name, state_result="on")
        assert svc.state(target).on is None

    def test_a_non_bool_on_is_unknown(self, driver_name: str) -> None:
        svc, target, _ = build_service(
            driver_name, state_result=PlugState(on="yes")  # type: ignore[arg-type]
        )
        assert svc.state(target).on is None

    def test_a_driver_error_is_unknown_with_the_reason(self, driver_name: str) -> None:
        svc, target, _ = build_service(
            driver_name, state_error=DriverError("relay did not answer")
        )
        state = svc.state(target)
        assert state.on is None
        assert "relay did not answer" in (state.detail or "")

    def test_a_driver_that_did_not_load_is_unknown_with_the_reason(
        self, driver_name: str
    ) -> None:
        svc, target, _ = build_service("ghost-driver", registry=DriverRegistry())
        state = svc.state(target)
        assert state.on is None
        assert "not loaded" in (state.detail or "")


class TestDisplayState:
    def test_live_bool_wins_over_the_ledger(self, driver_name: str) -> None:
        svc, target, _ = build_service(driver_name, on=False)
        ledger.record_mode(target.device_id, "basic", None, None, source="cli")
        shown = svc.display_state(target)
        assert shown["on"] is False
        assert shown["assumed_from_ledger"] is False
        assert shown["ledger_at"] is None

    def test_unreadable_state_falls_back_to_the_ledger_as_an_assumption(
        self, driver_name: str
    ) -> None:
        svc, target, _ = build_service(
            driver_name, state_result=PlugState(on=None, detail="token expired")
        )
        ledger.record_mode(target.device_id, "off", None, None, source="webui")
        entry = ledger.read_one(target.device_id)
        assert entry is not None
        shown = svc.display_state(target)
        assert shown == {
            "on": False,
            "online": None,
            "detail": "token expired",
            "assumed_from_ledger": True,
            "ledger_at": entry.set_at,
        }

    def test_no_ledger_and_no_live_state_is_unknown(self, driver_name: str) -> None:
        svc, target, _ = build_service(
            driver_name, state_result=PlugState(on=None)
        )
        shown = svc.display_state(target)
        assert shown["on"] is None
        assert shown["assumed_from_ledger"] is False
        assert shown["ledger_at"] is None

    def test_a_non_power_ledger_mode_is_not_an_assumption(
        self, driver_name: str
    ) -> None:
        # A scene-mode entry says nothing about a plug's relay.
        svc, target, _ = build_service(
            driver_name, state_result=PlugState(on=None)
        )
        ledger.record_mode(target.device_id, "scene", "Aurora", None, source="cli")
        shown = svc.display_state(target)
        assert shown["on"] is None
        assert shown["assumed_from_ledger"] is False


class TestIsolation:
    def test_busy_driver_fails_fast_without_submitting(
        self, driver_name: str
    ) -> None:
        gate = threading.Event()
        svc, target, _ = build_service(driver_name, gate=gate, timeout_s=0.1)
        try:
            # Fill all four slots with calls that time out but stay running.
            for _ in range(MAX_INFLIGHT_PER_DRIVER):
                assert svc.state(target).on is None
            result = svc.power(target, True, source="cli")
            assert result.ok is False
            assert result.state.on is None
            assert "driver busy: 4 calls still running" in (result.error or "")
            assert ledger.read_one(target.device_id) is None
        finally:
            gate.set()

    def test_a_hung_driver_does_not_block_another_driver(self, driver_name: str) -> None:
        gate = threading.Event()
        hang_name = f"{driver_name}-hang"
        ok_name = f"{driver_name}-ok"
        cfg = GoveeConfig(
            devices={
                PLUG_ID: DeviceConfig(
                    model="H5083", name="Hung Plug", kind="plug", driver=hang_name
                ),
                "AA:BB:CC:DD:EE:FF": DeviceConfig(
                    model="H5083", name="Good Plug", kind="plug", driver=ok_name
                ),
            },
            plug_drivers={hang_name: {"timeout_s": 0.1}},
        )
        hang_cls = make_driver(hang_name, gate=gate)
        ok_cls = make_driver(ok_name, on=True)
        registry = DriverRegistry(
            loaded={
                hang_name: LoadedDriver(name=hang_name, cls=hang_cls, source="tests"),
                ok_name: LoadedDriver(name=ok_name, cls=ok_cls, source="tests"),
            }
        )
        svc = PlugService(cfg, registry=registry)
        t_hang = resolve_plug(cfg, "Hung Plug")
        t_ok = resolve_plug(cfg, "Good Plug")
        assert t_hang is not None and t_ok is not None
        try:
            for _ in range(MAX_INFLIGHT_PER_DRIVER):
                assert svc.state(t_hang).on is None
            assert "driver busy" in (svc.state(t_hang).detail or "")
            # Isolation is per driver name and shared across service instances,
            # so the sidecar and the scheduler see the same four slots.
            other = PlugService(cfg, registry=registry)
            assert "driver busy" in (other.state(t_hang).detail or "")
            # The healthy driver answers promptly, untouched.
            assert svc.state(t_ok).on is True
        finally:
            gate.set()


def test_plug_commands_are_exactly_power() -> None:
    assert PLUG_COMMANDS == {"power on": True, "power off": False}


def test_back_to_back_calls_never_see_a_stale_busy_slot() -> None:
    """A slot is free the moment result() returns, so a tight loop never trips the cap."""
    from govee_cli.plugs import service as service_mod

    seen: list[BaseException] = []
    for _ in range(200):
        try:
            service_mod._run_with_deadline("stale-slot-probe", lambda: 1, 2.0)
        except service_mod._DriverBusy as exc:  # pragma: no cover - the bug
            seen.append(exc)
    assert seen == []
    assert service_mod._INFLIGHT.get("stale-slot-probe", 0) == 0


class TestReadbackSettle:
    """A cloud may report the old relay state for a few seconds after a command."""

    def _flipping_registry(self, name: str, reads: list[bool | None]) -> DriverRegistry:
        seq = list(reads)

        class _Driver:
            api_version = 1

            def __init__(self, ctx: Any) -> None:
                pass

            def turn_on(self, plug: Any) -> None:
                pass

            def turn_off(self, plug: Any) -> None:
                pass

            def get_state(self, plug: Any) -> PlugState:
                return PlugState(on=seq.pop(0) if len(seq) > 1 else seq[0])

        _Driver.name = name  # type: ignore[attr-defined]
        return DriverRegistry(loaded={name: LoadedDriver(name=name, cls=_Driver, source="t")})

    def test_stale_readback_is_reread_until_it_agrees(
        self, driver_name: str, _no_plug_readback_settle_sleep: list[float]
    ) -> None:
        reg = self._flipping_registry(driver_name, [True, True, False])
        svc, target, _ = build_service(driver_name, registry=reg)
        result = svc.power(target, False, source="cli")
        assert (result.ok, result.state.on) == (True, False)
        assert _no_plug_readback_settle_sleep == [1.5, 2.5]

    def test_agreeing_readback_is_not_reread(
        self, driver_name: str, _no_plug_readback_settle_sleep: list[float]
    ) -> None:
        svc, target, _ = build_service(driver_name, on=True)
        assert svc.power(target, True, source="cli").state.on is True
        assert _no_plug_readback_settle_sleep == []

    def test_persistent_contradiction_is_reported_as_read(
        self, driver_name: str, _no_plug_readback_settle_sleep: list[float]
    ) -> None:
        svc, target, _ = build_service(driver_name, on=True)
        result = svc.power(target, False, source="cli")
        assert (result.ok, result.state.on) == (True, True)  # the truth, not the wish
        assert _no_plug_readback_settle_sleep == [1.5, 2.5, 3.0]


def test_offline_plug_reading_is_unknown_not_its_stale_value(driver_name: str) -> None:
    svc, target, _ = build_service(
        driver_name, state_result=PlugState(on=True, online=False)
    )
    state = svc.state(target)
    assert (state.on, state.online) == (None, False)
    assert state.detail == "offline (last reported on)"
