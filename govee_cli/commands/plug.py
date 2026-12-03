"""plug command — smart plugs, which have a driver instead of a light transport.

A plug's config key is either a Govee-shaped 8-octet cloud id or a
driver-namespaced id (``tplink-cloud:8006ABCD``). Both shapes are deliberately
kept away from ``_common.resolve``: a Govee plug id looks exactly like a MAC
address, and the light resolver treats a MAC-shaped reference as a BLE address.

Two rules run through every command here:

* an unreadable state prints ``unknown (<detail>)`` — never ``off``;
* the ledger's last commanded value is shown only with
  ``last commanded ... at HH:MM``, labelled as the assumption it is.

Discovery reuses the service's own deadline runner. ``PlugService`` exposes no
public discovery helper, so :func:`PlugService._call` is used: it applies the
same per-driver timeout and in-flight limit as every other driver call, which
matters because a driver's ``discover()`` is arbitrary user code.
"""

from __future__ import annotations

from datetime import datetime

import click

from govee_cli import ledger
from govee_cli.config import (
    _HTTP_ID_PATTERN,
    DeviceConfig,
    GoveeConfig,
    _validate_plug_key,
    load_config,
    save_config,
)
from govee_cli.exceptions import InvalidMACAddress
from govee_cli.plugs.driver import DriverError, PlugState
from govee_cli.plugs.registry import get_registry, instantiate
from govee_cli.plugs.secrets import set_secret
from govee_cli.plugs.service import (
    PlugService,
    PlugTarget,
    merge_discovered,
    resolve_plug,
)


def _service(cfg: GoveeConfig) -> PlugService:
    """A service that constructs drivers from this process's registry.

    The registry is read through this module's ``get_registry`` name so a test
    (or an embedding caller) can supply its own without patching the loader.
    """
    return PlugService(cfg, registry=get_registry())


def _name_of(target: PlugTarget) -> str:
    return target.config.name or target.device_id


def _clock(value: object) -> str | None:
    """``HH:MM`` in local time, no seconds, or ``None`` if unparseable."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%H:%M")


def _state_text(state: PlugState) -> str:
    """Measured state, or ``unknown`` with its reason. Never ``off`` for None."""
    if state.on is True:
        return "on"
    if state.on is False:
        return "off"
    return f"unknown ({state.detail or 'no detail'})"


def _display_text(shown: dict) -> str:
    """Render ``PlugService.display_state`` with its provenance made explicit."""
    on = shown.get("on")
    if shown.get("assumed_from_ledger") and on in (True, False):
        clock = _clock(shown.get("ledger_at"))
        when = f" at {clock}" if clock else ""
        commanded = "on" if on else "off"
        return (
            f"unknown ({shown.get('detail') or 'no detail'}) "
            f"— last commanded {commanded}{when}"
        )
    if on is True:
        return "on"
    if on is False:
        return "off"
    return f"unknown ({shown.get('detail') or 'no detail'})"


def _resolve(cfg: GoveeConfig, ref: str) -> PlugTarget:
    target = resolve_plug(cfg, ref)
    if target is None:
        raise click.ClickException(
            f"No configured plug matches '{ref}'. "
            f"Register it with: govee-cli plug add --driver NAME --id ID --name NAME"
        )
    return target


def power_plug(
    cfg: GoveeConfig,
    target: PlugTarget,
    on: bool,
    *,
    source: ledger.Source = "cli",
) -> None:
    """Turn a plug on/off through the service and print the readback.

    ``ok`` means the driver accepted the command. The state shown afterwards is
    the follow-up read, which may still be unknown: then the output says
    "commanded ..., state unread", never that the relay actually moved.

    Raises:
        click.ClickException: the driver refused or the call failed. Exit 1.
    """
    result = _service(cfg).power(target, on, source=source)
    if not result.ok:
        raise click.ClickException(
            result.error
            or f"could not turn {_name_of(target)} {'on' if on else 'off'}"
        )
    state = result.state
    if state.on is None:
        click.echo(
            f"commanded {'on' if on else 'off'}, "
            f"state unread ({state.detail or 'no detail'})"
        )
    else:
        click.echo(f'"{_name_of(target)}": {"on" if state.on else "off"}')


def describe_driver(name: str) -> str:
    """Where a driver came from, or why it is not usable.

    ``loaded`` gives its source; a failed load gives the registry's reason; an
    unknown name is ``not loaded``. Shared with ``info`` so a plug never claims
    a source the registry does not have.
    """
    registry = get_registry()
    loaded = registry.loaded.get(name)
    if loaded is not None:
        return loaded.source
    for failed in registry.failed:
        if failed.name == name:
            return f"driver failed to load: {failed.error}"
    return "not loaded"


@click.group()
def plug() -> None:
    """Manage smart plugs (driver-backed power, not light control)."""


@plug.command("list")
def list_plugs() -> None:
    """List every configured plug and its state."""
    cfg = load_config()
    entries = [
        (key, device) for key, device in cfg.devices.items() if device.kind == "plug"
    ]
    if not entries:
        click.echo("No plugs configured.")
        return

    service = _service(cfg)
    for key, device in entries:
        target = resolve_plug(cfg, key)
        if target is None:  # pragma: no cover - key came from cfg.devices
            continue
        state = service.state(target)
        click.echo(
            f"{device.name or key}  ({key})  "
            f"driver={device.driver or 'none'}  "
            f"model={device.model or 'unknown'}  "
            f"state={_state_text(state)}"
        )


@plug.command("on")
@click.argument("ref")
def plug_on(ref: str) -> None:
    """Turn a plug on."""
    cfg = load_config()
    power_plug(cfg, _resolve(cfg, ref), True, source="cli")


@plug.command("off")
@click.argument("ref")
def plug_off(ref: str) -> None:
    """Turn a plug off."""
    cfg = load_config()
    power_plug(cfg, _resolve(cfg, ref), False, source="cli")


@plug.command("state")
@click.argument("ref")
def plug_state(ref: str) -> None:
    """Show a plug's state. Prints `unknown (<detail>)` when it cannot be read."""
    cfg = load_config()
    target = _resolve(cfg, ref)
    shown = _service(cfg).display_state(target)
    click.echo(f'"{_name_of(target)}": {_display_text(shown)}')


@plug.command("drivers")
def drivers() -> None:
    """List loaded plug drivers and any that failed to load."""
    registry = get_registry()
    if not registry.loaded and not registry.failed:
        click.echo("No plug drivers loaded.")
        return
    for loaded in registry.loaded.values():
        click.echo(f"{loaded.name}  api v{loaded.api_version}  {loaded.source}")
    for failed in registry.failed:
        click.echo(f"failed  {failed.source}  {failed.error}")


def _registration_mark(cfg: GoveeConfig, device_id: str) -> str:
    existing = cfg.devices.get(device_id)
    if existing is None:
        return ""
    if existing.kind == "plug":
        return "  (registered)"
    # A cloud socket sharing an id with a light is not something discovery may
    # rewrite; merge_discovered refuses it, and the listing says why.
    return "  (already registered as a light — not changed)"


@plug.command("scan")
@click.option("--driver", "driver_name", help="Scan one driver instead of all loaded")
@click.option(
    "--sync/--no-sync",
    default=False,
    help="Write discovered plugs into the local config registry",
)
def scan(driver_name: str | None, sync: bool) -> None:
    """Discover plugs through the loaded drivers. Read-only unless --sync.

    A driver that cannot enumerate its plugs says so rather than implying there
    are none. One driver's failure is reported and does not stop the others.
    """
    cfg = load_config()
    registry = get_registry()

    if driver_name is not None:
        if driver_name not in registry.loaded:
            reason = "no such driver"
            for failed in registry.failed:
                if failed.name == driver_name:
                    reason = failed.error
                    break
            raise click.ClickException(
                f"driver '{driver_name}' is not loaded: {reason}"
            )
        names = [driver_name]
    else:
        names = list(registry.loaded)

    if not names:
        click.echo("No plug drivers loaded.")
        for failed in registry.failed:
            click.echo(f"failed  {failed.source}  {failed.error}")
        return

    service = _service(cfg)
    changes: list[tuple[str, str]] = []

    for name in names:
        click.echo(f"{name}:")
        try:
            driver = instantiate(name, cfg, registry=registry)
        except DriverError as exc:
            click.echo(f"  could not be constructed: {exc}")
            continue

        discover = getattr(driver, "discover", None)
        if discover is None:
            click.echo("  discovery not supported by this driver")
            continue

        try:
            found = service._call(name, discover)
        except Exception as exc:
            click.echo(f"  discovery failed: {str(exc) or type(exc).__name__}")
            continue

        if not found:
            click.echo("  no plugs found")
            continue

        for discovered in found:
            click.echo(
                f"  {discovered.device_id}  {discovered.name or '(no name)'}"
                f"  [{discovered.model or 'unknown'}]"
                f"{_registration_mark(cfg, discovered.device_id)}"
            )
            if not sync:
                continue
            existed = cfg.devices.get(discovered.device_id) is not None
            if merge_discovered(cfg, discovered, name):
                verb = "updated" if existed else "added"
                changes.append((verb, discovered.device_id))
                click.echo(f"    {verb} {discovered.device_id}")

    if not sync:
        click.echo(
            "Read-only scan: nothing written. "
            "Re-run with --sync to register these plugs."
        )
        return

    if changes:
        save_config(cfg)
        click.echo(f"Synced {len(changes)} change(s) to config.")
    else:
        click.echo("No config changes.")


@plug.command("add")
@click.option("--driver", "driver_name", required=True, help="Driver name to use")
@click.option("--id", "plug_id", required=True, help="Driver's own device id")
@click.option("--name", "name", required=True, help="Human-readable name")
@click.option("--model", default=None, help="SKU, e.g. HS103 or H5083")
@click.option(
    "--option",
    "options",
    multiple=True,
    metavar="KEY=VALUE",
    help="Driver option stored on the device (repeatable)",
)
def add(
    driver_name: str,
    plug_id: str,
    name: str,
    model: str | None,
    options: tuple[str, ...],
) -> None:
    """Add a plug to the config by hand.

    A Govee-shaped id (8 hex octets) is the key verbatim. Any other id is
    namespaced with the driver name, unless it already carries that prefix.
    """
    registry = get_registry()
    if driver_name not in registry.loaded:
        reason = "no such driver"
        for failed in registry.failed:
            if failed.name == driver_name:
                reason = failed.error
                break
        raise click.ClickException(
            f"driver '{driver_name}' is not loaded: {reason}"
        )

    if _HTTP_ID_PATTERN.match(plug_id):
        key = plug_id.upper()
    elif plug_id.lower().startswith(f"{driver_name.lower()}:"):
        key = plug_id
    else:
        key = f"{driver_name}:{plug_id}"

    try:
        _validate_plug_key(key)
    except InvalidMACAddress as exc:
        raise click.ClickException(str(exc)) from exc

    cfg = load_config()
    for existing_key in cfg.devices:
        if existing_key.lower() == key.lower():
            raise click.ClickException(f"plug '{existing_key}' already exists")
    if any(
        device.name and device.name.lower() == name.lower()
        for device in cfg.devices.values()
    ):
        raise click.ClickException(f"device name '{name}' is already in use")

    driver_options: dict[str, str] = {}
    for raw in options:
        option_key, separator, option_value = raw.partition("=")
        if not separator or not option_key:
            raise click.ClickException(
                f"Invalid --option '{raw}'. Expected KEY=VALUE."
            )
        driver_options[option_key] = option_value

    cfg.devices[key] = DeviceConfig(
        model=model or "",
        name=name,
        kind="plug",
        driver=driver_name,
        driver_options=driver_options,
    )
    save_config(cfg)
    click.echo(f"Added plug '{name}' ({key}) using driver {driver_name}.")


@plug.group("secret")
def secret() -> None:
    """Manage plug driver credentials (stored separately from config)."""


@secret.command("set")
@click.argument("driver_name")
@click.argument("key")
def secret_set(driver_name: str, key: str) -> None:
    """Prompt for one credential. The value is never echoed or logged."""
    value = click.prompt(f"Value for {driver_name}.{key}", hide_input=True)
    try:
        set_secret(driver_name, key, value)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"saved {driver_name}.{key}")
