"""The ``govee`` plug driver: Govee sockets through the v2 cloud API.

Settled on real hardware 2026-12-02: the plug is an H5083 with cloud id
``16:DA:7C:E8:B1:18:F2:9C``, cloud ``type`` ``devices.types.socket``, and one
capability — ``powerSwitch`` under ``devices.capabilities.on_off``.
``/device/state`` reports it as ``0``/``1`` and that readback matches the relay
in both directions.

Three properties carry weight:

- **No second network path.** This driver wraps :class:`GoveeHTTPv2` and calls
  its existing methods. The request meter hooks ``GoveeHTTPv2._request``, which
  is the one point the sidecar's singleton, the scheduler's per-firing client
  and every CLI invocation share; a private ``requests`` call here would be
  invisible to it.
- **Lazy construction.** ``GoveeHTTPv2()`` loads the config and demands an API
  key, so building it in ``__init__`` would make merely constructing a driver
  (registry discovery, ``plug drivers``) a config-and-credential operation.
  It is built on the first call instead.
- **``powerSwitch`` is a bool only for the wire values.** ``""``, a missing key
  or an unexpected shape is ``on=None`` — unknown, never ``off``. ``online`` is
  reported only when the state carries a real bool.
"""

from __future__ import annotations

import threading

from govee_cli.http_v2 import GoveeHTTPv2
from govee_cli.plugs.driver import (
    DiscoveredPlug,
    DriverContext,
    DriverError,
    PlugRef,
    PlugState,
)

#: The cloud ``type`` that makes a device a plug. Discovery is by this, not by
#: SKU: the SKU list changes with every product Govee ships, the type does not.
SOCKET_TYPE = "devices.types.socket"

_ON = 1
_OFF = 0


class GoveePlugDriver:
    """Govee plugs over cloud v2.

    One instance is created per process by
    :func:`govee_cli.plugs.registry.instantiate`, so the lazily built client is
    shared by every call in that process. Per-plug configuration arrives on the
    :class:`PlugRef`; this driver needs no per-plug options — the config key is
    the cloud id and ``PlugRef.model`` is the SKU.
    """

    name = "govee"
    api_version = 1

    def __init__(self, ctx: DriverContext) -> None:
        self._ctx = ctx
        self._client: GoveeHTTPv2 | None = None
        self._client_lock = threading.Lock()

    # -- the one seam ------------------------------------------------------

    def _v2(self) -> GoveeHTTPv2:
        """The process-wide client, built on first use.

        Constructed under a lock: two threads (the sidecar and a scheduler
        firing) that both discover the driver must not each build a client, or
        a cached token/session would silently double.
        """
        with self._client_lock:
            if self._client is None:
                try:
                    self._client = GoveeHTTPv2()
                except Exception as exc:
                    raise DriverError(
                        f"could not create the Govee cloud client: {exc}"
                    ) from exc
            return self._client

    @staticmethod
    def _label(plug: PlugRef) -> str:
        return plug.name or plug.device_id

    # -- driver interface --------------------------------------------------

    def turn_on(self, plug: PlugRef) -> None:
        self._control(plug, True)

    def turn_off(self, plug: PlugRef) -> None:
        self._control(plug, False)

    def _control(self, plug: PlugRef, on: bool) -> None:
        client = self._v2()
        try:
            if on:
                client.turn_on(plug.model, plug.device_id)
            else:
                client.turn_off(plug.model, plug.device_id)
        except Exception as exc:
            raise DriverError(
                f"Govee cloud command to turn '{self._label(plug)}' "
                f"{'on' if on else 'off'} failed: {exc}"
            ) from exc

    def get_state(self, plug: PlugRef) -> PlugState:
        client = self._v2()
        try:
            raw = client.get_state(plug.model, plug.device_id)
        except Exception as exc:
            raise DriverError(
                f"could not read Govee plug '{self._label(plug)}' state: {exc}"
            ) from exc

        if not isinstance(raw, dict):
            return PlugState(on=None, detail="Govee cloud returned no readable state")

        on = self._map_power_switch(raw.get("powerSwitch"))

        online_raw = raw.get("online")
        online = online_raw if isinstance(online_raw, bool) else None

        detail: str | None = None
        if on is None:
            detail = (
                "Govee cloud returned no readable powerSwitch"
                if "powerSwitch" in raw
                else "Govee cloud state did not include powerSwitch"
            )
        return PlugState(on=on, online=online, detail=detail)

    @staticmethod
    def _map_power_switch(value: object) -> bool | None:
        """``1``/``0`` -> ``True``/``False``; anything else is unknown.

        ``bool`` is excluded before the int comparison on purpose: ``True == 1``
        in Python, and an unexpected JSON boolean is not the integer the API
        documents. Guessing from it would turn an unknown into a claim.
        """
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        if value == _ON:
            return True
        if value == _OFF:
            return False
        return None

    def discover(self) -> list[DiscoveredPlug]:
        """Every socket on the account, keyed the way the config keys plugs."""
        client = self._v2()
        try:
            devices = client.get_devices()
        except Exception as exc:
            raise DriverError(f"could not list Govee cloud devices: {exc}") from exc

        found: list[DiscoveredPlug] = []
        for device in devices:
            if (device.type or "") != SOCKET_TYPE:
                continue
            device_id = (device.device_id or "").strip().upper()
            if not device_id:
                # Without an id there is nothing a configured plug could later
                # be matched to, so it is not a candidate.
                continue
            name = device.name.strip() if device.name else None
            found.append(
                DiscoveredPlug(
                    device_id=device_id,
                    name=name or None,
                    model=(device.sku or "").strip().upper(),
                    options={},
                )
            )
        return found
