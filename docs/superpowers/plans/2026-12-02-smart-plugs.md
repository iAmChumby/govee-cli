# Smart Plugs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make smart plugs full members of govee-cli (CLI, sidecar API, console, groups, room scenes, native rules) through a driver interface with three drivers: `govee`, `tplink-cloud`, and user-written `custom` drivers.

**Architecture:** A device gains `kind` (`light`|`plug`). Plugs never enter the light/transport code: they resolve to a `PlugTarget` and every driver call goes through one `PlugService` (deadline, ledger write). Drivers are discovered through one entry-point group (built-ins registered there too) plus a drop-in folder.

**Tech Stack:** Python 3.10+, click, requests, FastAPI sidecar, `importlib.metadata` entry points, Next.js console (vitest, Playwright via `scripts/verify_ui.py`).

**Spec:** `docs/superpowers/specs/2026-12-02-smart-plugs-design.md` — read it first; this plan argues from it.

## Global Constraints

- Work in a worktree branched from **`origin/main` (`125e808`)**, not the local `main` (84 commits behind). Branch: `feat/smart-plugs`.
- Python floor 3.10 (`pyproject.toml` mypy target). No new runtime dependencies.
- The package must stay importable on Windows (see `govee_cli/filelock.py` precedent). POSIX-only behaviour is isolated and skipped on Windows.
- **Never report `off` for "could not tell".** Driver error, timeout, or `on=None` → `unknown` in every surface.
- **govee-cli never executes commands from config.** Only driver code runs; driver code may spawn subprocesses.
- **A plug id never reaches the BLE fallback.** The guard lives in `transport.resolve_target` and `transport.transport_for`, which every light path funnels through (`_common.py:92`, `daemon.py:456`, `room_restore.py:143`, `deps.py:270`); `group.py:102,194` call `transport_for(model)` directly and must partition by kind first.
- Every new state file is redirected in **both** `tests/conftest.py` and `webui/api/mock.py install()`.
- Ledger on/off for plugs is exactly the lights' convention: on → `record_mode(id, "basic", None, None, source=…)`, off → `record_mode(id, "off", None, None, source=…)`. A ledger failure never fails a successful command.
- Cloud plug type string: `devices.types.socket`. Govee plug state: `{'online': bool, 'powerSwitch': 0|1}`.
- Default driver deadline: `10.0` s; per-driver override `plug_drivers.<name>.timeout_s`.
- Entry-point group: `govee_cli.plug_drivers`. Driver `api_version`: `1`.
- Paths: `~/.config/govee-cli/secrets.json` (0600), `~/.config/govee-cli/drivers/` (drop-ins), `~/.config/govee-cli/driver-state/<name>/`.
- Console mobile rules: only `max-md:`/`max-sm:`/`pointer-coarse:` to change mobile; 44px hit areas (grow the hit area, not the ink); no `truncate` on honesty captions; `cn()` does not merge.
- Never run `npm run build` while a dev server is running. Deploys never between 06:15 and 06:45.
- Do not edit the untracked H6022 WIP test files.

## Review Focus

1. **Secrets missing or wrong** for `tplink-cloud` → a `DriverError` naming the fix (`govee-cli plug secret set tplink-cloud email`), state `unknown` with that detail; never a `KeyError` traceback or `off`. (Task 6)
2. **Console toggle and a scheduled firing hit the same TP-Link plug at once with an expired token** → exactly one re-login, both calls succeed. (Task 6)
3. **A drop-in driver that raises at import** → the other plugs still list and work; the orphaned plug shows `driver failed to load: <reason>`, not `off`. (Task 12)
4. **A plug renamed in the Govee app, then `plug scan --sync`** → the entry's name updates in place; `driver`/`driver_options` survive; no duplicate. (Task 7)
5. **A group where every plug is offline** → each member reported with its reason, exit 1, never "ok". (Task 9)

---

### Task 0: Worktree and baseline

**Files:** none changed.

- [ ] **Step 1:** Create the worktree from `origin/main` per superpowers:using-git-worktrees; branch `feat/smart-plugs`. Copy the spec (`docs/superpowers/specs/2026-12-02-smart-plugs-design.md`) and this plan from the original checkout (they are untracked there) and commit them as the branch's first commit. Create its `.venv`, `pip install -e ".[dev,webui]"`, `cd webui/app && npm ci`.
- [ ] **Step 2:** Run `pytest -q -p no:cacheprovider` and record the summary line verbatim in `docs/superpowers/plans/2026-12-02-smart-plugs.baseline.md`. Re-run the single failing test with `-x -q --lf` equivalent (`pytest -q 2>&1 | grep FAILED`) and record its node id.
- [ ] **Step 3:** `cd webui/app && npm run typecheck && npm run lint && npm test` — record each result in the same file.
- [ ] **Step 4:** Commit the baseline file: `git commit -m "chore: record smart-plugs baseline"`.

---

### Task 1: `scan-http` stops writing by default; config saves keep a backup

**Files:**
- Modify: `govee_cli/commands/scan_http.py:16,53-62`
- Modify: `govee_cli/config.py:352` (`save_config`)
- Test: `tests/test_scan_http_sync.py` (create), `tests/test_config_backup.py` (create)

**Interfaces:**
- Produces: `merge_cloud_device(existing: DeviceConfig | None, sku: str, name: str | None) -> DeviceConfig` in `scan_http.py`; `config.backup_path() -> pathlib.Path` (returns `_CONFIG_PATH.with_name("config.json.bak")`, computed at call time so existing redirects cover it).

- [ ] **Step 1: Write failing tests**

```python
def test_scan_http_default_does_not_write(runner, fake_v2_devices, tmp_path):
    before = config_mod._CONFIG_PATH.read_bytes()
    result = runner.invoke(main, ["scan-http"])
    assert result.exit_code == 0
    assert config_mod._CONFIG_PATH.read_bytes() == before
    assert "Synced" not in result.output

def test_sync_merge_preserves_other_fields():
    existing = DeviceConfig(model="H6022", name="Shelf Lamp",
                            segment_calibration=SOME_CAL, static_mac="AA:BB:CC:DD:EE:FF")
    merged = merge_cloud_device(existing, "H6022", "Shelf Lamp 2")
    assert merged.name == "Shelf Lamp 2"
    assert merged.segment_calibration == SOME_CAL
    assert merged.static_mac == "AA:BB:CC:DD:EE:FF"

def test_sync_keeps_local_name_when_cloud_has_none():
    assert merge_cloud_device(DeviceConfig(model="H6004", name="Hall"), "H6004", None).name == "Hall"

def test_save_config_writes_previous_file_to_backup(tmp_config):
    save_config(cfg_a); save_config(cfg_b)
    assert json.loads(config_mod.backup_path().read_text()) == serialized(cfg_a)
```

- [ ] **Step 2:** Run `pytest tests/test_scan_http_sync.py tests/test_config_backup.py -v` → FAIL.
- [ ] **Step 3:** Change the option to `--sync/--no-sync, default=False`; implement `merge_cloud_device` with `dataclasses.replace`; in `save_config`, copy the current file to `backup_path()` (if it exists) before the atomic write.
- [ ] **Step 4:** Re-run → PASS; full `pytest -q` matches baseline + new tests.
- [ ] **Step 5:** Commit `fix(scan-http): read-only by default; sync merges; config.json.bak before every save`.

---

### Task 2: `kind`, `driver`, `driver_options` on devices; `plug_drivers` on config

**Files:**
- Modify: `govee_cli/config.py` (`DeviceConfig` :83, `GoveeConfig` :103, `_validate_model` call sites, `load_config` :283, `save_config` :352, `resolve_device_ref` :251)
- Test: `tests/test_config_kind.py` (create)

**Interfaces:**
- Produces:
  - `DeviceConfig.kind: Literal["light", "plug"] = "light"`, `.driver: str | None = None`, `.driver_options: dict[str, Any] = field(default_factory=dict)`
  - `GoveeConfig.plug_drivers: dict[str, dict[str, Any]]` (default `{}`)
  - Serialization writes `kind`/`driver`/`driver_options` **only** for plugs, so light entries round-trip byte-identically.

- [ ] **Step 1: Write failing tests**

```python
def test_old_entry_without_kind_loads_as_light(write_config):
    write_config({"devices": {"50:CE:E8:6E:80:C6:50:3F": {"model": "H6022", "name": "Shelf Lamp"}}})
    assert load_config().devices["50:CE:E8:6E:80:C6:50:3F"].kind == "light"

def test_plug_roundtrip():
    cfg.devices["tplink-cloud:8006ABCD"] = DeviceConfig(model="HS103", name="Candle Warmer",
        kind="plug", driver="tplink-cloud", driver_options={"cloud_device_id": "8006ABCD"})
    save_config(cfg)
    d = load_config().devices["tplink-cloud:8006ABCD"]
    assert (d.kind, d.driver, d.driver_options) == ("plug", "tplink-cloud", {"cloud_device_id": "8006ABCD"})

def test_plug_skips_model_validation():  # H5083 / HS103 are not in SUPPORTED_DEVICES
    load_config_with_plug(model="HS103")  # must not raise

def test_plug_without_driver_is_rejected_on_load():
    with pytest.raises(ValueError, match="plug .* has no driver"): load_config_with_plug(driver=None)

def test_non_govee_key_case_preserved_and_found_case_insensitively():
    save_plug("tplink-cloud:8006abCD")
    assert "tplink-cloud:8006abCD" in load_config().devices
    assert resolve_device_ref(load_config(), "TPLINK-CLOUD:8006ABCD")[0] == "tplink-cloud:8006abCD"

def test_light_entry_bytes_unchanged_by_roundtrip(): ...
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. Device-id validation (`_validate_device_id`) applies to lights only; plug keys must match `^[a-z0-9-]+:.+$` or be a Govee cloud id. **Step 4:** Run → PASS, full suite at baseline. **Step 5:** Commit `feat(config): device kind, driver and driver options`.

---

### Task 3: Driver interface and secrets

**Files:**
- Create: `govee_cli/plugs/__init__.py`, `govee_cli/plugs/driver.py`, `govee_cli/plugs/secrets.py`
- Modify: `tests/conftest.py` (redirect `SECRETS_PATH`, `DROPIN_DIR`, `DRIVER_STATE_DIR`), `webui/api/mock.py install()` (same three)
- Test: `tests/test_plug_secrets.py`

**Interfaces:**
- Produces (in `driver.py`, exactly as the spec's "driver interface" block), plus:
  - `PlugRef(device_id: str, name: str | None, model: str, options: Mapping[str, Any])` — `model` added to the spec's shape so drivers needing the SKU have it.
  - `DiscoveredPlug(device_id: str, name: str | None, model: str, options: dict[str, Any])`
  - `PlugState(on: bool | None, online: bool | None = None, detail: str | None = None)`
  - `DriverContext(options, secrets, state_dir, log)`, `DriverError(Exception)`, `PlugDriver` Protocol with `name`, `api_version`, `__init__(ctx)`, `turn_on`, `turn_off`, `get_state`, optional `discover`.
  - `secrets.py`: `SECRETS_PATH`, `DROPIN_DIR`, `DRIVER_STATE_DIR` (module-level Paths under `~/.config/govee-cli/`); `class Secrets: def get(self, key: str) -> str | None`; `def secrets_for(driver: str) -> Secrets`; `def set_secret(driver: str, key: str, value: str) -> None`.

- [ ] **Step 1: Write failing tests**

```python
def test_set_secret_creates_0600_file(tmp_path):  # skip chmod assert on Windows
    set_secret("tplink-cloud", "email", "a@b.c")
    assert secrets_for("tplink-cloud").get("email") == "a@b.c"
    if os.name == "posix": assert stat.S_IMODE(SECRETS_PATH.stat().st_mode) == 0o600

def test_env_overrides_file(monkeypatch):
    set_secret("tplink-cloud", "email", "file@x")
    monkeypatch.setenv("GOVEE_CLI_SECRET_TPLINK_CLOUD_EMAIL", "env@x")
    assert secrets_for("tplink-cloud").get("email") == "env@x"

def test_secrets_are_scoped_per_driver():
    set_secret("a", "k", "1"); assert secrets_for("b").get("k") is None

def test_conftest_redirects_secrets_path():
    assert str(SECRETS_PATH).startswith(str(tmp_home))
```

- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(plugs): driver interface and per-driver secrets`.

---

### Task 4: Driver registry (entry points + drop-ins)

**Files:**
- Create: `govee_cli/plugs/registry.py`
- Test: `tests/test_plug_registry.py`

**Interfaces:**
- Consumes: Task 3 types; `GoveeConfig.plug_drivers` (Task 2).
- Produces:
  - `ENTRY_POINT_GROUP = "govee_cli.plug_drivers"`, `SUPPORTED_API_VERSIONS = frozenset({1})`
  - `LoadedDriver(name: str, cls: type, source: str)`, `FailedDriver(source: str, error: str, name: str | None)`
  - `DriverRegistry(loaded: dict[str, LoadedDriver], failed: list[FailedDriver])`
  - `discover_drivers(*, eps: Iterable[EntryPoint] | None = None, dropin_dir: Path | None = None, stat: Callable[[Path], os.stat_result] = os.stat) -> DriverRegistry`
  - `get_registry() -> DriverRegistry` (process-cached), `reset_registry() -> None`
  - `instantiate(name: str, cfg: GoveeConfig) -> PlugDriver` (builds `DriverContext` from `cfg.plug_drivers.get(name, {})`, `secrets_for(name)`, `DRIVER_STATE_DIR / name` created on demand) — raises `DriverError("driver 'x' is not loaded: <reason>")` when missing or failed.

- [ ] **Step 1: Write failing tests**

```python
def test_entry_point_driver_loads(fake_ep): assert "fake" in discover_drivers(eps=[fake_ep]).loaded
def test_dropin_file_loads(tmp_path): write_dropin(tmp_path, "mine.py", FAKE_DRIVER_SRC)
    ; assert discover_drivers(eps=[], dropin_dir=tmp_path).loaded["mine"].source.endswith("mine.py")
def test_import_error_isolated(tmp_path):
    write_dropin(tmp_path, "bad.py", "raise RuntimeError('boom')"); write_dropin(tmp_path, "ok.py", OK_SRC)
    reg = discover_drivers(eps=[], dropin_dir=tmp_path)
    assert "ok" in reg.loaded and any("boom" in f.error for f in reg.failed)
def test_duplicate_name_refuses_both(): reg = ...; assert "dup" not in reg.loaded
    ; assert sum("dup" in f.error for f in reg.failed) == 2
def test_unknown_api_version_refused(): ...  # api_version = 2 → failed, "api_version 2 not supported"
def test_group_writable_dropin_refused_on_posix(): reg = discover_drivers(..., stat=fake_stat(mode=0o664))
    ; assert reg.loaded == {} and "group- or world-writable" in reg.failed[0].error
def test_permission_check_skipped_on_windows(monkeypatch): monkeypatch.setattr(os, "name", "nt"); ...
def test_builtins_are_entry_points():  # passes once Tasks 6–7 register them
    names = {ep.name for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)}
    assert {"govee", "tplink-cloud"} <= names
```

- [ ] **Step 2:** Run → FAIL (mark `test_builtins_are_entry_points` `xfail(strict=True)` until Task 7 removes the mark).
- [ ] **Step 3:** Implement. Drop-in modules are imported with `importlib.util.spec_from_file_location` under a private name (`govee_cli_dropin_<stem>`); a class qualifies if it has `name: str` and `api_version: int` and the three methods.
- [ ] **Step 4:** PASS. **Step 5:** Commit `feat(plugs): driver registry over entry points and drop-ins`.

---

### Task 5: `PlugService`, plug resolution, and the light-path guards

**Files:**
- Create: `govee_cli/plugs/service.py`
- Modify: `govee_cli/transport.py` (`resolve_target` :216, `transport_for` :201 — raise `PlugNotLightError` for a configured plug), `govee_cli/commands/_common.py:87` (translate to `NotALightError`), `webui/api/deps.py:246` (translate to HTTP 400)
- Test: `tests/test_plug_service.py`, `tests/test_plug_never_ble.py`

**Interfaces:**
- Consumes: registry `instantiate`, `get_registry`; ledger `record_mode`.
- Produces:
  - `PlugTarget(device_id: str, config: DeviceConfig, ref: PlugRef)`
  - `resolve_plug(cfg: GoveeConfig, ref: str) -> PlugTarget | None` (None when `ref` names no plug; never inspects MAC shape)
  - `PLUG_COMMANDS: dict[str, bool] = {"power on": True, "power off": False}`
  - `PowerResult(ok: bool, state: PlugState, error: str | None)`
  - `class PlugService: __init__(self, cfg: GoveeConfig, *, registry: DriverRegistry | None = None)`; `.power(target, on: bool, *, source: ledger.Source) -> PowerResult`; `.state(target) -> PlugState`; `.display_state(target) -> dict` → `{"on", "online", "detail", "assumed_from_ledger": bool, "ledger_at": str | None}`
  - `class PlugNotLightError(Exception)` in `transport.py` (no click/FastAPI import there); `class NotALightError(click.ClickException)` in `_common.py`. Both carry the message `'"{name}" is a plug; it only supports power.'`
  - `transport_for(model)` cannot see kind, so it gains `transport_for(model, *, kind: str = "light")` and returns the sentinel `"plug"` for `kind == "plug"`; every caller that branches on transport treats `"plug"` as "not mine".
  - **Isolation per driver:** each driver gets its own `ThreadPoolExecutor(max_workers=4)`; `MAX_INFLIGHT_PER_DRIVER = 4`. When a driver already has 4 unfinished calls (timed-out calls still count until they return), a new call fails fast: power → error, state → `on=None`, detail `"driver busy: 4 calls still running"`. A hung custom driver can never block another driver's plugs.

- [ ] **Step 1: Write failing tests**

```python
def test_power_on_writes_basic_ledger(fake_plug): svc.power(t, True, source="cli")
    ; assert ledger.read_one(t.device_id).mode == "basic"
def test_power_off_writes_off_ledger(...): ... == "off"
def test_driver_error_is_failure_and_state_unknown(): r = svc.power(t_err, True, source="cli")
    ; assert (r.ok, r.state.on) == (False, None) and "boom" in r.error
def test_timeout_is_error_for_power_and_unknown_for_state(slow_driver):  # timeout_s=0.2, driver sleeps 1s
    assert svc.state(t_slow).on is None and "timed out after 0.2s" in svc.state(t_slow).detail
def test_none_never_becomes_false(): assert svc.state(t_none).on is None
def test_ledger_failure_does_not_fail_command(monkeypatch): monkeypatch.setattr(ledger, "record_mode", raise_)
    ; assert svc.power(t, True, source="cli").ok
def test_display_state_assumed_from_ledger_when_unreadable(): ...  # assumed_from_ledger True, on from ledger
@pytest.mark.parametrize("ref", ["16:DA:7C:E8:B1:18:F2:9C", "Christmas Tree"])
def test_govee_shaped_plug_id_never_resolves_to_ble(ref, ble_client_spy):
    cfg = cfg_with_plug("16:DA:7C:E8:B1:18:F2:9C", name="Christmas Tree", model="H5083", driver="govee")
    with pytest.raises(PlugNotLightError): transport.resolve_target(cfg, ref)
    assert transport.transport_for("H5083", kind="plug") == "plug"
    with pytest.raises(NotALightError): _common.resolve(ctx_for(cfg), ref)
    with pytest.raises(HTTPException) as e: deps.resolve_ref(cfg, ref)
    assert e.value.status_code == 400
    assert resolve_plug(cfg, ref) is not None
    assert ble_client_spy.constructed == 0   # GoveeGATT / BleakClient never built

def test_hung_driver_does_not_block_other_driver(hang_driver, fake_plug):
    for _ in range(5): svc.state(t_hang)              # fills hang driver's slots, 5th fails fast
    assert "driver busy" in svc.state(t_hang).detail
    assert svc.state(t_fake).on is True               # other driver unaffected, returns promptly
```

- [ ] **Step 2–4:** FAIL → implement (`future.result(timeout=…)`, per-driver pools and in-flight counters) → PASS. **Step 5:** Commit `feat(plugs): PlugService with deadlines; plugs can never enter the light/BLE path`.

---

### Task 6: `tplink-cloud` driver

**Files:**
- Create: `govee_cli/plugs/drivers/__init__.py`, `govee_cli/plugs/drivers/tplink_cloud.py`
- Modify: `pyproject.toml` — add `[project.entry-points."govee_cli.plug_drivers"]` with `tplink-cloud = "govee_cli.plugs.drivers.tplink_cloud:TplinkCloudDriver"`, then **re-run `pip install -e .`** (entry points live in installed metadata; without it the driver is invisible)
- Test: `tests/test_tplink_cloud_driver.py`

**Interfaces:**
- Produces: `TplinkCloudDriver` (`name = "tplink-cloud"`, `api_version = 1`); `CLOUD_URL = "https://wap.tplinkcloud.com"`; internal `_post(url: str, body: dict) -> dict` (the single network seam tests patch). Per-plug option `cloud_device_id`. Secrets `email`, `password`. Token cache `state_dir / "token.json"`.
- Behaviour ported from pop-os `~/.local/bin/candle-warmer` (read it over `ssh pop-os`): `login` (with a per-install `terminalUUID` persisted in `state_dir`), `getDeviceList`, `passthrough` to the device's `appServerUrl` with `{"system": {"set_relay_state": {"state": 0|1}}}` / `{"system": {"get_sysinfo": {}}}`.

- [ ] **Step 1: Write failing tests**

```python
def test_turn_on_sends_relay_state_1(drv, posts): drv.turn_on(ref); assert last_passthrough(posts) == {"system": {"set_relay_state": {"state": 1}}}
def test_get_state_maps_relay_state(drv): assert drv.get_state(ref).on is True   # relay_state 1
def test_offline_device_is_unknown_not_off(drv): # getDeviceList status 0
    s = drv.get_state(ref); assert (s.on, s.online) == (None, False)
def test_missing_secrets_names_the_fix(drv_no_secrets):
    with pytest.raises(DriverError, match="govee-cli plug secret set tplink-cloud email"): drv_no_secrets.turn_on(ref)
def test_expired_token_relogs_once_under_concurrency(drv):  # two threads, first response token-expired
    run_in_threads(lambda: drv.get_state(ref), n=2); assert count_logins(posts) == 2  # initial + one refresh
def test_token_cached_in_state_dir(drv, tmp_path): drv.get_state(ref); assert (drv_state_dir / "token.json").exists()
def test_unparseable_sysinfo_is_unknown(drv): assert drv.get_state(ref).on is None
def test_discover_lists_devices_with_cloud_ids(drv): assert drv.discover()[0].options == {"cloud_device_id": "8006ABCD"}
```

- [ ] **Step 2–4:** FAIL → implement (token refresh under a `threading.Lock`) → PASS. **Step 5:** Commit `feat(plugs): tplink-cloud driver (port of candle-warmer)`.

---

### Task 7: `govee` driver and `plug scan`

**Files:**
- Create: `govee_cli/plugs/drivers/govee.py`
- Modify: `pyproject.toml` entry point `govee = "govee_cli.plugs.drivers.govee:GoveePlugDriver"`, then **re-run `pip install -e .`**; `govee_cli/commands/scan_http.py` (sockets print `plug — register with: govee-cli plug scan --sync`, never "unsupported"); remove the `xfail` from Task 4's builtins test.
- Test: `tests/test_govee_plug_driver.py`

**Interfaces:**
- Produces: `GoveePlugDriver` (`name = "govee"`, `api_version = 1`, uses `GoveeHTTPv2()` so the request meter counts it); `SOCKET_TYPE = "devices.types.socket"`; `merge_discovered(cfg: GoveeConfig, found: DiscoveredPlug, driver: str) -> bool` in `govee_cli/plugs/service.py` (True if changed).

- [ ] **Step 1: Write failing tests**

```python
def test_turn_off_sends_powerSwitch_0(drv, v2): drv.turn_off(ref_h5083); v2.turn_off.assert_called_once_with("H5083", "16:DA:7C:E8:B1:18:F2:9C")
def test_state_maps_powerSwitch(drv, v2): v2.get_state.return_value = {"online": True, "powerSwitch": 0}
    ; assert drv.get_state(ref) == PlugState(on=False, online=True)
def test_empty_powerSwitch_is_unknown(drv, v2): v2.get_state.return_value = {"online": True, "powerSwitch": ""}
    ; assert drv.get_state(ref).on is None
def test_discover_returns_only_sockets(drv, v2): assert [p.model for p in drv.discover()] == ["H5083"]
def test_rescan_after_rename_updates_name_keeps_options(cfg):  # Review Focus 4
    merge_discovered(cfg, DiscoveredPlug("16:DA:…", "Tree", "H5083", {}), "govee")
    cfg.devices["16:DA:7C:E8:B1:18:F2:9C"].driver_options["x"] = 1
    merge_discovered(cfg, DiscoveredPlug("16:DA:…", "Xmas Tree", "H5083", {}), "govee")
    d = cfg.devices["16:DA:7C:E8:B1:18:F2:9C"]; assert (d.name, d.driver_options, len(cfg.devices)) == ("Xmas Tree", {"x": 1}, 1)
```

- [ ] **Step 2–4:** FAIL → implement → PASS (incl. Task 4 builtins test). **Step 5:** Commit `feat(plugs): govee plug driver, discovery by socket type`.

---

### Task 8: CLI — `plug` group, kind-aware `power`, `info`

**Files:**
- Create: `govee_cli/commands/plug.py`
- Modify: `govee_cli/cli.py` (register), `govee_cli/commands/power.py:32`, `govee_cli/commands/info.py:16`
- Test: `tests/test_plug_cli.py`

**Interfaces:**
- Produces CLI: `plug list`, `plug on <ref>`, `plug off <ref>`, `plug state <ref>`, `plug scan [--driver NAME] [--sync]`, `plug add --driver NAME --id ID --name NAME [--model M] [--option k=v ...]`, `plug drivers`, `plug secret set <driver> <key>` (prompt, `hide_input=True`). Exit 1 on any failed power command; `state` exits 0 and prints `unknown (<detail>)` when unknown.

- [ ] **Step 1: Write failing tests**

```python
def test_plug_on_prints_readback(runner, fake_plug): r = runner.invoke(main, ["plug", "on", "Fake"]); assert "on" in r.output and r.exit_code == 0
def test_plug_on_failure_exits_1(...): ...
def test_state_unknown_never_prints_off(...): assert "unknown" in out and " off" not in out
def test_power_command_routes_plugs(runner): assert runner.invoke(main, ["power", "off", "--device", "Fake"]).exit_code == 0
def test_light_command_on_plug_fails_fast(runner): r = runner.invoke(main, ["brightness", "50", "--device", "Fake"])
    ; assert r.exit_code != 0 and '"Fake" is a plug; it only supports power.' in r.output
def test_info_for_plug_shows_kind_driver_source(...): ...
def test_drivers_lists_failed_with_reason(...): ...
def test_scan_without_sync_writes_nothing(...): ...
```

- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(cli): plug commands; power is kind-aware; light commands refuse plugs`.

---

### Task 9: Groups with mixed kinds

**Files:**
- Modify: `govee_cli/commands/group.py` (`run` :161, `group_state` :75)
- Test: `tests/test_group_plugs.py`

**Interfaces:** Consumes `PlugService`, `resolve_plug`, `PLUG_COMMANDS`. Members are partitioned by `DeviceConfig.kind` **before** the `transport_for(model)` calls at `group.py:102,194`. Also partition in the webui groups router (`webui/api/routers/groups.py:64,104,130`).

- [ ] **Step 1: Write failing tests**

```python
def test_plug_member_never_reaches_transport_for(...): spy on transport_for; assert "H5083" not in spy.models
def test_power_hits_lights_and_plugs(...): assert fake_plug.calls == ["on"] and light_v2.turn_on.called
def test_non_power_command_skips_plugs_with_reason(...): assert 'skipped "Fake": a plug only supports power' in out
def test_plugs_run_in_parallel(...): # two plugs sleeping 0.5s each, deadline 2s → total < 0.9s
def test_all_plugs_offline_exits_1_and_reports_each(...):  # Review Focus 5
    assert r.exit_code == 1 and out.count("offline") == 2 and "✅" not in out
def test_group_state_prints_plug_without_light_fields(...): assert "brightness" not in plug_line
```

- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(groups): plugs join groups; power runs in parallel`.

---

### Task 10: Room scenes — capture, plan, restore, authored entries

**Files:**
- Modify: `govee_cli/room_scenes.py` (`CapturedDevice` :49, `RestoreStep` :84, `_captured_device_from_dict` :122, `captured_from_authored` :285, `_plan_device` :423); `govee_cli/room_restore.py` (`_execute_step` :223); the capture path (`govee_cli/commands/room.py` and `webui/api/routers/rooms.py` capture handler); rooms request schema in `webui/api/schemas.py`
- Test: `tests/test_room_scenes_plugs.py`

**Interfaces:**
- Produces: `CapturedDevice.power: Optional[bool]`; `CapturedDevice.brightness: Optional[int]`; `CapturedDevice.kind: Literal["light", "plug"] = "light"` (last field); `RestoreStep.device_kind: Literal["light", "plug"] = "light"`. A plug's `mode` is `"basic"` (on), `"off"`, or `"unknown"` (state unreadable at capture); `power` is `True`, `False`, or **`None`** for unknown — never `False` for "could not tell". `GET /rooms` and `room-scene-card.tsx` render `None` as "unknown". Authored plug entry shape: `{"device": "<ref>", "power": true|false}`.

- [ ] **Step 1: Write failing tests**

```python
def test_old_scene_file_loads_unchanged(): assert read_scene("sleep mode").devices[0].kind == "light"  # fixture with int brightness
def test_plan_plug_on_is_single_power_step(): assert [s.kind for s in plan_restore(scene_with(plug_on))] == ["power"]
def test_plan_plug_off(): ...  payload == {"on": False}
def test_plan_plug_unknown_is_skipped_with_reason(): assert step.skipped_reason == "plug state was unreadable at capture"
def test_capture_unreadable_plug_records_unknown(...): assert (captured.mode, captured.power) == ("unknown", None)
def test_rooms_api_renders_unknown_plug_power_as_null(client): assert plug_row(client.get("/api/v1/rooms").json())["power"] is None
def test_restore_routes_plug_step_to_service(...): assert fake_plug.calls == ["off"]
def test_restore_plug_failure_reported_not_raised(...): assert result.devices[0].ok is False
def test_authored_plug_entry(): d = captured_from_authored({"device": "Fake", "power": True}, model="HS103")
    ; assert (d.kind, d.mode, d.brightness) == ("plug", "basic", None)
```

- [ ] **Step 2–4:** FAIL → implement → PASS (incl. existing `tests/test_room_*`). **Step 5:** Commit `feat(rooms): plugs in room scenes`.

---

### Task 11: Native schedule rules for plugs

**Files:**
- Modify: `govee_cli/commands/daemon.py:205` (`fire_rule` — the single firing path for both the CLI daemon and the sidecar; add the plug branch after the `room_scene` branch and **before** the `asyncio.run(_execute_rule_detail…)` hand-off, which calls `resolve_target` at :456), the rule-save validators (`govee_cli/commands/schedule.py:436`, `webui/api/routers/schedules.py:270`)
- Test: `tests/test_schedule_plugs.py`

**Interfaces:** Consumes `resolve_plug`, `PLUG_COMMANDS`, `PlugService`. Produces `validate_plug_rule(cfg: GoveeConfig, device: str | None, command: str) -> str | None` in `govee_cli/plugs/service.py` (error text or None).

- [ ] **Step 1: Write failing tests**

```python
def test_plug_rule_fires_through_service(...): assert fire_rule(rule, dry_run=False) == ("ok", ANY) and fake_plug.calls == ["on"]
def test_plug_rule_dry_run_sends_nothing(...): assert fake_plug.calls == []
def test_saving_plug_rule_with_light_command_rejected(...): assert validate_plug_rule(cfg, "Fake", "color FF0000") == "a plug rule takes 'power on' or 'power off'"
def test_missing_driver_at_fire_time_is_error(...): res, msg = fire_rule(...); assert res == "error" and "not loaded" in msg
def test_deleted_plug_at_fire_time_is_error(...): ...
```

- [ ] **Step 2–4:** FAIL → implement (plug branch runs **before** `resolve_target`) → PASS. **Step 5:** Commit `feat(schedule): native rules can switch plugs`.

---

### Task 12: Sidecar API and mock

**Files:**
- Modify: `webui/api/routers/devices.py` (`list_devices` :48, `get_device_state` :125, `set_power` :202, light routes :207–228), `webui/api/schemas.py`, `webui/api/mock.py` (fake driver + seeded plugs)
- Create: `webui/api/routers/plugs.py` (`GET /api/v1/plugs/drivers`), registered in `webui/api/main.py`
- Test: `tests/test_webui_plugs.py`

**Interfaces:**
- Produces JSON: device summary gains `kind`; plugs add `driver` and `plug_state: {on, online, detail, assumed_from_ledger, ledger_at}`; light-only fields are `null` for plugs. `GET /plugs/drivers` → `{"loaded": [{name, source, api_version}], "failed": [{source, name, error}]}`. Light routes on a plug → 400 with the `NotALightError` text.
- **Polling cost:** `GET /devices` is polled (~26 req/min measured with a dashboard open). Plug state goes through the existing state `TTLCache` (`deps.get_state_cache`, key `plug:<device_id>`, invalidated on a power write), and uncached reads run concurrently off the event loop (`asyncio.gather` over `asyncio.to_thread(svc.state, t)`), so one slow plug never serialises the list. Test: two plugs each sleeping 0.5s → `GET /devices` returns in < 0.9s, and a second call within the TTL makes zero driver calls.
- Mock seeds (fake driver `mock`): `Mock Plug On`, `Mock Plug Off`, `Mock Plug Unknown` (`on=None`), `Mock Plug Offline`, `Mock Plug Slow` (`timeout_s=0.2`, sleeps 1s), `Mock Plug Orphan` (driver `broken`, a drop-in that raises at import). Mock never loads real drivers.

- [ ] **Step 1: Write failing tests**

```python
def test_devices_lists_plug_with_state(client): p = by_name(client.get("/api/v1/devices").json(), "Mock Plug On")
    ; assert p["kind"] == "plug" and p["plug_state"]["on"] is True and p["brightness"] is None
def test_put_power_on_plug(client): assert client.put("/api/v1/devices/Mock Plug Off/power", json={"on": True}).status_code == 200
def test_brightness_on_plug_is_400(client): r = client.put("/api/v1/devices/Mock Plug On/brightness", json={"value": 50})
    ; assert r.status_code == 400 and "only supports power" in r.text
def test_orphan_plug_reports_driver_failure_not_off(client):  # Review Focus 3
    p = by_name(devices(client), "Mock Plug Orphan"); assert p["plug_state"]["on"] is None and "driver failed to load" in p["plug_state"]["detail"]
def test_other_plugs_still_work_with_broken_driver(client): ...
def test_drivers_endpoint_lists_failed(client): ...
def test_openapi_includes_plug_state(client): assert "plug_state" in json.dumps(client.get("/openapi.json").json())
```

- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat(api): plugs in the sidecar; mock seeds every plug state`.

---

### Task 13: Console — plug plate, plug detail, rooms and rules editors, drivers list

**Files:**
- Modify: `webui/app/src/lib/api.ts` (`DeviceSummary`), `webui/app/src/app/page.tsx` (render `PlugPlate` when `kind === "plug"`), `webui/app/src/app/device/[ref]/page.tsx` (plug detail: no 3D stage mounted), `webui/app/src/components/rooms/authored-scene-dialog.tsx` + `authored-scene.ts` (plug rows: on/off only), `webui/app/src/components/rooms/room-scene-card.tsx` (plug rows; `power: null` → "unknown"), `webui/app/src/app/schedules/page.tsx` rule editor (plugs in the device picker; plug rules restrict command to power on/off), `webui/app/src/app/settings/page.tsx` (drivers list)
- Create: `webui/app/src/components/device/plug-plate.tsx`, `webui/app/src/components/device/plug-caption.ts` + `plug-caption.test.ts`
- Modify: `scripts/verify_ui.py` (shoot every mock plug state, desktop 1440x900 and phone 390x844, both themes)

**Interfaces:**
- Produces: `plugCaption(state: PlugState, now: Date): string` — exact copy:
  - on/off live: `"on"` / `"off"`
  - unknown, no ledger: `"state unknown — <detail>"`
  - unknown with ledger: `"last commanded <on|off> at HH:MM — state unreadable"`
  - offline: `"offline"`
- Built from `components/ui` primitives (`Panel`, `Switch`, `StatusDot`, `Pressable`); caption wraps, never `truncate`, carries `relative z-20`.

- [ ] **Step 1:** Write `plug-caption.test.ts` asserting each string above, and that no branch returns `"off"` for `on === null`.
- [ ] **Step 2:** `npm test` → FAIL. **Step 3:** Implement components. **Step 4:** `npm run typecheck && npm run lint && npm test` → PASS.
- [ ] **Step 5:** Run `python3 scripts/verify_ui.py` (mock stack); open and look at every plug screenshot at both sizes; record in the PR what each showed. Run `scripts/viewport_audit.py --check` **on pop-os only** (baseline is Linux-specific) or state that it was not run.
- [ ] **Step 6:** Commit `feat(console): plug plates, detail, editors and drivers list`.

---

### Task 14: Custom-driver guide with a tested example

**Files:**
- Create: `docs/plug-drivers.md`, `examples/plug_drivers/cli_wrapper.py`
- Test: `tests/test_example_driver.py`

**Interfaces:** `examples/plug_drivers/cli_wrapper.py` defines `CliWrapperDriver` (`name = "cli-wrapper"`), options `{"argv_on": [...], "argv_off": [...], "argv_state": [...], "on_pattern": "...", "timeout_s": 5}` — the user's own code choosing to call `subprocess.run(argv, timeout=…, capture_output=True)`; non-zero exit → `DriverError`; output matching neither pattern → `on=None`.

- [ ] **Step 1:** Tests load the example via the drop-in path (`discover_drivers(eps=[], dropin_dir=examples/plug_drivers)`) and drive it against `sys.executable -c` stand-ins: on/off/state mapping, non-zero exit → `DriverError`, garbage → `None`, hang → `DriverError` naming the timeout.
- [ ] **Step 2–4:** FAIL → write the example and the guide (interface, the unknown rule, timeouts, secrets, state_dir, packaging via entry point, drop-in permissions) → PASS.
- [ ] **Step 5:** Commit `docs(plugs): custom driver guide with a tested example`.

---

### Task 15: Docs, review, PR

- [ ] **Step 1:** Update `CLAUDE.md` (a "Plugs" section: kind, drivers, the unknown rule, the never-BLE rule, scan-http no longer syncs by default, new state files), `wiki/projects/govee-cli.md` and its `wiki/INDEX.md` row.
- [ ] **Step 2:** Full `pytest -q`, `mypy govee_cli`, `ruff check govee_cli`, console `typecheck/lint/test`; compare with the Task 0 baseline and paste both.
- [ ] **Step 3:** Whole-branch review by the `adversarial-reviewer`; fix findings.
- [ ] **Step 4:** Open the PR to `main`; link it.

---

### Task 16: Deploy and candle-warmer cutover (pop-os, after merge)

Run only outside 06:15–06:45 and not across a warmer firing minute (05:00, 11:00, 15:00, 21:00).

- [ ] **Step 1:** Capture: `crontab -l`, `wake-ramp status`, `candle-warmer state`, `cp ~/.config/govee-cli/config.json ~/.config/govee-cli/config.json.pre-plugs`.
- [ ] **Step 2:** `git pull`, `pip install -e .` (wait for it), `./deploy/install-services.sh`. Then `govee-cli info --device "Light Bars"` exits 0; diff `wake-ramp status` and `crontab -l` against Step 1 — identical.
- [ ] **Step 3:** `govee-cli plug drivers` lists `govee` and `tplink-cloud`. `govee-cli plug scan --driver govee --sync` registers "Christmas Tree" (H5083).
- [ ] **Step 4:** Copy the Kasa credentials from `~/.config/kasa-cloud/env` (what the crontab sources today; the vault's "unit file" claim is stale) into `secrets.json` on pop-os without printing them (`govee-cli plug secret set` fed from that file in one shell, values never echoed). `govee-cli plug scan --driver tplink-cloud --sync`. `govee-cli plug state "Candle Warmer"` agrees with `candle-warmer state`.
- [ ] **Step 5:** Hardware evidence: switch each plug off and on from the CLI and from the console, reading state back each time; ask Luke one yes/no per plug that the physical state matched. Capture and restore a room scene containing a plug. Check the `govee-lights` connector tool list shows `plug_state`.
- [ ] **Step 6:** Create the four warmer rules disabled (05:00 on, 11:00 off, 15:00 on, 21:00 off, daily). The crontab holds three lines (`0 5,15` on; `0 11` off with a one-off `!= 2026-11-22` guard, now expired, so it is not carried over; `0 21` off). Just after a crontab firing, enable the rules and comment out those three lines in the same step.
- [ ] **Step 6b:** Update the pop-os skills that say a bare `scan-http` re-syncs (`~/.claude/skills/govee-cli/SKILL.md:175`, `references/h6056-recovery.md:63`, `~/.claude/skills/smart-home/SKILL.md:98`) to `scan-http --sync`, and mention `govee-cli plug ...` in `smart-home/SKILL.md`'s device table.
- [ ] **Step 7:** After a full day: four `ok` results in `schedule-state.json`, each matching `plug state`. Then delete the commented crontab lines; keep `~/.local/bin/candle-warmer` for rollback. Update the vault note `smart-home-control-surface` (via the vault skill) with the new path.
