# Smart plugs as full members — design

Date: 2026-12-02. Status: design, awaiting Luke's approval.

## Intent and the why

Luke runs his home from pop-os: govee-cli, the web console ("filament",
`https://pop-os:6056`), and the `govee-lights` connector that wraps the
console's OpenAPI so Claude can drive it. Home Assistant was retired
2026-07-20. Plugs sit outside that system today:

- **Kasa HS103 candle warmer** — a standalone `~/.local/bin/candle-warmer`
  script talking to TP-Link's cloud (the plug is on apartment WiFi with client
  isolation, so local control is impossible), driven by three crontab lines
  (05:00 and 15:00 on, 11:00 off, 21:00 off). The crontab sources its
  credentials from `~/.config/kasa-cloud/env`.
- **Govee Smart Plug 2-pack** (WiFi, 15A; Amazon order 114-0423424-2763439).
  One is paired: **H5083** "Christmas Tree" (see spike results). The second is
  unpaired until Luke has a use for it.
- **Amazon Smart Plug** (air freshener) — out of scope, see non-goals.

Luke wants plugs to interface with his homelab and smart-home setup as **full
members**: controllable from the CLI, the console and the connector, usable in
room scenes and in govee-cli's own scheduler, and grouped with lights.

He also wants the plug path **genuinely extensible**: a user implements a code
interface to make any third-party plug work.

## Goals

1. A device has a `kind`: `light` (everything today) or `plug`.
2. Plugs are controlled through a **driver**. Three drivers:
   - `govee` — Govee plugs over cloud v2.
   - `tplink-cloud` — TP-Link/Kasa plugs over TP-Link's cloud; the
     candle-warmer logic moves here.
   - `custom` — not a driver itself but the **interface**: a user writes a
     Python class implementing it, and govee-cli loads and calls it.
3. Plugs work in: CLI, sidecar API (and so the connector), console UI, groups,
   room scenes (capture and restore), native schedule rules.
4. The candle warmer runs from native rules, and its crontab lines are retired
   after a proven day.

## Non-goals

- The Amazon Smart Plug (its login problem is a separate project).
- Energy monitoring, multi-outlet strips, plug timers/countdowns.
- Local (LAN) Kasa control — impossible on this network.
- An MQTT/Home Assistant bridge.
- Async drivers. The codebase is synchronous (`requests`); drivers are too.

## Anti-goals (would be a failure even if it works)

- **Reporting `off` when the truth is "could not tell".** A driver error, a
  timeout, or a `None` from `get_state` is **unknown**, everywhere — CLI,
  API, UI, room capture. This is the ledger's rule (`CLAUDE.md`, "never claim
  what the device cannot tell you") applied to plugs.
- **govee-cli executing commands from config.** No shell templates, no
  `command_on: "..."` strings. govee-cli only ever calls driver code; driver
  code may spawn subprocesses itself.
- **A plug id ever reaching the BLE fallback.** `resolve_ref` treats any
  MAC-shaped string as an ad-hoc BLE address, and Govee cloud ids are
  MAC-shaped. That has already sent GATT packets to real bedroom hardware once.
- **Built-in drivers taking a path user drivers cannot.** If the Govee driver
  is special-cased, the extension point rots unnoticed.
- **Touching wake-ramp's behaviour.**

## Constraints (from the codebase, checked 2026-12-02)

- `DeviceConfig` is `model, name, static_mac, segment_calibration`
  (`govee_cli/config.py:94-98`). No kind.
- `scan-http --sync` registers only SKUs in `SUPPORTED_DEVICES`
  (`commands/scan_http.py:55`); a plug would be skipped.
- Unregistered models route to BLE (`transport.py:207`).
- `V2Device` already carries the cloud `type` and capabilities
  (`http_v2.py:223-226`); plugs can be detected without a model table.
- `CapturedDevice.brightness: int` is required and `plan_restore` always emits
  a brightness step (`room_scenes.py:62-66`, `:423`).
- Rule dispatch branches on transport in `commands/daemon.py:455-480`; group
  dispatch in `commands/group.py:259,347`; console verbs in
  `webui/api/routers/devices.py:231-257`.
- Every new state file must be redirected in `tests/conftest.py` **and**
  `webui/api/mock.py install()`.
- Deploys must avoid 06:15-06:45 (wake-ramp). The warmer's crontab fires at
  05:00/11:00/15:00/21:00; don't cut over across one of those minutes.
- Baseline: 690 passed, 1 failed (unidentified), 3 collection errors in
  untracked H6022 WIP tests (two need `cryptography`, one lacks
  `import pytest`). The builder records the baseline before starting.

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | Python driver classes only, loaded by entry points / drop-in files | Most capable (token caches, offline vs off, extras); every brand needs Python |
| B | Shell-command drivers (Home Assistant `command_line` switch style) | Quickest to configure; weak state semantics — a failed command looks like `off`; govee-cli runs config strings |
| C | Driver interface as the core, plus a built-in shell-command driver | Both audiences, but keeps config-defined command execution |

**Picked: A, shaped by Luke** — three drivers (`govee`, `tplink-cloud`,
`custom`), where `custom` is the code interface the user implements. Luke
ruled out config-defined commands: "Code can spawn subprocesses, not the other
way around." That removes B and the shell half of C.

## The design

### Device model

`DeviceConfig` gains:

```python
kind: Literal["light", "plug"] = "light"     # absent in old files -> "light"
driver: str | None = None                    # required when kind == "plug"
driver_options: dict[str, Any] = field(default_factory=dict)
```

Device keys for plugs are **driver-namespaced and never MAC-shaped** for
non-Govee drivers: `tplink-cloud:<deviceId>`. Govee plugs keep their cloud id
as the key (so `scan-http` and the v2 API agree), which is MAC-shaped — so
**resolution must branch on `kind` before any transport or BLE logic**: a
config entry with `kind == "plug"` resolves to a `PlugTarget` and can never
fall through to `resolve_ref`'s ad-hoc BLE branch. A test pins this with a
Govee-shaped plug id.

### The driver interface (`govee_cli/plugs/driver.py`)

```python
@dataclass(frozen=True)
class PlugRef:
    device_id: str            # config key
    name: str | None
    options: Mapping[str, Any]  # the device's driver_options (opaque to core)

@dataclass(frozen=True)
class PlugState:
    on: bool | None           # None = unknown. Never default to False.
    online: bool | None = None
    detail: str | None = None # human text, e.g. "rssi -52dBm", "token expired"

@dataclass(frozen=True)
class DriverContext:
    options: Mapping[str, Any]  # driver-level options from config "plug_drivers"
    secrets: Secrets            # read-only accessor, see below
    state_dir: Path             # ~/.config/govee-cli/driver-state/<name>/
    log: logging.Logger

class DriverError(Exception): ...

class PlugDriver(Protocol):
    name: ClassVar[str]
    api_version: ClassVar[int]   # = 1; loader refuses unknown versions
    def __init__(self, ctx: DriverContext) -> None: ...
    def turn_on(self, plug: PlugRef) -> None: ...      # raise DriverError on failure
    def turn_off(self, plug: PlugRef) -> None: ...
    def get_state(self, plug: PlugRef) -> PlugState: ...
    # optional:
    def discover(self) -> list[DiscoveredPlug]: ...    # for `plug scan`
```

`turn_on`/`turn_off` returning normally means the driver believes the command
landed. Core does **not** assume the plug is now on: the result shown is a
follow-up `get_state`, or "commanded on, state unread" if that is unknown.

### Loading (`govee_cli/plugs/registry.py`)

- **One mechanism for everyone:** the entry-point group
  `govee_cli.plug_drivers`. govee-cli's own `pyproject.toml` registers
  `govee` and `tplink-cloud` there. A pip-installed package registers its own.
- **Drop-in files:** `~/.config/govee-cli/drivers/*.py`. Each module is
  imported and any `PlugDriver` subclass (or class with `name` +
  `api_version`) is registered. On POSIX, the loader refuses the directory or
  a file if it is group- or world-writable or not owned by the user (it is
  code that runs inside the sidecar).
- **Isolation:** a driver that fails to import or construct is recorded with
  its error and skipped; others still load. A name claimed twice is refused for
  both claimants with an error naming both sources.
- `govee-cli plug drivers` lists loaded drivers (name, source, api_version)
  and failed ones with reasons. `/api/v1/plugs/drivers` returns the same.
- If entry-point loading itself breaks, the Govee plugs stop working too —
  that is deliberate: the built-ins prove the extension path on every run.

### Calling drivers (`govee_cli/plugs/service.py`)

The **only** place that calls driver methods. CLI, sidecar, scheduler, groups
and room restore all go through it.

- Every call runs with a deadline (default 10s; `timeout_s` per driver in
  config). A timeout is reported as unknown for `get_state` and as an error
  for on/off. Python cannot kill a thread, so a hung call leaks a worker; the
  docs tell driver authors to put timeouts on their own network calls and
  subprocesses.
- On successful on/off, write the ledger (below). A ledger failure never turns
  a successful command into an error (existing ledger rule).

### Secrets

`~/.config/govee-cli/secrets.json`, mode 0600, keyed by driver name:
`{"tplink-cloud": {"email": "...", "password": "..."}}`. Environment
override `GOVEE_CLI_SECRET_<DRIVER>_<KEY>` (driver name upper-cased, `-` →
`_`). Never in `config.json`. `govee-cli plug secret set <driver> <key>`
prompts without echo. The `Secrets` accessor is read-only to drivers.

### The three drivers

- **`govee`** — wraps `GoveeHTTPv2` (so the request meter counts it for free).
  `turn_on/off` → `powerSwitch`. `get_state` → `/device/state` `powerSwitch`;
  `online` from the state's `online` capability if present. `discover()` lists
  v2 devices whose cloud `type` is `devices.types.socket`. Settled by the
  2026-12-02 spike: the SKU is H5083, and `powerSwitch` readback matches the
  relay in both directions.
- **`tplink-cloud`** — port of `~/.local/bin/candle-warmer` on pop-os: login
  to `wap.tplinkcloud.com`, `getDeviceList`, `passthrough` to
  `appServerUrl` with `set_relay_state` / `get_sysinfo`. Token cached in its
  `state_dir`. `driver_options` per plug: `{"cloud_device_id": "..."}` (alias
  matching is a discover-time convenience only, never the stored key).
  `get_state` maps `relay_state` to `on`, sets `online` from the device list
  status, `detail` from rssi.
- **`custom`** — the interface above plus a documented example driver in
  `docs/plug-drivers.md` (a complete drop-in that shells out to a CLI via
  `subprocess.run(..., timeout=...)`, mapping a non-zero exit to `DriverError`
  and unparseable output to `on=None`).

### Ledger

Plugs record **last commanded power** in `active-mode.json` exactly the way
lights already do (`commands/power.py:22-24`, `routers/devices.py:263-265`):
on → `mode: "basic"`, no payload; off → `mode: "off"`. Same key as the
config entry. Existing read-time confidence applies. Display
precedence: live `get_state` when it returns a bool; otherwise "last commanded
on at HH:MM (state unreadable)" — labelled as an assumption, never as state.
The ledger's `Mode` literal needs no new value.

### Surfaces

- **CLI:** `govee-cli plug list | on | off | state | scan | add | drivers |
  secret set`. `power on|off --device <plug>` also works (kind-aware).
  Every light-only command run against a plug fails fast:
  `"Candle Warmer" is a plug; it only supports power.`
  `info --device <plug>` prints kind, driver, source and capabilities.
- **Sidecar API:** `GET /devices` gains `kind` and, for plugs, `driver` and a
  `plug_state` block (`on`/`online`/`detail`/`assumed_from_ledger`).
  `PUT /devices/{ref}/power` routes plugs through the service.
  Brightness/color/temperature/scene routes return 400 for plugs.
  `GET /plugs/drivers`. Because the connector is generated from OpenAPI, the
  new fields reach Claude without connector work; check the connector's tool
  list after deploy rather than assuming.
- **Console UI:** a plug card (name, driver, on/off/unknown, online, a toggle,
  the honesty caption when state is assumed). No 3D model; plugs are not
  mounted in the lamp stage. Mobile rules in `CLAUDE.md` apply (44px targets,
  `max-md:` only).
- **Groups:** may mix kinds. `power on|off` hits every member. Any other
  command applies to lights and reports each skipped plug with a reason.
  `group state` prints plug state without light fields.
- **Room scenes:** `CapturedDevice` gains `kind` (default `light`);
  `brightness` becomes `Optional[int]`. Capturing a plug stores `power` from
  `get_state`; if that is unknown the plug is **skipped with a stated reason**
  (same rule as an `unknown` light mode). `plan_restore` for a plug emits one
  `power` step and nothing else. The Rooms editor can author plug entries
  (on/off). Old files load unchanged.
- **Schedules:** a rule targeting a plug takes `command` `power on` or
  `power off` only, validated on save. `daemon.py` dispatches `kind == "plug"`
  to the service before any transport branch. Engine, timespec and owner logic
  are unchanged.

### Test isolation

Add to both `tests/conftest.py` and `webui/api/mock.py install()`:
`secrets.json`, `drivers/` (point at an empty tmp dir), `driver-state/`.
Mock mode registers a **fake driver** in place of real ones and seeds plugs in
each state the UI must show: on, off, unknown, offline, timed-out, plus one
failed-to-load driver. `verify_ui.py` shoots them.

### Candle-warmer cutover

1. Capture `crontab -l` and `candle-warmer state`.
2. Register the warmer as a `tplink-cloud` plug; move the credentials from `~/.config/kasa-cloud/env` into
   `secrets.json`; compare `govee-cli plug state` with `candle-warmer state`.
3. Create the four native rules **disabled**; enable them right after a
   crontab firing (e.g. 11:05), and comment out the three crontab lines in the
   same step so the two never both own a minute. The 11:00 line's one-off
   `!= 2026-11-22` guard has expired and is not carried over.
4. Keep the old script for rollback. After one full day of native firings
   (four `ok` results in `schedule-state.json`, plug state matching each),
   remove the commented lines.

### Evidence the builder must produce

Per `CLAUDE.md`'s three-state rule, "done" means observed:
- `pytest` delta against the recorded baseline.
- A Govee-shaped plug id resolves to a plug and never to BLE (test).
- Real hardware: each Govee plug and the warmer switched on and off from the
  CLI and from the console, with `get_state` read back and the relay's
  physical state confirmed.
- A room-scene capture and restore including a plug.
- A native rule firing a plug, recorded in `schedule-state.json`.
- `verify_ui.py` screenshots of every plug state, desktop and phone,
  looked at.
- The connector's tool list after deploy shows the plug fields.
- `wake-ramp status` and `crontab -l` diffed against the pre-deploy capture.

## Calls made after the builder check (Claude's, not Luke's)

- **Govee driver is gated on hardware.** Build order: interface, registry,
  service, `tplink-cloud`, surfaces, all against a fake driver; the `govee`
  driver last, after one spike on the paired plugs settles the cloud `type`
  string and whether `powerSwitch` readback matches the relay (toggle it
  physically, read state). If the readback cannot be trusted, `get_state`
  returns `on=None` and the plug lives on the ledger-assumed path; nothing
  else in the design changes.
- **Keys and models.** `validate_model` is skipped for `kind == "plug"`.
  `model` holds the SKU for Govee plugs and the driver-reported model (or
  `""`) otherwise. Non-Govee keys are stored case-preserved; lookup compares
  case-insensitively and never rewrites the stored key. The ledger uses the
  same key.
- **Permission check on Windows** is skipped (POSIX only, behind
  `govee_cli/filelock.py`-style platform isolation); the stat call is
  injectable so the check is unit-tested on any OS.
- **Cutover access.** Agents reach pop-os over `ssh pop-os` (confirmed this
  session). Credentials move from `~/.config/kasa-cloud/env` to `secrets.json` on pop-os
  directly; their values never pass through chat or logs.
- **Missing driver or deleted plug at fire time** is a recorded failed
  firing (`error`, reason named), the same as an unregistered light id today.
  A rule's kind is looked up from config at fire time.
- **Mixed groups.** Plug calls run in parallel, each under its own deadline;
  every member's result is reported; exit code 1 if any member failed.
- **Baseline.** Record it, identify the one existing failure by name, and
  leave the untracked H6022 WIP tests alone.

## Hardware spike results (2026-12-02, pop-os)

- The Govee plug is an **H5083**, cloud id `16:DA:7C:E8:B1:18:F2:9C`, named
  "Christmas Tree". Cloud `type` = **`devices.types.socket`**. Capabilities:
  `devices.capabilities.on_off` / `powerSwitch` only.
- `/device/state` returns `{'online': True, 'powerSwitch': 0|1}`.
- **Readback is truthful in both directions.** At 18:12:37 a cloud `turn_off`
  read back `powerSwitch: 0` after 4s and Luke confirmed the plug was
  physically off. At 18:29:51 a `turn_on` read back `1`, and Luke confirmed
  it was on. The `govee` driver reports live state; the ledger-assumed path is
  for drivers that cannot read state.
- The second plug of the pair is not set up (Luke has no use for it yet).
  `plug scan` must cope with it appearing later.

## Added after the spike: `scan-http` writes by default

`scan-http`'s `--sync/--no-sync` defaults to **sync**, and sync rebuilds each
entry as `DeviceConfig(model, name)`, dropping every other field. A run
treated as read-only discovery rewrote pop-os's `config.json` during the
spike. Nothing was lost this time (Luke has never calibrated segments), but
this change adds two fixes:

- `scan-http` defaults to `--no-sync`. Writing requires `--sync`.
- Sync **merges** into existing entries (updating `model`/`name`, preserving
  every other field, including the new `kind`/`driver`/`driver_options`)
  instead of replacing them.
- `save_config` keeps one rolling backup (`config.json.bak`) written before
  each save. Redirect it in `conftest.py` and `mock.py`.

## What is left to the builder

- Module layout under `govee_cli/plugs/` beyond the three files named.
- Thread-pool mechanics for the deadline.
- Exact CLI help text and the `plug add` flow (interactive vs flags).
- Plug card visual details within the existing design language.
- Whether `group.py`/`daemon.py` dispatch duplication is consolidated now or
  only routed around (routing around is acceptable; consolidating is welcome
  if it stays inside this change's tests).
