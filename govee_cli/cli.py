"""Govee CLI — control Govee lights over Bluetooth BLE and HTTP API."""

import logging
import sys

import click
import structlog

from govee_cli import __version__
from govee_cli.config import load_config


def _force_utf8_stdio() -> None:
    """Make command output survive legacy console encodings.

    Command output uses status emoji (state, group, daemon). Windows consoles
    default to a legacy codepage such as cp1252, which cannot encode those
    characters, so the first status line would raise UnicodeEncodeError —
    after the device command had already succeeded. Reconfiguring stdout and
    stderr to UTF-8 fixes every command at once; a stream that cannot be
    reconfigured (e.g. a test's StringIO) is left alone.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def setup_logging(verbose: bool = False) -> None:
    """Configure structured logging."""
    level = logging.DEBUG if verbose else logging.INFO
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(level),
        processors=[
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )


@click.group()
@click.version_option(version=__version__)
@click.option("-v", "--verbose", is_flag=True, help="Enable verbose output")
@click.pass_context
def main(ctx: click.Context, verbose: bool) -> None:
    """govee-cli — control Govee lights over Bluetooth BLE and HTTP API."""
    _force_utf8_stdio()
    setup_logging(verbose)
    # Load config and inject default MAC so all commands can use it
    cfg = load_config()
    ctx.ensure_object(dict)
    ctx.obj["default_mac"] = cfg.default_mac
    ctx.obj["default_adapter"] = cfg.default_adapter
    ctx.obj["default_timeout"] = cfg.default_timeout


# Import command objects and register with explicit names to avoid
# collisions when multiple modules define a function named "command"
from govee_cli.commands.brightness import command as brightness_cmd
from govee_cli.commands.color import command as color_cmd
from govee_cli.commands.completion import completion
from govee_cli.commands.config_cmd import command as config_cmd
from govee_cli.commands.daemon import command as daemon_cmd
from govee_cli.commands.diy import command as diy_cmd
from govee_cli.commands.effect import command as effect_cmd
from govee_cli.commands.group import group as group_cmd
from govee_cli.commands.info import command as info_cmd
from govee_cli.commands.music import command as music_cmd
from govee_cli.commands.plug import plug as plug_cmd
from govee_cli.commands.power import command as power_cmd
from govee_cli.commands.record import command as record_cmd
from govee_cli.commands.replay import command as replay_cmd
from govee_cli.commands.room import room as room_cmd
from govee_cli.commands.scan import command as scan_cmd
from govee_cli.commands.scan_http import command as scan_http_cmd
from govee_cli.commands.scene import command as scene_cmd
from govee_cli.commands.schedule import schedule as schedule_cmd
from govee_cli.commands.segments import command as segments_cmd
from govee_cli.commands.snapshot import command as snapshot_cmd
from govee_cli.commands.state import command as state_cmd
from govee_cli.commands.temp import command as temp_cmd
from govee_cli.commands.toggle import command as toggle_cmd

main.add_command(power_cmd, name="power")
main.add_command(plug_cmd, name="plug")
main.add_command(brightness_cmd, name="brightness")
main.add_command(color_cmd, name="color")
main.add_command(temp_cmd, name="temp")
main.add_command(segments_cmd, name="segments")
main.add_command(scene_cmd, name="scene")
main.add_command(diy_cmd, name="diy")
main.add_command(snapshot_cmd, name="snapshot")
main.add_command(toggle_cmd, name="toggle")
main.add_command(record_cmd, name="record")
main.add_command(replay_cmd, name="replay")
main.add_command(effect_cmd, name="effect")
main.add_command(music_cmd, name="music")
main.add_command(schedule_cmd, name="schedule")
main.add_command(group_cmd, name="group")
main.add_command(room_cmd, name="room")
main.add_command(scan_cmd, name="scan")
main.add_command(scan_http_cmd, name="scan-http")
main.add_command(state_cmd, name="state")
main.add_command(info_cmd, name="info")
main.add_command(daemon_cmd, name="daemon")
main.add_command(config_cmd, name="config")
main.add_command(completion, name="completion")


if __name__ == "__main__":
    main()
