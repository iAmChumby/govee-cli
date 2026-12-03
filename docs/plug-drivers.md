# Writing a plug driver

A plug driver is the only code that talks to a plug. govee-cli ships `govee` and
`tplink-cloud`; anything else — a kettle on a serial relay, a router with an
`ssh` command, a vendor tool that already exists — is a driver you write.

**govee-cli never executes commands from config.** A driver is Python: a built-in,
an entry point registered by an installed package, or a file dropped into
`~/.config/govee-cli/drivers/`. The bundled `cli-wrapper` example spawns a
subprocess because that is user code choosing to do so, behind the drop-in
permission rules described below — not because the core reads an argv out of
`config.json` and runs it.

## The interface

```python
from govee_cli.plugs.driver import (
    DiscoveredPlug, DriverContext, DriverError, PlugRef, PlugState,
)


class MyDriver:
    name = "my-driver"      # the registry key, and the name config stores
    api_version = 1          # the only version this core speaks

    def __init__(self, ctx: DriverContext) -> None: ...

    def turn_on(self, plug: PlugRef) -> None: ...    # raise DriverError on failure
    def turn_off(self, plug: PlugRef) -> None: ...
    def get_state(self, plug: PlugRef) -> PlugState: ...

    # optional
    def discover(self) -> list[DiscoveredPlug]: ...
```

- `PlugRef` carries `device_id` (the config key — the identity you report state
  for), `name` (a label, presentational), `model` (the configured SKU), and
  `options` (that device's `driver_options`, opaque to core). Validate your own
  option keys and raise `DriverError` naming a missing one.
- `PlugState` carries `on` (no default — see the next section), `online` when
  you can tell, and a short `detail` worth showing next to the state
  (`"rssi -52dBm"`, `"token expired"`).
- `DriverContext` gives you `options` (driver-level options from
  `plug_drivers.<name>`), `secrets` (read-only, below), `state_dir`, and `log`.
- `DriverError` is the only failure core understands. Translate your library's
  exceptions into it before they escape; the message is shown to the user.
- A driver is constructed **once per driver name**, not per plug, so it can hold
  a token cache or an HTTP session. Per-plug configuration arrives on
  `PlugRef`, never in the constructor.
- `discover()` is optional. If you do not define it, `plug scan` says
  "discovery not supported by this driver" rather than implying there is
  nothing there. Its `DiscoveredPlug.device_id` should be namespaced
  (`"my-driver:<your id>"`), because discovery may write it into the config as
  the device key.

## Never report off when you could not tell

`PlugState.on` is `True` when the plug is on, `False` when it is off, and `None`
when the driver does not know. A timeout, an unparseable response, an offline
device, a token that expired — all of them are `None` with a `detail`, never
`False`.

Core applies the same rule around you. A `DriverError` raised by `get_state`
becomes `unknown (<your message>)` in the CLI. A successful `turn_on` only
means you believe the command landed: the service reads `get_state` afterwards
and prints `commanded on, state unread (<reason>)` when the answer is unknown.
The ledger's last commanded value can then be shown, always labelled as an
assumption.

## Timeouts, and what a hung call costs

Every driver call runs on a per-driver worker pool with a deadline. The default
is 10 seconds; set `plug_drivers.<name>.timeout_s` in the config to change it
for one driver.

The deadline cannot interrupt you. Python cannot kill a thread, so a call that
runs past its deadline keeps its worker and its in-flight slot until it actually
returns. Each driver has **four** slots; when all four are busy a new call fails
immediately with `driver busy: 4 calls still running` instead of queueing. A
pool thread is not a daemon thread either, so a call still blocked when the
process is done delays the interpreter's exit.

The practical rule: **put the timeout on your own I/O**. Pass `timeout=` to every
HTTP request and every `subprocess.run`. The bundled example does this with a
per-plug `timeout_s` of 5 seconds, deliberately under the service's 10-second
deadline so its own error message wins.

After an on/off command the service reads state back. If the readback
contradicts the command it re-reads after 1.5, 2.5 and 3 seconds before
believing it; a cloud that reports the old relay state for a few seconds is
normal, so do not add your own retry loop.

## Secrets

Credentials live in `~/.config/govee-cli/secrets.json`, mode 0600, keyed by
driver name. They are not in `config.json`, which is meant to be copied into bug
reports.

Set one with:

```bash
govee-cli plug secret set my-driver password
```

The value is prompted for without echo and never printed. Alternatively, set
the environment variable `GOVEE_CLI_SECRET_<DRIVER>_<KEY>` — upper-cased, with
`-` replaced by `_` — e.g. `GOVEE_CLI_SECRET_MY_DRIVER_PASSWORD`. The
environment wins over the file, and an explicit empty value counts as set.

Your driver reads them through `ctx.secrets.get("password")`, which returns
`None` when the secret is not configured. There is no setter: a driver can read
its own credentials and nothing else. Never log a secret or put one in an
exception message.

## State and caches

`ctx.state_dir` is `~/.config/govee-cli/driver-state/<name>/`, created for you
before construction and shared by the CLI, the sidecar and each scheduler
firing. Cache a token there (written atomically, mode 0600) rather than in
memory if you want one login per machine instead of one per process.

## Installing a driver

### As a drop-in file

Put a `.py` file in `~/.config/govee-cli/drivers/`. Each module is imported and
every class in it that declares `name`, `api_version` and the three methods is
registered.

Drop-ins are code that runs inside the sidecar, so on POSIX the loader refuses
the directory or a file that is group- or world-writable, or not owned by you,
before importing it. A typical `chmod 644` file owned by your user is fine; a
`664` file in a shared group directory is refused with
`refused drop-in: it is group- or world-writable`. On Windows the permission
gate does not apply.

### As an installed package

Register the class under the `govee_cli.plug_drivers` entry-point group in your
`pyproject.toml`:

```toml
[project.entry-points."govee_cli.plug_drivers"]
my-driver = "my_package.driver:MyDriver"
```

This is the same mechanism govee-cli's own drivers use, so the extension path is
exercised on every run.

A module that fails to import, a class missing a method, and a driver declaring
`api_version` other than 1 are each recorded with the reason and skipped; the
other drivers still load. A name claimed by two sources is refused for **both**
claimants, with an error naming both: the loader cannot know which one you meant.

## Debugging

```bash
govee-cli plug drivers
```

prints one line per loaded driver — `name  api v1  source` — followed by a
`failed  source  error` line for each one that did not load, including the
reason. A driver that is missing from both lists is somewhere else: check the
directory it is in, and remember the registry is discovered per process, so a
CLI invocation sees a file you have just added.

## Walkthrough: the `cli-wrapper` example

[`examples/plug_drivers/cli_wrapper.py`](../examples/plug_drivers/cli_wrapper.py)
is a complete driver that runs three commands per plug and maps their exit
codes and output.

1. Copy it into the drop-in directory:

   ```bash
   cp examples/plug_drivers/cli_wrapper.py ~/.config/govee-cli/drivers/
   govee-cli plug drivers        # cli-wrapper  api v1  .../drivers/cli_wrapper.py
   ```

2. Add the plug. `plug add` stores `--option` values as strings, and this
   driver needs argv lists, so add the plug first and then put the lists in the
   config:

   ```bash
   govee-cli plug add --driver cli-wrapper --id shed-plug --name "Shed Plug"
   ```

   Edit `~/.config/govee-cli/config.json`. The new key is
   `cli-wrapper:shed-plug` (a non-Govee id is namespaced with the driver name)
   and its `driver_options` should hold:

   ```json
   {
     "argv_on":    ["plugctl", "on"],
     "argv_off":   ["plugctl", "off"],
     "argv_state": ["plugctl", "status"],
     "on_pattern":  "^state: on$",
     "off_pattern": "^state: off$",
     "timeout_s":   5
   }
   ```

   `argv_*` are lists of strings, never one command line; the driver refuses a
   string and never sets `shell=True`. `on_pattern` is required for state.
   `off_pattern` is optional, and leaving it out means "not matching `on_pattern`
   is unknown", not off.

3. Use it:

   ```bash
   govee-cli plug list                 # Shed Plug  ... state=on|off|unknown (reason)
   govee-cli plug state "Shed Plug"
   govee-cli plug on "Shed Plug"
   govee-cli plug off "Shed Plug"
   ```

A non-zero exit from `plugctl` becomes a `DriverError` carrying the exit code
and a trimmed stderr; a state command that exits 0 but prints something
unexpected is `unknown (command succeeded but its output matched neither
on_pattern nor off_pattern)`.
