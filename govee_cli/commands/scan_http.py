"""scan-http command — discover Govee devices via the cloud API, and sync on request."""

from dataclasses import replace

import click

from govee_cli.config import DeviceConfig, load_config, save_config
from govee_cli.devices import SUPPORTED_DEVICES
from govee_cli.http_v2 import GoveeHTTPv2, GoveeV2Error
from govee_cli.plugs.drivers.govee import SOCKET_TYPE
from govee_cli.transport import transport_for

# Govee returns saved app groups alongside real devices. They are not
# controllable in any useful way here and must not be written to the registry.
_PSEUDO_SKUS = {"BASEGROUP", "SAMEMODEGROUP"}


def merge_cloud_device(
    existing: DeviceConfig | None, sku: str, name: str | None
) -> DeviceConfig:
    """Merge what the cloud says about a device into its registry entry.

    The cloud owns exactly two fields: the model (which selects the transport
    and handler) and the name. Everything else in a ``DeviceConfig`` is local
    knowledge — a confirmed segment calibration above all — and replacing the
    whole entry, as this command once did, quietly erased it.

    A missing or blank cloud name keeps the local name: the app's display name
    is optional, and dropping "Shelf Lamp" for an empty string would be a loss
    the user never asked for. ``existing`` is never mutated.
    """
    resolved_name = name if name and name.strip() else (existing.name if existing else None)
    if existing is None:
        return DeviceConfig(model=sku.upper(), name=resolved_name)
    return replace(existing, model=sku.upper(), name=resolved_name)


@click.command()
@click.option(
    "--sync/--no-sync",
    default=False,
    help="Write the discovered devices into the local config registry",
)
@click.pass_context
def command(ctx: click.Context, sync: bool) -> None:
    """Scan for Govee WiFi/Matter devices via the cloud API and list them.

    Read-only by default: discovery never rewrites `config.json` unless you
    pass `--sync`. With `--sync`, each supported device is merged into its
    existing registry entry, so local fields (segment calibration, static MAC,
    group membership) survive.

    Uses the v2 API, which lists every device on the account along with its full
    capability set. The legacy v1 API omits some models entirely (the H6022, for
    one), so it is not used for discovery.

    Requires GOVEE_API_KEY in config or environment.
    """
    try:
        client = GoveeHTTPv2()
        devices = client.get_devices()
    except GoveeV2Error as e:
        raise click.ClickException(f"Failed to fetch devices: {e}") from e

    real = [d for d in devices if d.sku.upper() not in _PSEUDO_SKUS]
    if not real:
        click.echo("No devices found via the Govee cloud API.")
        return

    click.echo(f"\nFound {len(real)} device(s):\n")
    unsupported = []
    for d in real:
        if (d.type or "") == SOCKET_TYPE:
            # A socket is a plug, not an unsupported light. Registering it here
            # would put a MAC-shaped cloud id on the light path; `plug scan`
            # writes it with kind="plug" and the driver that owns it.
            click.echo(f"  {d.device_id}  {d.name or '(no name)'}  [{d.sku}]")
            click.echo("    plug — register with: govee-cli plug scan --sync")
            continue
        supported = d.sku.upper() in SUPPORTED_DEVICES
        marker = "" if supported else "  (unsupported model — not registered)"
        click.echo(f"  {d.device_id}  {d.name or '(no name)'}  [{d.sku}]{marker}")
        click.echo(f"    Transport: {transport_for(d.sku)}")
        click.echo(f"    Capabilities: {', '.join(c.instance for c in d.capabilities)}")
        if not supported:
            unsupported.append(d.sku)

    if not sync:
        click.echo(
            "\nRead-only scan: no devices registered. "
            "Re-run with --sync to register these devices."
        )
        return

    cfg = load_config()
    synced = 0
    for d in real:
        if (d.type or "") == SOCKET_TYPE:
            continue
        if d.sku.upper() not in SUPPORTED_DEVICES:
            continue
        device_id = d.device_id.upper()
        cfg.devices[device_id] = merge_cloud_device(
            cfg.devices.get(device_id), d.sku, d.name
        )
        synced += 1

    save_config(cfg)
    click.echo(f"\nSynced {synced} device(s) to config.")
    if unsupported:
        click.echo(
            f"Skipped unsupported model(s): {', '.join(sorted(set(unsupported)))}. "
            f"Add a handler in govee_cli/devices/ to enable them."
        )
