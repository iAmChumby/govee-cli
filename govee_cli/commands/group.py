"""group command — multi-device groups with BLE + HTTP support.

Groups may mix lights and plugs. Membership is partitioned by
``DeviceConfig.kind`` **before** any ``transport_for``/``Target``/BLE logic:
a Govee plug's id is MAC-shaped, so the light path would treat it as an
address. Plugs go only through ``PlugService``; power is the one command they
support, and plug calls run in parallel under the service's own deadlines.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING

import click

from govee_cli.ble import GoveeBLE
from govee_cli.ble.protocol import Command
from govee_cli.config import (
    DeviceConfig,
    GoveeConfig,
    load_config,
    resolve_device_ref,
    save_config,
)
from govee_cli.exceptions import DeviceNotConfigured, GoveeError
from govee_cli.http import GoveeHTTP, GoveeHTTPError
from govee_cli.plugs.service import (
    MAX_INFLIGHT_PER_DRIVER,
    PLUG_COMMANDS,
    PlugService,
    PlugTarget,
    PowerResult,
    resolve_plug,
)
from govee_cli.transport import CLOUD_V1, CLOUD_V2, transport_for

if TYPE_CHECKING:
    from govee_cli.http_v2 import GoveeHTTPv2


# The service refuses a fifth simultaneous call per driver ("driver busy").
# Its in-flight counter is decremented by a done-callback, which can run a
# moment after `future.result()` returns — so each group worker may briefly
# hold one finished call plus one new call. N workers can therefore occupy 2N
# service slots; two is the largest N that can never exceed four.
_GROUP_INFLIGHT_PER_DRIVER = max(1, MAX_INFLIGHT_PER_DRIVER // 2)


@click.group()
def group() -> None:
    """Manage and execute commands on device groups."""
    pass


@group.command()
@click.argument("name")
@click.option(
    "--devices", "--macs", required=True, help="Comma-separated device names or MAC addresses"
)
@click.option("--save/--no-save", default=True, help="Save to config (default: save)")
def add(name: str, devices: str, save: bool) -> None:
    """Create a group or add devices to an existing group."""
    cfg = load_config()

    refs = [r.strip() for r in devices.split(",") if r.strip()]
    if not refs:
        raise click.ClickException("No valid device references provided.")

    mac_list = []
    for ref in refs:
        try:
            mac, _ = resolve_device_ref(cfg, ref)
            mac_list.append(mac)
        except DeviceNotConfigured as e:
            raise click.ClickException(
                f"{e}. Add it with: govee-cli scan-http --sync"
            ) from e

    existing = cfg.groups.get(name, [])
    combined = list(dict.fromkeys(existing + mac_list))
    cfg.groups[name] = combined

    if save:
        save_config(cfg)

    click.echo(f"Group '{name}': {', '.join(combined)}")


@group.command(name="list")
def list_groups() -> None:
    """List all groups."""
    cfg = load_config()
    if not cfg.groups:
        click.echo("No groups defined.")
        return

    for name, macs in cfg.groups.items():
        click.echo(f"{name}: {', '.join(macs)}")


@group.command(name="state")
@click.argument("name")
def group_state(name: str) -> None:
    """Read state of all devices in a group without sending commands."""
    cfg = load_config()
    group_refs = cfg.groups.get(name)
    if not group_refs:
        raise click.ClickException(f"Group '{name}' not found.")

    from govee_cli.http_v2 import GoveeHTTPv2, GoveeV2Error

    v1_client = None
    v2_client_instance = None
    plug_service: PlugService | None = None
    all_ok = True

    for ref in group_refs:
        try:
            mac, dev_cfg = resolve_device_ref(cfg, ref)
        except DeviceNotConfigured:
            if ref.upper() in cfg.devices:
                mac = ref.upper()
                dev_cfg = cfg.devices[mac]
            else:
                click.echo(f"⚠️  '{ref}' — device not found, skipping")
                all_ok = False
                continue

        # Kind decides before transport: a plug id must never be handed to a
        # transport lookup, and a plug has no brightness/colour/temperature.
        if dev_cfg is not None and dev_cfg.kind == "plug":
            target = resolve_plug(cfg, mac)
            if target is None:
                click.echo(f"  ❌ {mac} — configured plug could not be resolved")
                all_ok = False
                continue
            if plug_service is None:
                plug_service = _plug_service(cfg)
            shown = plug_service.display_state(target)
            from govee_cli.commands.plug import _display_text

            if shown.get("assumed_from_ledger") or shown.get("on") is None:
                icon = "⚠️"
                all_ok = False
            else:
                icon = "✅" if shown["on"] else "⚪"
            label = target.config.name or target.device_id
            click.echo(f'  {icon} "{label}": {_display_text(shown)}')
            continue

        model = dev_cfg.model if dev_cfg else None
        label = dev_cfg.name if dev_cfg and dev_cfg.name else mac
        transport = transport_for(model)
        # transport_for(None) is BLE, so a cloud branch always has a model.
        cloud_model = model or ""

        if transport == CLOUD_V2:
            if v2_client_instance is None:
                v2_client_instance = GoveeHTTPv2()
            try:
                state = v2_client_instance.get_state(cloud_model, mac)
            except GoveeV2Error:
                click.echo(f"  ❌ {label} — offline or error")
                all_ok = False
                continue
            power = "on" if state.get("powerSwitch") == 1 else "off"
            click.echo(f"  {'✅' if power == 'on' else '⚪'} {label}")
            click.echo(
                f"     brightness={state.get('brightness', '?')}% "
                f"temp={state.get('colorTemperatureK', 0)}K"
            )
            rgb_int = state.get("colorRgb")
            if isinstance(rgb_int, int) and rgb_int > 0:
                click.echo(
                    f"     color=RGB({(rgb_int >> 16) & 0xFF},"
                    f"{(rgb_int >> 8) & 0xFF},{rgb_int & 0xFF})"
                )
            continue

        if transport == CLOUD_V1:
            if v1_client is None:
                v1_client = GoveeHTTP()
            try:
                state = v1_client.get_state(mac, cloud_model)
            except GoveeHTTPError:
                click.echo(f"  ❌ {label} — offline or error")
                all_ok = False
                continue
            power = state.get("powerState", "?")
            click.echo(f"  {'✅' if power == 'on' else '⚪'} {label}")
            click.echo(
                f"     brightness={state.get('brightness', '?')}% "
                f"temp={state.get('colorTem', 0)}K"
            )
            color_rgb = state.get("color", {})
            if color_rgb:
                click.echo(
                    f"     color=RGB({color_rgb.get('r', '?')},"
                    f"{color_rgb.get('g', '?')},{color_rgb.get('b', '?')})"
                )
            continue

        click.echo(f"  ⚠️  {label} [{model}] — no cloud state available, skipping")
        all_ok = False

    if not all_ok:
        raise SystemExit(1)


@group.command()
@click.argument("name")
@click.argument("command", type=str, nargs=-1, required=True)
@click.option("--adapter", default="hci0", help="Bluetooth adapter (BLE only)")
def run(name: str, command: tuple[str, ...], adapter: str) -> None:
    """Execute a command on all devices in a group.

    Example: govee-cli group living-room power on
    """
    cfg = load_config()
    group_refs = cfg.groups.get(name)
    if not group_refs:
        raise click.ClickException(f"Group '{name}' not found.")

    members = _resolve_group_members(cfg, group_refs)
    cmd_str = " ".join(command)
    # A plug supports exactly these two strings. Everything else is a
    # light-only command: it runs on lights and each plug is reported skipped.
    plug_on = PLUG_COMMANDS.get(cmd_str)

    results: dict[int, _MemberResult] = {}
    plug_work: list[tuple[int, PlugTarget]] = []
    for index, member in enumerate(members):
        # Partition by kind before `transport_for` — see the module docstring.
        if member.device_cfg is not None and member.device_cfg.kind == "plug":
            target = resolve_plug(cfg, member.device_id)
            if target is None:
                results[index] = _MemberResult(
                    ok=False, message="configured plug could not be resolved"
                )
            elif plug_on is None:
                results[index] = _MemberResult(
                    ok=True,
                    skipped=True,
                    message=(
                        f'skipped "{_plug_label(target)}": '
                        f"a plug only supports power"
                    ),
                )
            else:
                plug_work.append((index, target))
            continue

    if plug_work:
        if plug_on is None:  # pragma: no cover - unreachable: work only exists with a command
            raise click.ClickException("internal error: plug work without a power command")
        service = _plug_service(cfg)
        results.update(_run_plug_power(service, plug_work, plug_on))

    for index, member in enumerate(members):
        if index in results:
            continue
        model = member.device_cfg.model if member.device_cfg else None
        transport = transport_for(model)
        cloud_model = model or ""
        device_id = member.device_id

        if transport == CLOUD_V2:
            from govee_cli.http_v2 import GoveeHTTPv2, GoveeV2Error

            try:
                _apply_v2_command(GoveeHTTPv2(), device_id, cloud_model, cmd_str)
                results[index] = _MemberResult(ok=True, message="ok")
            except (GoveeV2Error, click.ClickException) as e:
                results[index] = _MemberResult(ok=False, message=str(e))
            continue

        if transport == CLOUD_V1:
            try:
                _apply_http_command(GoveeHTTP(), device_id, cloud_model, cmd_str)
                results[index] = _MemberResult(ok=True, message="ok")
            except (GoveeHTTPError, click.ClickException) as e:
                results[index] = _MemberResult(ok=False, message=str(e))
            continue

        # BLE fallback
        try:
            from govee_cli.commands._common import Target

            ble_mac = Target(device_id, model, transport, cfg).ble_mac
            maybe_parsed = _parse_inline_command(cmd_str, device_model=model)
            if maybe_parsed is None:
                results[index] = _MemberResult(
                    ok=False, message=f"Unknown command: {cmd_str}"
                )
                continue
            parsed: Command = maybe_parsed

            # Bind the loop variables as defaults: the closure is invoked in
            # this iteration today, but B023 is right that a later refactor
            # deferring the call would silently run against the last device.
            async def run_ble(addr: str = ble_mac, command: Command = parsed) -> None:
                async with GoveeBLE(addr, adapter=adapter) as client:
                    await client.execute(command)

            asyncio.run(run_ble())
            results[index] = _MemberResult(ok=True, message="ok")
        except GoveeError as e:
            results[index] = _MemberResult(ok=False, message=str(e))

    _print_group_results(members, results)


@dataclass(frozen=True)
class _GroupMember:
    """One configured (or ad-hoc) group member, resolved but not routed."""

    device_id: str
    device_cfg: DeviceConfig | None


@dataclass(frozen=True)
class _MemberResult:
    ok: bool
    message: str
    skipped: bool = False


def _resolve_group_members(
    cfg: GoveeConfig, refs: list[str]
) -> list[_GroupMember]:
    """Resolve group refs the way `group run` always has.

    Unconfigured refs keep the old behaviour: an uppercase config key, or a
    6-octet MAC-shaped id that falls through to BLE. Nobody's kind is guessed.
    """
    members: list[_GroupMember] = []
    for ref in refs:
        try:
            device_id, device_cfg = resolve_device_ref(cfg, ref)
        except DeviceNotConfigured:
            if ref.upper() in cfg.devices:
                device_id = ref.upper()
                device_cfg = cfg.devices[device_id]
            elif len(ref) == 17 and ref.count(":") == 5:
                device_id = ref.upper()
                device_cfg = None
            else:
                raise click.ClickException(
                    f"Device '{ref}' not found. Run: govee-cli scan-http --sync"
                ) from None
        members.append(_GroupMember(device_id=device_id, device_cfg=device_cfg))
    return members


def _plug_service(cfg: GoveeConfig) -> PlugService:
    """The CLI's service, sharing its registry seam with `plug` commands."""
    from govee_cli.commands.plug import _service

    return _service(cfg)


def _plug_label(target: PlugTarget) -> str:
    return target.config.name or target.device_id


def _member_label(member: _GroupMember) -> str:
    if member.device_cfg is not None and member.device_cfg.kind == "plug":
        return member.device_cfg.name or member.device_id
    return member.device_id


def _run_plug_power(
    service: PlugService,
    work: list[tuple[int, PlugTarget]],
    on: bool,
) -> dict[int, _MemberResult]:
    """Power every plug in parallel, bounded per driver, order preserved.

    A semaphore per driver name keeps concurrent calls under the service's
    inflight limit, so a big group never trips "driver busy". Each call still
    has the service's own deadline.
    """
    semaphores: dict[str, threading.Semaphore] = {
        name: threading.Semaphore(_GROUP_INFLIGHT_PER_DRIVER)
        for name in {target.config.driver or "" for _, target in work}
    }

    def call(target: PlugTarget) -> PowerResult:
        with semaphores[target.config.driver or ""]:
            return service.power(target, on, source="group")

    results: dict[int, _MemberResult] = {}
    with ThreadPoolExecutor(
        max_workers=len(work), thread_name_prefix="govee-group-plug"
    ) as pool:
        futures = {pool.submit(call, target): index for index, target in work}
        for future, index in futures.items():
            results[index] = _plug_power_result(future.result(), on)
    return results


def _plug_power_result(result: PowerResult, on: bool) -> _MemberResult:
    """Render a PowerResult: an unread readback is success, a refusal is not."""
    if not result.ok:
        reason = result.error or result.state.detail or (
            f"could not turn {'on' if on else 'off'}"
        )
        return _MemberResult(ok=False, message=reason)
    if result.state.on is None:
        detail = result.state.detail or "no detail"
        return _MemberResult(
            ok=True,
            message=f"commanded {'on' if on else 'off'}, state unread ({detail})",
        )
    return _MemberResult(ok=True, message="on" if result.state.on else "off")


def _print_group_results(
    members: list[_GroupMember], results: dict[int, _MemberResult]
) -> None:
    failed = False
    for index, member in enumerate(members):
        result = results[index]
        if result.skipped:
            click.echo(result.message)
        elif not result.ok:
            failed = True
            click.echo(f"❌ {_member_label(member)} — {result.message}")
        elif result.message == "ok":
            # Keep the existing light output exactly as it was.
            click.echo(f"✅ {_member_label(member)}")
        else:
            click.echo(f"✅ {_member_label(member)} — {result.message}")

    if failed:
        raise SystemExit(1)


def _int_arg(value: str, what: str) -> int:
    """Parse a numeric group-command argument into a clean CLI error.

    `group run <name> brightness abc` used to surface a raw ValueError traceback
    from int(); a group command is user input and deserves a message.
    """
    try:
        return int(value)
    except ValueError:
        raise click.ClickException(f"{what} must be a number, got '{value}'") from None


def _apply_v2_command(client: "GoveeHTTPv2", device_id: str, model: str,
                      cmd_str: str) -> None:
    """Apply a group command to a cloud v2 device.

    v2 devices accept more verbs than v1 does, so `group run` can drive scenes,
    DIY scenes, segments and music across a group — not just the basic four.
    """
    from govee_cli.commands._common import parse_hex, parse_segments
    from govee_cli.devices import SUPPORTED_DEVICES
    from govee_cli.transport import get_spec

    parts = cmd_str.strip().split()
    if not parts:
        raise click.ClickException("Empty command.")
    verb, args = parts[0].lower(), parts[1:]

    if verb == "power" and len(args) == 1:
        client.turn_on(model, device_id) if args[0] == "on" else client.turn_off(model, device_id)
        return

    if verb == "brightness" and len(args) == 1:
        client.set_brightness(model, device_id, _int_arg(args[0], "brightness"))
        return

    if verb == "color" and len(args) == 1:
        r, g, b = parse_hex(args[0])
        client.set_color(model, device_id, r, g, b)
        return

    if verb == "temp" and len(args) == 1:
        client.set_color_temp(model, device_id, _int_arg(args[0], "temp"))
        return

    if verb == "scene" and args:
        name = " ".join(args)
        scene = client.find_scene(model, device_id, name)
        if scene is None:
            raise click.ClickException(f"Unknown scene '{name}' for {model}")
        client.set_scene(model, device_id, scene)
        return

    if verb == "diy" and args:
        name = " ".join(args)
        diy = client.find_diy_scene(model, device_id, name)
        if diy is None:
            raise click.ClickException(f"Unknown DIY scene '{name}' for {model}")
        client.set_diy_scene(model, device_id, diy.value)
        return

    if verb == "segments" and len(args) == 2:
        spec = get_spec(model)
        count = spec.segment_count if spec else 15
        segments = parse_segments(args[0], count)
        r, g, b = parse_hex(args[1])
        client.set_segment_color(model, device_id, segments, r, g, b)
        return

    if verb == "toggle" and len(args) == 2:
        spec = get_spec(model)
        wanted = args[0].lower().removesuffix("toggle")
        known = list(spec.toggles) if spec else []
        instance = next(
            (t for t in known if t.lower() in (args[0].lower(), f"{wanted}toggle")),
            None,
        )
        if instance is None:
            raise click.ClickException(
                f"Unknown toggle '{args[0]}' for {model}. "
                f"Available: {', '.join(known) or '(none)'}"
            )
        client.set_toggle(model, device_id, instance, args[1].lower() == "on")
        return

    if verb == "music" and args:
        handler = SUPPORTED_DEVICES.get(model.upper())
        modes = dict(getattr(handler, "MUSIC_MODES", {}) or {})
        key = args[0].lower()
        if key not in modes:
            raise click.ClickException(
                f"Unknown music mode '{args[0]}' for {model}. Available: {', '.join(modes)}"
            )
        sensitivity = _int_arg(args[1], "sensitivity") if len(args) > 1 else 60
        client.set_music_mode(model, device_id, modes[key], sensitivity)
        return

    raise click.ClickException(f"Unsupported command for {model}: {cmd_str}")


def _apply_http_command(client: GoveeHTTP, mac: str, model: str, cmd_str: str) -> None:
    """Apply an HTTP command to a device."""
    parts = cmd_str.strip().split()
    verb = parts[0].lower()
    args = parts[1:]

    if verb == "power" and len(args) == 1:
        client.turn_on(mac, model) if args[0] == "on" else client.turn_off(mac, model)
        return

    if verb == "brightness" and len(args) == 1:
        client.set_brightness(mac, model, _int_arg(args[0], "brightness"))
        return

    if verb == "color" and len(args) == 1:
        from govee_cli.commands._common import parse_hex

        r, g, b = parse_hex(args[0])
        client.set_color(mac, model, r, g, b)
        return

    if verb == "temp" and len(args) == 1:
        client.set_color_temp(mac, model, _int_arg(args[0], "temp"))
        return

    raise click.ClickException(f"Unsupported HTTP command: {verb}")


def _parse_inline_command(cmd_str: str, device_model: str | None = None) -> Command | None:
    """Parse a string like 'power on' into a Command."""
    parts = cmd_str.strip().split()
    if not parts:
        return None

    verb = parts[0].lower()
    args = parts[1:]

    from govee_cli.ble.protocol import (
        encode_brightness,
        encode_color_hex_for_device,
        encode_power,
        encode_temp_for_device,
    )

    if verb == "power" and len(args) == 1:
        return encode_power(args[0] == "on")
    if verb == "brightness" and len(args) == 1:
        try:
            return encode_brightness(int(args[0]))
        except ValueError:
            return None
    if verb == "color" and len(args) == 1:
        return encode_color_hex_for_device(args[0], device_model)
    if verb == "temp" and len(args) == 1:
        try:
            return encode_temp_for_device(int(args[0]), device_model)
        except ValueError:
            return None
    return None
