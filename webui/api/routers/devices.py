"""Device routes: discovery, info, state, and the four basic controls.

Basic control goes through ``_apply_v2_command`` / ``_apply_http_command`` — the
same functions ``group run`` uses — so an API command and a CLI command produce
byte-identical requests. Unregistered models fall back to the BLE path.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request

from govee_cli import ledger
from govee_cli.commands.group import _apply_http_command, _apply_v2_command
from govee_cli.config import DeviceConfig, GoveeConfig
from govee_cli.http import GoveeHTTP
from govee_cli.plugs.service import PlugTarget, resolve_plug
from govee_cli.transport import CLOUD_V1, CLOUD_V2

from ..deps import (
    Resolved,
    apply_echo,
    get_client_async,
    get_config,
    get_plug_service,
    invalidate_plug_state,
    invalidate_state,
    normalize_state,
    overlay_active_mode,
    read_plug_state,
    read_plug_states,
    read_state,
    record_write,
    resolve_ref,
    run_blocking,
    unknown_plug_state,
)
from ..errors import bad_gateway, bad_request
from ..schemas import (
    ActiveModeSetRequest,
    BrightnessRequest,
    ColorRequest,
    DeviceDetailOut,
    DeviceListOut,
    DiscoverRequest,
    PowerRequest,
    TemperatureRequest,
)

router = APIRouter()


@router.get("/devices", response_model=DeviceListOut)
async def list_devices(request: Request) -> dict[str, Any]:
    """Config registry entries with last-known state (TTL-cached, errors tolerated).

    Kind is decided before ``resolve_ref``: a configured plug deliberately
    raises there ("only supports power"), and letting that escape would blank
    the whole grid over one socket. Plug states are read through their own
    cache keys and, when uncached, concurrently — see ``read_plug_states``.
    """
    cfg = await run_blocking(get_config)
    ordered = sorted(cfg.devices.items())
    entries: list[dict[str, Any] | None] = [None] * len(ordered)
    plug_rows: list[tuple[int, str, DeviceConfig, PlugTarget]] = []

    for index, (mac, dev_cfg) in enumerate(ordered):
        if dev_cfg.kind == "plug":
            plug_target = resolve_plug(cfg, mac)
            if plug_target is None:  # pragma: no cover - key came from cfg.devices
                entries[index] = _plug_summary(
                    mac, dev_cfg, unknown_plug_state("plug is not configured correctly")
                )
            else:
                plug_rows.append((index, mac, dev_cfg, plug_target))
            continue

        target = resolve_ref(cfg, mac)
        try:
            raw = await read_state(request, target)
            state = apply_echo(request, target, normalize_state(target, raw))
            state = overlay_active_mode(target, state)
        except Exception:
            # One offline device must not blank the console's device grid.
            state = {}
        entries[index] = _light_summary(mac, dev_cfg, target, state)

    if plug_rows:
        service, registry = await get_plug_service(request, cfg)
        shown = await read_plug_states(
            request, service, registry, [row[3] for row in plug_rows]
        )
        for index, mac, dev_cfg, plug_target in plug_rows:
            entries[index] = _plug_summary(
                mac, dev_cfg, shown[plug_target.device_id]
            )

    return {"devices": [entry for entry in entries if entry is not None]}


def _light_summary(
    mac: str, dev_cfg: DeviceConfig, target: Resolved, state: dict[str, Any]
) -> dict[str, Any]:
    return {
        "ref": dev_cfg.name or mac,
        "id": mac,
        "model": dev_cfg.model or None,
        "name": dev_cfg.name,
        "kind": "light",
        "transport": target.transport,
        "driver": None,
        "online": state.get("online"),
        "power": state.get("power"),
        "brightness": state.get("brightness"),
        "color": state.get("color"),
        "color_temp_k": state.get("color_temp_k"),
        "active": state.get("active"),
        "plug_state": None,
    }


def _plug_summary(
    mac: str, dev_cfg: DeviceConfig, shown: dict[str, Any]
) -> dict[str, Any]:
    """A plug row: identity, driver and the provenance-carrying state block.

    The light-only fields stay null by construction. In particular ``power``
    is null here: ``plug_state.on`` is the only value with an
    ``assumed_from_ledger`` flag beside it, and a duplicate without that flag
    could be rendered as measured state (the bug the ledger exists to stop).
    """
    return {
        "ref": dev_cfg.name or mac,
        "id": mac,
        "model": dev_cfg.model or None,
        "name": dev_cfg.name,
        "kind": "plug",
        "transport": "plug",
        "driver": dev_cfg.driver,
        "online": shown.get("online"),
        "power": None,
        "brightness": None,
        "color": None,
        "color_temp_k": None,
        "active": None,
        "plug_state": shown,
    }


def _plug_detail(
    mac: str, dev_cfg: DeviceConfig, shown: dict[str, Any]
) -> dict[str, Any]:
    return {**_plug_summary(mac, dev_cfg, shown), "capabilities": None}


def _light_detail(state: dict[str, Any]) -> dict[str, Any]:
    """A light's detail block: the normalised state plus the summary fields."""
    return {**state, "kind": "light", "driver": None, "plug_state": None}


@router.post("/devices/discover")
async def discover(request: Request, body: DiscoverRequest) -> dict[str, Any]:
    """Scan the v2 cloud for devices; ``sync=false`` serves the local registry."""
    cfg = await run_blocking(get_config)
    if not body.sync:
        # This is the cloud-discovery view. A plug is not discoverable through
        # the v2 light API (`scan-http` registers none and points at `plug
        # scan`), and `_registry_entry`'s light transport would mislabel it.
        return {
            "devices": [
                _registry_entry(cfg, mac)
                for mac, device in sorted(cfg.devices.items())
                if device.kind == "light"
            ]
        }

    client = await get_client_async(request)
    found = await run_blocking(client.get_devices)
    registered_ids = {mac.upper() for mac in cfg.devices}
    devices = []
    for dev in found:
        devices.append({
            "id": dev.device_id,
            "model": dev.sku,
            "name": dev.name,
            "transport": _transport_for_model(dev.sku),
            "registered": dev.device_id.upper() in registered_ids,
            "capabilities": [c.instance for c in dev.capabilities],
        })
    return {"devices": devices}


def _registry_entry(cfg: GoveeConfig, mac: str) -> dict[str, Any]:
    dev_cfg = cfg.devices[mac]
    return {
        "id": mac,
        "model": dev_cfg.model or None,
        "name": dev_cfg.name,
        "transport": _transport_for_model(dev_cfg.model),
        "registered": True,
        "capabilities": [],
    }


def _transport_for_model(model: str | None) -> str:
    from govee_cli.transport import transport_for

    return transport_for(model)


@router.get("/devices/{ref}", response_model=DeviceDetailOut)
async def get_device(request: Request, ref: str) -> dict[str, Any]:
    """Full device record: identity, normalised state and capability block."""
    return await _device_state(request, ref)


@router.get("/devices/{ref}/state", response_model=DeviceDetailOut)
async def get_device_state(request: Request, ref: str) -> dict[str, Any]:
    """Normalised state per WEBUI_SPEC.md §4."""
    return await _device_state(request, ref)


@router.delete("/devices/{ref}/active-mode", status_code=204)
async def delete_active_mode(request: Request, ref: str) -> None:
    """The manual "that is not what I see" reset — clears the ledger entry.

    No replacement write happens: the next read reports mode=unknown (§3.6
    rule 5) rather than a guessed "basic", per the never-claim-what-you-don't-
    know rule the whole ledger is built on.
    """
    cfg = await run_blocking(get_config)
    target = resolve_ref(cfg, ref)
    await run_blocking(ledger.clear_mode, target.device_id)


@router.put("/devices/{ref}/active-mode")
async def set_active_mode(
    request: Request, ref: str, body: ActiveModeSetRequest
) -> dict[str, Any]:
    """Correct the ledger's record of what a device is doing — see §3.6/§10.2.

    Unlike every other write route in this file, this one sends **no** device
    command. The ledger can be wrong (stale after phone-app interference, or
    honestly "unknown" because nothing was ever recorded) and the fix for
    that is a bookkeeping correction, not a light command — a route that
    quietly commanded the device here would make the ledger lie in the other
    direction, which is the exact bug it exists to prevent. The state read
    below is only to build the merged response the caller asked for so it
    doesn't need a second round trip; it is not a verification step.
    """
    cfg = await run_blocking(get_config)
    target = resolve_ref(cfg, ref)
    raw = await read_state(request, target)
    state = apply_echo(request, target, normalize_state(target, raw))

    payload = body.payload
    if body.mode == "basic" and not payload:
        # Snapshot the colour the cloud currently reports, so this correction
        # can later be *dis*proved.
        #
        # `_basic_confidence` reads an empty payload as "nothing to diverge
        # from, confirmed by default", which is right for a bare power-on we
        # issued ourselves — we set nothing else, so there is nothing to check.
        # It is wrong for a correction, where the claim is the user's, not
        # ours: with no payload the entry would read "confirmed" forever and
        # could never notice the light being changed from the Govee app
        # afterwards. Recording the live colour means it still reads
        # "confirmed" now and flips to "external" the moment reality moves,
        # which is the whole point of computing confidence at read time.
        #
        # Colour and temp are mutually exclusive on these models, and the
        # cloud reports both honestly, so whichever one is live is the right
        # thing to store.
        live_rgb = (state.get("color") or {}).get("rgb")
        if live_rgb:
            payload = {"color_rgb": list(live_rgb)}
        elif state.get("color_temp_k"):
            payload = {"color_temp_k": state["color_temp_k"]}

    await run_blocking(
        ledger.record_mode, target.device_id, body.mode, body.label, payload, "webui"
    )
    return _light_detail(overlay_active_mode(target, state))


async def _device_state(request: Request, ref: str) -> dict[str, Any]:
    cfg = await run_blocking(get_config)
    plug = resolve_plug(cfg, ref)
    if plug is not None:
        service, registry = await get_plug_service(request, cfg)
        shown = await read_plug_state(request, service, registry, plug)
        return _plug_detail(plug.device_id, plug.config, shown)

    target = resolve_ref(cfg, ref)
    raw = await read_state(request, target)
    state = apply_echo(request, target, normalize_state(target, raw))
    state = overlay_active_mode(target, state)
    return _light_detail(state)


@router.put("/devices/{ref}/power", response_model=DeviceDetailOut)
async def set_power(request: Request, ref: str, body: PowerRequest) -> dict[str, Any]:
    cfg = await run_blocking(get_config)
    plug = resolve_plug(cfg, ref)
    if plug is not None:
        return await _plug_power(request, cfg, plug, body.on)
    return await _basic_control(request, ref, "power", "on" if body.on else "off")


async def _plug_power(
    request: Request, cfg: GoveeConfig, plug: PlugTarget, on: bool
) -> dict[str, Any]:
    """One plug power write through the service, then the fresh display block.

    ``ok`` means the driver accepted the command; the block returned is the
    follow-up read, which may still be unknown. The cache entry is dropped
    either way: a failed command changed nothing we can vouch for, and a stale
    "on" from before the attempt would be worse than a fresh unknown.
    """
    service, registry = await get_plug_service(request, cfg)
    result = await asyncio.to_thread(service.power, plug, on, source="webui")
    invalidate_plug_state(request, plug)
    if not result.ok:
        label = plug.config.name or plug.device_id
        raise bad_gateway(
            result.error or f"could not turn {label} {'on' if on else 'off'}"
        )
    shown = await read_plug_state(request, service, registry, plug)
    return _plug_detail(plug.device_id, plug.config, shown)


@router.put("/devices/{ref}/brightness")
async def set_brightness(request: Request, ref: str,
                         body: BrightnessRequest) -> dict[str, Any]:
    return await _basic_control(request, ref, "brightness", str(body.value))


@router.put("/devices/{ref}/color")
async def set_color(request: Request, ref: str, body: ColorRequest) -> dict[str, Any]:
    return await _basic_control(request, ref, "color", body.hex)


@router.put("/devices/{ref}/temperature")
async def set_temperature(request: Request, ref: str,
                          body: TemperatureRequest) -> dict[str, Any]:
    cfg = await run_blocking(get_config)
    target = resolve_ref(cfg, ref)
    spec = target.spec
    if spec and not spec.temp_min <= body.kelvin <= spec.temp_max:
        raise bad_request(
            f"Kelvin must be {spec.temp_min}-{spec.temp_max} for {spec.model}, "
            f"got {body.kelvin}."
        )
    return await _basic_control(request, ref, "temp", str(body.kelvin))


async def _basic_control(request: Request, ref: str, verb: str,
                         arg: str) -> dict[str, Any]:
    """Apply one of the four basic verbs and return the post-change state."""
    cfg = await run_blocking(get_config)
    target = resolve_ref(cfg, ref)
    cmd = f"{verb} {arg}"

    if target.transport == CLOUD_V2:
        client = await get_client_async(request)
        await run_blocking(_apply_v2_command, client, target.device_id, target.sku, cmd)
    elif target.transport == CLOUD_V1:
        await run_blocking(_apply_v1_command, target, cmd)
    else:
        await run_blocking(_apply_ble_command, target, cmd)

    # The cloud's state read lags behind its write endpoint; remember what we
    # commanded so reads (including this one) report intent until it catches up.
    record_write(request, target, _echo_fields(verb, arg))
    # Same mode-selection rules as the CLI's power/color/temp/brightness
    # commands (§3.3) — a basic control always ends any running scene/DIY/
    # music the device might have been showing, except brightness alone,
    # which is a live modifier compatible with a running scene (§3.5).
    _record_ledger_mode(target, verb, arg)
    invalidate_state(request, target)
    raw = await read_state(request, target)
    state = apply_echo(request, target, normalize_state(target, raw))
    return _light_detail(overlay_active_mode(target, state))


def _record_ledger_mode(target: Resolved, verb: str, arg: str) -> None:
    if verb == "power":
        if arg == "on":
            ledger.record_mode(target.device_id, "basic", None, None, source="webui")
        else:
            ledger.record_mode(target.device_id, "off", None, None, source="webui")
    elif verb == "color":
        digits = arg.upper().lstrip("#")
        rgb = [int(digits[i:i + 2], 16) for i in (0, 2, 4)]
        ledger.record_mode(
            target.device_id, "basic", None, {"color_rgb": rgb}, source="webui"
        )
    elif verb == "temp":
        ledger.record_mode(
            target.device_id, "basic", None, {"color_temp_k": int(arg)}, source="webui"
        )
    # brightness: intentionally no ledger write — §3.5 treats a brightness-only
    # change as a live modifier compatible with a running scene, not a mode-
    # ending action.


def _echo_fields(verb: str, arg: str) -> dict[str, Any]:
    """Commanded state as a normalised-state overlay for :class:`WriteEcho`.

    colorRgb and colorTemperatureK are mutually exclusive on the hardware —
    setting one zeroes the other — so each command clears its counterpart.
    """
    if verb == "power":
        return {"power": arg == "on"}
    if verb == "brightness":
        return {"brightness": int(arg)}
    if verb == "color":
        digits = arg.upper().lstrip("#")
        hex_value = f"#{digits}"
        rgb = [int(digits[i:i + 2], 16) for i in (0, 2, 4)]
        return {"color": {"hex": hex_value, "rgb": rgb}, "color_temp_k": None}
    if verb == "temp":
        return {"color_temp_k": int(arg), "color": None}
    return {}


def _apply_v1_command(target: Resolved, cmd: str) -> None:
    _apply_http_command(GoveeHTTP(), target.device_id, target.sku, cmd)


def _apply_ble_command(target: Resolved, cmd: str) -> None:
    from govee_cli.ble import GoveeBLE
    from govee_cli.commands._common import Target
    from govee_cli.commands.group import _parse_inline_command

    parsed = _parse_inline_command(cmd, device_model=target.model)
    if parsed is None:
        raise bad_request(f"Unknown command: {cmd}")
    ble_target = Target(target.device_id, target.model, target.transport, target.config)
    adapter = target.config.default_adapter or "hci0"
    timeout = target.config.default_timeout

    async def execute() -> None:
        async with GoveeBLE(ble_target.ble_mac, adapter=adapter, timeout=timeout) as cl:
            await cl.execute(parsed)

    asyncio.run(execute())
