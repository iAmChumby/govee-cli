"""The plug service — the only place that calls a driver method.

CLI, sidecar, scheduler, groups and room restore all reach a plug through
:class:`PlugService`. Keeping that funnel narrow is what makes two guarantees
possible at once:

- **Every call has a deadline.** A driver is arbitrary user code (a drop-in
  file or a pip-installed package) and may hang on a socket forever. Each
  driver name owns a ``ThreadPoolExecutor(max_workers=MAX_INFLIGHT_PER_DRIVER)``
  and every call is ``future.result(timeout=...)``. Python cannot kill a
  thread, so a timed-out call keeps its worker — and its in-flight slot —
  until the driver actually returns. That is deliberate: the count is "calls
  still running", not "calls we stopped waiting for". When all four slots are
  taken, a new call fails fast instead of queueing behind them, so a hung
  driver can never delay another driver's plugs.
- **An unknown state never becomes ``off``.** A timeout, a driver error, a
  driver that did not load, or a result that is not a :class:`PlugState` with a
  real bool all report ``on=None``. :meth:`PlugService.display_state` may then
  offer the ledger's last commanded value, but labels it
  ``assumed_from_ledger`` and never presents it as measured state.

Pools and counters are keyed by driver **name** and live at module level, so the
sidecar's service and each scheduler firing share one view of a driver's
isolation within the process. Driver *instances* are cached per service.

On a successful ``turn_on``/``turn_off`` the service writes the same ledger
entry lights use (``basic`` / ``off``), then reads state back. A ledger failure
is logged and swallowed: the plug command already succeeded, and bookkeeping
must never turn that into an error.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, TypeVar

import structlog

from govee_cli import ledger
from govee_cli.config import DeviceConfig, GoveeConfig
from govee_cli.plugs.driver import (
    DiscoveredPlug,
    DriverError,
    PlugDriver,
    PlugRef,
    PlugState,
)
from govee_cli.plugs.registry import DriverRegistry, instantiate

logger = structlog.get_logger(__name__)

# Four is small enough that a single hung driver burns few threads and large
# enough that a dashboard polling one plug does not trip over itself.
MAX_INFLIGHT_PER_DRIVER = 4
DEFAULT_TIMEOUT_S = 10.0

BUSY_DETAIL = f"driver busy: {MAX_INFLIGHT_PER_DRIVER} calls still running"

# A cloud can report the old relay state for a few seconds after accepting a
# command (the Govee H5083 spike, 2026-12-02, read back the new state ~4s after
# a turn_off). A readback that contradicts the command is re-read after these
# pauses before it is believed; a readback that agrees, or is unknown, is not.
READBACK_SETTLE_DELAYS_S: tuple[float, ...] = (1.5, 2.5, 3.0)
_sleep: Callable[[float], None] = time.sleep

#: The commands a plug supports. Anything else is a light-only command.
PLUG_COMMANDS: dict[str, bool] = {"power on": True, "power off": False}

#: What a rule targeting a plug may say instead. One wording, used by the CLI
#: validator, the sidecar validator and the firing path — a rule file edited by
#: hand must fail with the same sentence it would have been saved with.
PLUG_RULE_COMMAND_ERROR = "a plug rule takes 'power on' or 'power off'"


def normalise_plug_command(command: str | None) -> str:
    """``"  Power   OFF "`` -> ``"power off"``; the form ``PLUG_COMMANDS`` keys use.

    Whitespace and case carry no meaning in a rule command, for plugs or lights
    (the light path lowercases its verb too). Normalising here, once, keeps save
    validation and firing agreed on what a command is.
    """
    return " ".join((command or "").split()).lower()


def validate_plug_rule(
    cfg: GoveeConfig, device: str | None, command: str
) -> str | None:
    """The save-time rule for a plug target: error text, or ``None``.

    ``None`` means "nothing to say": the device is not a configured plug, so the
    light validation (elsewhere, unchanged) owns it. A plug's rule must carry one
    of :data:`PLUG_COMMANDS` — a brightness or colour rule against a relay is a
    mistake worth catching at save, not at 05:00.
    """
    if resolve_plug(cfg, device) is None:
        return None
    if normalise_plug_command(command) in PLUG_COMMANDS:
        return None
    return PLUG_RULE_COMMAND_ERROR


_T = TypeVar("_T")


@dataclass(frozen=True)
class PlugTarget:
    """A config entry resolved as a plug.

    ``device_id`` is the config key verbatim — the identity the ledger and every
    stored reference use. ``ref`` is what a driver sees.
    """

    device_id: str
    config: DeviceConfig
    ref: PlugRef


@dataclass(frozen=True)
class PowerResult:
    """The outcome of an on/off call.

    ``ok`` means the driver's turn_on/turn_off returned normally; it is *not* a
    claim that the relay moved. ``state`` is the follow-up read, which may
    still be unknown (``on=None``) — "commanded on, state unread".
    """

    ok: bool
    state: PlugState
    error: str | None


class _DriverBusy(Exception):
    """Every worker for this driver is still running a previous call."""


class _DeadlineExceeded(Exception):
    """The call did not return before its deadline."""

    def __init__(self, timeout_s: float) -> None:
        super().__init__(f"timed out after {timeout_s}s")
        self.timeout_s = timeout_s


# Per-driver-name process state. Guarded by one lock: the check-then-submit and
# the counter bookkeeping must be atomic, or two threads can both see three
# in-flight calls and both submit a fifth.
_POOL_LOCK = threading.Lock()
_EXECUTORS: dict[str, concurrent.futures.ThreadPoolExecutor] = {}
_INFLIGHT: dict[str, int] = {}


def _release_locked(driver_name: str) -> None:
    """Decrement a driver's in-flight count. Caller holds ``_POOL_LOCK``."""
    remaining = _INFLIGHT.get(driver_name, 1) - 1
    if remaining <= 0:
        _INFLIGHT.pop(driver_name, None)
    else:
        _INFLIGHT[driver_name] = remaining


def _release(driver_name: str) -> None:
    """Called when a submitted call actually finishes, including after a timeout."""
    with _POOL_LOCK:
        _release_locked(driver_name)


def _run_with_deadline(
    driver_name: str, call: Callable[[], _T], timeout_s: float
) -> _T:
    """Run ``call`` on the driver's own pool, waiting at most ``timeout_s``.

    Raises:
        _DriverBusy: all ``MAX_INFLIGHT_PER_DRIVER`` slots are still running.
        _DeadlineExceeded: the call outlived its deadline.
    """
    with _POOL_LOCK:
        if _INFLIGHT.get(driver_name, 0) >= MAX_INFLIGHT_PER_DRIVER:
            raise _DriverBusy(driver_name)
        executor = _EXECUTORS.get(driver_name)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=MAX_INFLIGHT_PER_DRIVER,
                thread_name_prefix=f"govee-plug-{driver_name}",
            )
            _EXECUTORS[driver_name] = executor
        _INFLIGHT[driver_name] = _INFLIGHT.get(driver_name, 0) + 1

        def guarded() -> _T:
            # Release inside the worker, before the result is published: a
            # done-callback runs after future.result() has already returned,
            # so back-to-back callers could see a slot that is really free as
            # still busy. A timed-out call still holds its slot until it returns.
            try:
                return call()
            finally:
                _release(driver_name)

        try:
            future = executor.submit(guarded)
        except BaseException:
            _release_locked(driver_name)
            raise

    try:
        return future.result(timeout=timeout_s)
    except concurrent.futures.TimeoutError:
        # On 3.11 this alias is also the builtin TimeoutError a driver may
        # raise itself, which arrives with the future already completed.
        if future.done():
            raised = future.exception()
            if raised is not None:
                raise
        raise _DeadlineExceeded(timeout_s) from None


def _reason(exc: BaseException) -> str:
    """A user-facing reason for an unknown state, never empty."""
    return str(exc) or type(exc).__name__


def resolve_plug(cfg: GoveeConfig, ref: str | None) -> PlugTarget | None:
    """Resolve ``ref`` to a configured plug, or ``None``.

    Matching is the config's own rule — exact key, then key case-insensitively,
    then device name case-insensitively — restricted to ``kind == "plug"``.
    The reference's *shape* is never inspected: Govee plug ids look like MAC
    addresses, and treating that shape as meaning anything is exactly the bug
    this function exists to avoid. ``None`` means "not a configured plug",
    never "probably a light": callers must not use this to route lights.
    """
    if not ref:
        return None

    device: DeviceConfig | None = cfg.devices.get(ref)
    device_id = ref
    if device is None:
        lowered = ref.lower()
        for key, candidate in cfg.devices.items():
            if key.lower() == lowered:
                device_id, device = key, candidate
                break
    if device is None:
        lowered = ref.lower()
        for key, candidate in cfg.devices.items():
            if candidate.name and candidate.name.lower() == lowered:
                device_id, device = key, candidate
                break
    if device is None or device.kind != "plug":
        return None

    return PlugTarget(
        device_id=device_id,
        config=device,
        ref=PlugRef(
            device_id=device_id,
            name=device.name,
            model=device.model,
            options=device.driver_options,
        ),
    )


def merge_discovered(cfg: GoveeConfig, found: DiscoveredPlug, driver: str) -> bool:
    """Merge one discovered plug into ``cfg``, returning True iff it changed.

    Discovery yields candidates; this is the rule that turns one into a device
    or refreshes an existing entry, and it mirrors ``scan_http``'s cloud merge:
    the account owns the name and model, the user owns everything else.

    - A new key becomes a ``kind == "plug"`` entry with this driver and a
      **copy** of the discovered options, so a caller mutating its own dict
      cannot change the config behind it.
    - An existing plug keeps its ``driver``, its ``driver_options`` and every
      other field (calibration, static MAC, groups). A plug renamed in the
      Govee app and rescanned updates its name in place; an empty discovered
      name never erases the local one.
    - An existing **light** is refused and left untouched: a cloud id collision
      between a light and a socket is not something discovery may resolve by
      rewriting the user's light into a plug.
    """
    key = found.device_id
    existing = cfg.devices.get(key)

    if existing is None:
        cfg.devices[key] = DeviceConfig(
            model=found.model,
            name=found.name or None,
            kind="plug",
            driver=driver,
            driver_options=dict(found.options),
        )
        return True

    if existing.kind == "light":
        return False

    name = found.name if found.name and found.name.strip() else existing.name
    if existing.name == name and existing.model == found.model:
        return False

    cfg.devices[key] = replace(existing, name=name, model=found.model)
    return True


class PlugService:
    """Call a plug's driver under a deadline, and record what succeeded."""

    def __init__(
        self, cfg: GoveeConfig, *, registry: DriverRegistry | None = None
    ) -> None:
        self.cfg = cfg
        self._registry = registry
        self._drivers: dict[str, PlugDriver] = {}
        self._drivers_lock = threading.Lock()

    # -- internals ---------------------------------------------------------

    def _driver_name(self, target: PlugTarget) -> str:
        """The config's driver name, or a clear error when it is absent."""
        name = target.config.driver
        if not name:
            raise DriverError(f"plug '{target.device_id}' has no driver configured")
        return name

    def _driver(self, target: PlugTarget) -> PlugDriver:
        """The cached driver instance for this target's driver name."""
        name = self._driver_name(target)
        with self._drivers_lock:
            cached = self._drivers.get(name)
            if cached is not None:
                return cached
            driver = instantiate(name, self.cfg, registry=self._registry)
            self._drivers[name] = driver
            return driver

    def _timeout_for(self, driver_name: str) -> float:
        options = (self.cfg.plug_drivers or {}).get(driver_name) or {}
        raw = options.get("timeout_s", DEFAULT_TIMEOUT_S)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return DEFAULT_TIMEOUT_S

    def _call(self, driver_name: str, call: Callable[[], _T]) -> _T:
        return _run_with_deadline(driver_name, call, self._timeout_for(driver_name))

    # -- public API --------------------------------------------------------

    def power(
        self, target: PlugTarget, on: bool, *, source: ledger.Source
    ) -> PowerResult:
        """Turn a plug on or off, then read its state back.

        The return value distinguishes "the driver accepted the command" from
        "the plug is on": ``ok`` is the former, ``state.on`` the latter.
        """
        try:
            driver_name = self._driver_name(target)
            driver = self._driver(target)
            method = driver.turn_on if on else driver.turn_off
            self._call(driver_name, lambda: method(target.ref))
        except _DriverBusy:
            return PowerResult(
                ok=False,
                state=PlugState(on=None, detail=BUSY_DETAIL),
                error=BUSY_DETAIL,
            )
        except Exception as exc:
            reason = _reason(exc)
            return PowerResult(
                ok=False, state=PlugState(on=None, detail=reason), error=reason
            )

        # The command landed; record it exactly as lights do. A ledger failure
        # is bookkeeping, not the command.
        mode: ledger.Mode = "basic" if on else "off"
        try:
            ledger.record_mode(target.device_id, mode, None, None, source=source)
        except Exception as exc:  # record_mode's own contract is never-raise
            logger.warning(
                "plug.ledger.failed", device_id=target.device_id, error=str(exc)
            )

        readback = self.state(target)
        for delay in READBACK_SETTLE_DELAYS_S:
            if readback.on is None or readback.on is on:
                break
            _sleep(delay)
            readback = self.state(target)
        return PowerResult(ok=True, state=readback, error=None)

    def state(self, target: PlugTarget) -> PlugState:
        """Read a plug's state. Unreadable is ``on=None`` with a stated reason."""
        try:
            driver_name = self._driver_name(target)
            driver = self._driver(target)
            result = self._call(driver_name, lambda: driver.get_state(target.ref))
        except _DriverBusy:
            return PlugState(on=None, detail=BUSY_DETAIL)
        except Exception as exc:
            return PlugState(on=None, detail=_reason(exc))

        if not isinstance(result, PlugState):
            return PlugState(on=None, detail="driver returned an invalid state")
        if result.on is not True and result.on is not False and result.on is not None:
            return PlugState(on=None, detail="driver returned an invalid state")
        if result.online is False and result.on is not None:
            # A cloud reports the last value it heard from an offline plug.
            # That is history, not state: unknown, with the stale value named.
            last = "on" if result.on else "off"
            return PlugState(
                on=None, online=False, detail=f"offline (last reported {last})"
            )
        return result

    def display_state(self, target: PlugTarget) -> dict[str, Any]:
        """The state a surface should show, with its provenance made explicit.

        A measured bool wins outright. Otherwise the ledger's last *commanded*
        power is offered with ``assumed_from_ledger=True`` and the entry's
        timestamp — never silently substituted for state. Anything else is
        ``on=None``: unknown, not off.
        """
        live = self.state(target)
        shown: dict[str, Any] = {
            "on": live.on,
            "online": live.online,
            "detail": live.detail,
            "assumed_from_ledger": False,
            "ledger_at": None,
        }
        if live.on is not None:
            return shown

        entry = ledger.read_one(target.device_id)
        if entry is None or entry.mode not in ("basic", "off"):
            return shown
        shown["on"] = entry.mode == "basic"
        shown["assumed_from_ledger"] = True
        shown["ledger_at"] = entry.set_at
        return shown
