/**
 * Typed client for the govee-cli sidecar (WEBUI_SPEC.md §4).
 *
 * Every response shape here mirrors the FastAPI routers exactly; when the
 * sidecar changes, this file and the spec change together. Errors arrive as
 * {error:{code,message}} — they are unwrapped into ApiError so UI code can
 * toast `err.message` directly.
 */

export type Transport = "cloud-v1" | "cloud-v2" | "ble" | "plug";

/** Smart plugs entered the config registry with `kind: "plug"`. A sidecar
 *  older than that release omits the field, and every reader must treat the
 *  absence as a light — never as a plug. */
export type DeviceKind = "light" | "plug";

/** `GET /devices`'s plug state block. `on` is `null` when the driver could
 *  not tell; `assumed_from_ledger` means `on` is the last value this machine
 *  *commanded*, with `ledger_at` saying when. That is not measured state and
 *  no surface may render it as such. */
export interface PlugState {
  on: boolean | null;
  online: boolean | null;
  detail: string | null;
  assumed_from_ledger: boolean;
  ledger_at: string | null;
}

/** One loaded plug driver from `GET /plugs/drivers`. */
export interface PlugDriver {
  name: string;
  source: string;
  api_version: number;
}

/** A driver source that did not load; `name` is null if it never got that far. */
export interface FailedPlugDriver {
  source: string;
  name: string | null;
  error: string;
}

export interface PlugDrivers {
  loaded: PlugDriver[];
  failed: FailedPlugDriver[];
}

export interface LightColor {
  hex: string;
  rgb: [number, number, number];
}

export interface Capabilities {
  segments: boolean;
  segment_brightness: boolean;
  scenes: boolean;
  diy: boolean;
  music: boolean;
  toggles: string[];
  temp_min: number;
  temp_max: number;
  segment_count_cloud: number;
  segment_count_ble: number;
  prefer_ble_effects: boolean;
  /** 0 on a model with no addressable matrix (e.g. H6008) — the paint
   *  studio tab does not appear in that case. */
  matrix_rows: number;
  matrix_cols: number;
  /** True when the last column wraps to touch column 0 (H6022's drum). */
  matrix_wrap_col: boolean;
}

/** WEBUI_V3_SPEC.md §3 — the active-mode ledger's read-side merge result.
 *  Never a guess: `mode`/`confidence` are honest about what can and can't be
 *  known from the cloud (scene/diy/music/snapshot/segments/effect can never
 *  read back above "assumed" — see §3.4). `mode: "unknown"` must render as
 *  unknown, never be treated as an implicit "basic". */
export type ActiveModeKind =
  | "off"
  | "basic"
  | "scene"
  | "diy"
  | "music"
  | "snapshot"
  | "segments"
  | "effect"
  | "unknown";

export type ActiveModeConfidence = "confirmed" | "assumed" | "external" | "unknown";

export type ActiveModeSource = "cli" | "webui" | "schedule" | "group" | null;

export interface ActiveMode {
  mode: ActiveModeKind;
  label: string | null;
  confidence: ActiveModeConfidence;
  source: ActiveModeSource;
  set_at: string | null;
  age_seconds: number | null;
}

/** Normalised device state — the shape every state-bearing endpoint returns.
 *  Nullable fields are unknowns: BLE devices report no readable state.
 *  `active` is always present (never optional) — a device with no ledger
 *  history still gets an honest `{mode: "unknown", ...}` object, not an
 *  absent field a caller might mistake for "not implemented yet". */
export interface DeviceState {
  ref: string;
  id: string;
  model: string | null;
  name: string | null;
  /** "plug" only on a smart-plugs sidecar; absent means light. */
  kind?: DeviceKind;
  /** Plug rows only: the configured driver name. */
  driver?: string | null;
  /** Plug rows only. A light leaves this null/absent. */
  plug_state?: PlugState | null;
  transport: Transport;
  online: boolean | null;
  power: boolean | null;
  brightness: number | null;
  color: LightColor | null;
  color_temp_k: number | null;
  capabilities?: Capabilities;
  active: ActiveMode;
}

export interface DeviceSummary {
  ref: string;
  id: string;
  model: string | null;
  name: string | null;
  /** "plug" only on a smart-plugs sidecar; absent means light. */
  kind?: DeviceKind;
  /** Plug rows only: the configured driver name. */
  driver?: string | null;
  /** Plug rows only. The provenance-carrying state block; a light's is null. */
  plug_state?: PlugState | null;
  transport: Transport;
  online: boolean | null;
  power: boolean | null;
  brightness: number | null;
  color: LightColor | null;
  color_temp_k: number | null;
  /**
   * Absent or `null` whenever the sidecar could not speak for this device.
   *
   * Two separate causes, and the type has to admit both. `list_devices`
   * swallows a failed read into `state = {}` so one offline lamp does not blank
   * the grid — every field including `active` then comes back `null`. And a
   * sidecar older than the commit that added `"active"` to that payload omits
   * the key altogether, so it reads `undefined`. Typed as required, either one
   * crashed the entire console on the first dereference, because TypeScript
   * casts responses here rather than validating them and a compiler cannot see
   * the wire.
   *
   * Missing means exactly what `mode: "unknown"` means: no record, so claim
   * nothing. Guard with a truthiness check, never `!== null` alone.
   */
  active?: ActiveMode | null;
}

/** A plug's single-device shape (`GET /devices/{ref}/state` and the PUT
 *  responses). `capabilities` is null because a plug has no light transport
 *  to describe; a fabricated all-false block would claim one. */
export interface PlugDetail extends DeviceSummary {
  kind: "plug";
  plug_state: PlugState;
  capabilities?: null;
}

/** WEBUI_V3_SPEC.md §6.5 — replaces the old flat `scheduler: boolean`.
 *  `native` is this process's embedded APScheduler-less poll runner;
 *  `external` summarises crontab-driven automation (wake-ramp and any other
 *  govee-cli cron line) the native runner knows nothing about. */
export interface SchedulerLastFire {
  rule_id: string;
  name: string;
  at: string;
  ok: boolean;
  error?: string;
}

export interface SchedulerNativeHealth {
  alive: boolean;
  poll_seconds: number | null;
  last_cycle_at: string | null;
  last_fire: SchedulerLastFire | null;
  /** Issue #2: this sidecar's relation to the owner lock. */
  lock_status?: "owner" | "waiting" | "disabled";
  /** Issue #2: the owner record (same shape as ScheduleList.owner minus
   *  this_process). `alive` above is kept for compatibility; no UI reads it,
   *  because a live thread can be waiting on another process's lock. */
  owner?: Omit<SchedulerOwner, "this_process"> | null;
}

export interface SchedulerExternalHealth {
  crontab_readable: boolean;
  error: string | null;
  wake_ramp_armed: boolean | null;
  entry_count: number;
}

export interface SchedulerHealth {
  native: SchedulerNativeHealth;
  external: SchedulerExternalHealth;
}

export interface Health {
  status: string;
  version: string;
  mock: boolean;
  scheduler: SchedulerHealth;
}

export interface FirmwareScene {
  name: string;
  param_id: number;
  scene_id: number;
}

export interface DiyScene {
  name: string;
  value: number;
}

export interface Snapshot {
  name: string;
  value: number;
}

export interface MusicMode {
  key: string;
  value: number;
}

export interface ToggleInfo {
  instance: string;
  verified: boolean;
}

export interface EffectInfo {
  file: string;
  name: string;
  fps: number;
  loop: boolean;
  segments: number;
  segment_ids: number[];
}

export interface PlayingEffect {
  device: string;
  file: string;
  fps: number;
  transport: string;
  started_at: string;
}

/** Issue #2. Every datetime string here is ISO-8601 carrying the offset of the
 *  schedule's zone (NOT the browser's), floored to the minute. Never parse
 *  these into a `Date` for display: `schedule-format.ts` slices the wall
 *  time out of the string so the browser's zone cannot shift it. */
export interface ScheduleRule {
  id: string;
  name: string;
  /** Canonical: "06:30", "sunset", "sunset-1h15m". */
  time: string;
  days: string[];
  command: string;
  enabled: boolean;
  device: string | null;
  room_scene: string | null;
  next_run: string | null;
  /** Set iff next_run is null: "paused", "no location", "room scene 'X' missing…". */
  next_run_reason: string | null;
  /** Today's computed fire minute, past or future (G3). The timeline plots this. */
  today_fire: string | null;
  today_reason: string | null;
  target_problem: string | null;
  last_result: "ok" | "error" | "missed" | "skipped" | "would_fire" | null;
  last_detail: string | null;
  last_at: string | null;
  missed_minute: string | null;
}

export interface SchedulerOwner {
  state: "running" | "stale" | "nobody" | "unknown";
  kind: "sidecar" | "daemon" | null;
  dry_run: boolean;
  pid: number | null;
  host: string | null;
  started_at: string | null;
  last_cycle_at: string | null;
  poll_seconds: number | null;
  stale_since: string | null;
  detail: string | null;
  /** Seconds since the last heartbeat, measured server-side at request time.
   *  The ISO fields are minute-floored, so never derive an age from them. */
  last_cycle_age_seconds?: number | null;
  /** This sidecar's relation to the lock. "waiting" = another process holds it. */
  this_process: "owner" | "waiting" | "disabled";
}

export interface ScheduleLocation {
  latitude: number | null;
  longitude: number | null;
  timezone: string;
  timezone_source: "config" | "host";
  /** "Rochester, New York, United States" when picked by city; null for raw coordinates. */
  name?: string | null;
}

/** `GET /config/cities?q=` (city search for Settings > Location). */
export interface CityMatch {
  name: string;
  region: string | null;
  country: string | null;
  label: string;
  latitude: number;
  longitude: number;
  timezone: string | null;
  population: number | null;
}

export interface CitySearch {
  query: string;
  matches: CityMatch[];
  /** "offline" means the online geocoder failed and astral's bundled list answered. */
  source: "open-meteo" | "offline";
  error: string | null;
}

export interface ScheduleList {
  schedules: ScheduleRule[];
  owner: SchedulerOwner;
  location: ScheduleLocation;
  /** Server "now" in the schedule's zone. Today/Tomorrow labels compare to this. */
  now: string;
  last_fire: { rule_id: string; rule_name: string; at: string; result: string } | null;
  /** false -> last results render "unknown", never "none yet". */
  state_readable: boolean;
}

/** POST /schedules and PUT /schedules/{id}. Exactly one target. */
export interface ScheduleWrite {
  name: string;
  time: string;
  days: string[];
  command: string;
  device?: string | null;
  room_scene?: string | null;
  enabled?: boolean;
}

export interface SchedulePreview {
  canonical_time: string | null;
  /** Grammar error, user-facing. */
  error: string | null;
  /** Today's raw sunrise/sunset for sun rules. */
  event_time: string | null;
  today_fire: string | null;
  next_run: string | null;
  reason: string | null;
  location: ScheduleLocation;
}

export interface GroupRunResult {
  ref: string;
  id: string;
  ok: boolean;
  error?: string;
}

/* -------------------------------------------------- matrix paint studio §5 */

export interface EffectKeyframe {
  t: number;
  /** 6-digit hex, no leading "#" — matches `scenes/*.json` on disk. */
  color: string;
}

export interface EffectSegment {
  id: number;
  keyframes: EffectKeyframe[];
}

/** The full body of one `scenes/*.json` file — `GET /effects/{file}`.
 *  Distinct from `EffectInfo` (list metadata: segment *count*, not the
 *  keyframes themselves) — this is what the paint studio re-loads onto the
 *  canvas for editing. `description` is optional: hand-authored scene files
 *  may carry one, but `POST /effects` never writes it. */
export interface EffectBody {
  name: string;
  description?: string;
  segments: EffectSegment[];
  loop: boolean;
  fps: number;
}

export interface EffectCreateRequest {
  device: string;
  name: string;
  segments: EffectSegment[];
  loop?: boolean;
  fps?: number;
  force?: "ble" | "cloud";
}

/** §5.3 — the paint studio's honesty mechanism: the default segment→matrix
 *  boundary guess is a hypothesis until a human confirms it against the lit
 *  hardware. `calibrated: false` is the normal, expected state for a device
 *  nobody has calibrated yet — never an error. */
export interface SegmentCalibration {
  calibrated: boolean;
  boundaries: number[] | null;
  permutation: number[] | null;
  calibrated_at: string | null;
}

export interface SegmentCalibrationRequest {
  boundaries: number[];
  permutation: number[];
}

/* ------------------------------------------------------- schedule truth §6 */

export type CrontabSource = "crontab" | "spool" | "snapshot" | "none";
export type ScheduleConfidence = "exact" | "estimated" | "unknown";
export type ExternalEntryKind = "wake-ramp" | "cron";

/** `source` says which of three routes actually answered (live `crontab -l`,
 *  the spool file, or a cached snapshot); `stale_seconds` is set only for
 *  the snapshot route — a cached answer must never be presented as live. */
export interface CrontabStatus {
  readable: boolean;
  error: string | null;
  checked_at: string;
  source: CrontabSource;
  stale_seconds: number | null;
}

export interface WakeRampStatus {
  armed_date: string | null;
  weekdays_always: boolean | null;
  cron_installed: boolean | null;
  today_will_run: boolean | null;
}

export interface ExternalScheduleEntry {
  id: string;
  kind: ExternalEntryKind;
  raw_line: string | null;
  cron_expr: string | null;
  command: string;
  device_hint: string | null;
  duration_minutes: number | null;
  wake_ramp_status: WakeRampStatus | null;
  next_fire: string | null;
  next_fire_confidence: ScheduleConfidence;
  today_occurrences: string[];
  today_occurrences_truncated: boolean;
  parse_error: string | null;
}

export interface ExternalSchedule {
  crontab: CrontabStatus;
  entries: ExternalScheduleEntry[];
}

/* ------------------------------------------------ request meter + rooms §10 */

/** WEBUI_V3_SPEC.md §10.2 — measured counts only, never a percentage of a
 *  limit we invented. `budget_per_day` is `null` whenever the user has not
 *  opted into `request_budget_per_day`; a percentage may only be shown
 *  against that number, and only when it is set. `minutes` is always 60
 *  entries, oldest first, zero-filled for gaps — no holes to misread as a
 *  quiet period that wasn't actually quiet. */
export interface MeterSnapshot {
  day: string;
  v2_today: number;
  v1_today: number;
  rate_limited_today: number;
  errors_today: number;
  v2_last_minute: number;
  v2_last_hour: number;
  minutes: [string, number][];
  budget_per_day: number | null;
}

/** §10 T19 — one captured device inside a room scene, verbatim from
 *  `ledger.read_one()` plus the live basics. `mode`/`label`/`payload` are
 *  never invented here — see `ActiveModeKind`'s `"unknown"` case. */
export interface CapturedDevice {
  device_id: string;
  model: string | null;
  /** A captured plug states only its power; `null` means it was unreadable
   *  at capture and is skipped on restore, never guessed. */
  power: boolean | null;
  brightness: number | null;
  color: [number, number, number] | null;
  color_temp_k: number | null;
  mode: ActiveModeKind;
  label: string | null;
  payload: Record<string, unknown> | null;
  /** Files written before smart plugs have no `kind` and load as light. */
  kind?: DeviceKind;
}

/** `GET /rooms` list item. Carries the full capture, not just counts: room
 *  scenes are a local file, so the devices cost nothing extra to send, and a
 *  card can only tint itself from the palette it actually captured if it has
 *  that palette on hand. */
export interface RoomSceneSummary {
  name: string;
  created_at: string;
  /** Issue #2. Captured from live state, or hand-authored in the Rooms editor. */
  source: "captured" | "authored";
  /** Free text, e.g. "imported from profiles/day.json". */
  note: string | null;
  device_count: number;
  unknown_count: number;
  devices: CapturedDevice[];
}

/** `POST /rooms` response — the saved scene plus the devices whose mode was
 *  `"unknown"` at capture time (§10, T22), so the capture UI can tell the
 *  user their capture is incomplete before they rely on it. */
export interface RoomSceneCaptureResult extends RoomSceneSummary {
  /** Refs whose mode was `"unknown"` at capture time. A capture taken while
   *  devices read unknown is close to worthless, and the user should learn
   *  that here rather than at restore time. */
  unknown: string[];
}

export interface RoomSceneRestoreStepResult {
  ref: string;
  ok: boolean;
  skipped_reason?: string;
  error?: string;
  /** Issue #2: "DIY 'old' is now named 'new'", "ledger cleared: partial apply". */
  notes?: string[];
}

/** Issue #2, G7: one device row in a hand-authored room scene.
 *
 *  A light row uses `device_id`; a plug row uses `device` and `power` only —
 *  a plug has no brightness, colour, temperature or scene to store, and the
 *  server rejects a plug entry carrying any light field. */
export interface AuthoredLightInput {
  device_id: string;
  power: boolean;
  brightness: number;
  mode: "colour" | "white" | "diy" | null;
  color?: string | null;
  color_temp_k?: number | null;
  diy_value?: number | null;
  diy_name?: string | null;
}

export interface AuthoredPlugInput {
  device: string;
  power: boolean;
}

export type AuthoredDeviceInput = AuthoredLightInput | AuthoredPlugInput;

export interface RoomSceneReferences {
  name: string;
  /** Names of schedule rules whose room_scene is this scene. */
  rules: string[];
}

/** `POST /rooms/{name}/restore` response. One failing or skipped device
 *  never aborts the rest — `ok` is the aggregate, `results` is per-device. */
export interface RoomSceneRestoreResult {
  name: string;
  ok: boolean;
  results: RoomSceneRestoreStepResult[];
}

/** `PUT /devices/{ref}/active-mode` body (§10 T23) — corrects the ledger's
 *  record of what is playing. `mode` is constrained server-side to
 *  `ActiveModeKind`; this route sends no device command. */
export interface ActiveModeSetRequest {
  mode: ActiveModeKind;
  label?: string | null;
  payload?: Record<string, unknown> | null;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api/v1${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...init?.headers },
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, "network", "Sidecar unreachable on :6057");
  }

  if (!response.ok) {
    let message = `${response.status} ${response.statusText}`;
    let code = "http_error";
    try {
      const body = (await response.json()) as {
        error?: { code?: string; message?: string };
      };
      if (body.error?.message) message = body.error.message;
      if (body.error?.code) code = body.error.code;
    } catch {
      // non-JSON error body — fall back to status text
    }
    throw new ApiError(response.status, code, message);
  }

  // 204 No Content (DELETE /active-mode, PUT /segment-calibration) carries no
  // body — calling .json() on it throws a SyntaxError on an empty string.
  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

function post<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, { method: "POST", body: JSON.stringify(body ?? {}) });
}

function put<T>(path: string, body: unknown): Promise<T> {
  return request<T>(path, { method: "PUT", body: JSON.stringify(body) });
}

function del<T>(path: string): Promise<T> {
  return request<T>(path, { method: "DELETE" });
}

/* ---------------------------------------------------------------- queries */

export const api = {
  health: () => request<Health>("/health"),

  devices: () =>
    request<{ devices: DeviceSummary[] }>("/devices").then((r) => r.devices),

  deviceState: (ref: string) =>
    request<DeviceState>(`/devices/${encodeURIComponent(ref)}/state`),

  discover: () => post<{ devices: DeviceSummary[] }>("/devices/discover"),

  setPower: (ref: string, on: boolean) =>
    put<DeviceState>(`/devices/${encodeURIComponent(ref)}/power`, { on }),

  /** The same route as `setPower`, typed for a plug's response (a summary
   *  carrying `plug_state`, not a light's `DeviceState`). */
  setPlugPower: (ref: string, on: boolean) =>
    put<PlugDetail>(`/devices/${encodeURIComponent(ref)}/power`, { on }),

  plugDrivers: () => request<PlugDrivers>("/plugs/drivers"),

  setBrightness: (ref: string, value: number) =>
    put<DeviceState>(`/devices/${encodeURIComponent(ref)}/brightness`, { value }),

  setColor: (ref: string, hex: string) =>
    put<DeviceState>(`/devices/${encodeURIComponent(ref)}/color`, { hex }),

  setTemperature: (ref: string, kelvin: number) =>
    put<DeviceState>(`/devices/${encodeURIComponent(ref)}/temperature`, { kelvin }),

  setSegments: (
    ref: string,
    body: {
      segments: string | number[];
      hex?: string;
      brightness?: number;
    },
  ) => post<{ applied: object; state: DeviceState }>(
    `/devices/${encodeURIComponent(ref)}/segments`,
    body,
  ),

  scenes: (ref: string) =>
    request<{ scenes: FirmwareScene[]; cached: boolean }>(
      `/devices/${encodeURIComponent(ref)}/scenes`,
    ),

  applyScene: (ref: string, name: string) =>
    put<{ applied: FirmwareScene }>(
      `/devices/${encodeURIComponent(ref)}/scenes?refresh=0`,
      { name },
    ),

  diyScenes: (ref: string) =>
    request<{ scenes: DiyScene[] }>(
      `/devices/${encodeURIComponent(ref)}/diy`,
    ).then((r) => r.scenes),

  applyDiy: (ref: string, name: string) =>
    put<{ applied: DiyScene }>(`/devices/${encodeURIComponent(ref)}/diy`, { name }),

  snapshots: (ref: string) =>
    request<{ snapshots: Snapshot[] }>(
      `/devices/${encodeURIComponent(ref)}/snapshots`,
    ).then((r) => r.snapshots),

  applySnapshot: (ref: string, nameOrId: string) =>
    put<{ applied: Snapshot }>(`/devices/${encodeURIComponent(ref)}/snapshots`, {
      name_or_id: nameOrId,
    }),

  musicModes: (ref: string) =>
    request<{ modes: MusicMode[]; supported: boolean }>(
      `/devices/${encodeURIComponent(ref)}/music`,
    ),

  applyMusic: (
    ref: string,
    body: {
      mode: string;
      sensitivity?: number;
      auto_color?: boolean;
      hex?: string;
    },
  ) => put<{ applied: { mode: string; sensitivity: number } }>(
    `/devices/${encodeURIComponent(ref)}/music`,
    body,
  ),

  toggles: (ref: string) =>
    request<{ toggles: ToggleInfo[] }>(
      `/devices/${encodeURIComponent(ref)}/toggles`,
    ).then((r) => r.toggles),

  applyToggle: (ref: string, instance: string, on: boolean) =>
    put<{ applied: { instance: string; on: boolean } }>(
      `/devices/${encodeURIComponent(ref)}/toggles`,
      { instance, on },
    ),

  groups: () =>
    request<{ groups: Record<string, string[]> }>("/groups").then(
      (r) => r.groups,
    ),

  groupState: (name: string) =>
    request<{
      group: string;
      devices: DeviceState[];
      errors: { ref: string; message: string }[];
    }>(`/groups/${encodeURIComponent(name)}/state`),

  runGroupCommand: (name: string, command: string) =>
    post<{ ok: boolean; results: GroupRunResult[] }>(
      `/groups/${encodeURIComponent(name)}/run`,
      { command },
    ),

  /** Issue #2: the whole envelope (owner, location, now), not just the rules. */
  schedules: () => request<ScheduleList>("/schedules"),

  createSchedule: (body: ScheduleWrite) => post<ScheduleRule>("/schedules", body),

  updateSchedule: (id: string, body: ScheduleWrite) =>
    put<ScheduleRule>(`/schedules/${encodeURIComponent(id)}`, body),

  searchCities: (q: string) =>
    request<CitySearch>(`/config/cities?q=${encodeURIComponent(q)}`),

  previewSchedule: (body: { time: string; days: string[] }) =>
    post<SchedulePreview>("/schedules/preview", body),

  setScheduleEnabled: (id: string, enabled: boolean) =>
    request<ScheduleRule>(`/schedules/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    }),

  deleteSchedule: (id: string) =>
    request<{ deleted: string }>(`/schedules/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),

  effects: () =>
    request<{ effects: EffectInfo[] }>("/effects").then((r) => r.effects),

  playEffect: (device: string, file: string, force?: "ble" | "cloud") =>
    post<PlayingEffect & { note: string | null }>("/effects/play", {
      device,
      file,
      force,
    }),

  stopEffect: (device: string) =>
    request<{ stopped: { device: string; file: string } }>(
      `/effects/playing/${encodeURIComponent(device)}`,
      { method: "DELETE" },
    ),

  playingEffects: () =>
    request<PlayingEffect[]>("/effects/playing"),

  /** §3.6 — the manual "that is not what I see" reset. Clears the ledger
   *  entry entirely (not set to "unknown" — an absent key IS unknown). */
  deleteActiveMode: (ref: string) =>
    del<void>(`/devices/${encodeURIComponent(ref)}/active-mode`),

  getEffect: (file: string) =>
    request<EffectBody>(`/effects/${encodeURIComponent(file)}`),

  createEffect: (body: EffectCreateRequest) =>
    post<EffectInfo>("/effects", body),

  getSegmentCalibration: (ref: string) =>
    request<SegmentCalibration>(
      `/devices/${encodeURIComponent(ref)}/segment-calibration`,
    ),

  putSegmentCalibration: (ref: string, body: SegmentCalibrationRequest) =>
    put<void>(`/devices/${encodeURIComponent(ref)}/segment-calibration`, body),

  externalSchedules: () => request<ExternalSchedule>("/schedules/external"),

  armWakeRamp: () =>
    post<ExternalScheduleEntry>("/schedules/external/wake-ramp/arm"),

  disarmWakeRamp: () =>
    post<ExternalScheduleEntry>("/schedules/external/wake-ramp/disarm"),

  meter: () => request<MeterSnapshot>("/meter"),

  rooms: () =>
    request<{ scenes: RoomSceneSummary[] }>("/rooms").then((r) => r.scenes),

  captureRoom: (name: string) =>
    post<RoomSceneCaptureResult>("/rooms", { name }),

  deleteRoom: (name: string) => del<void>(`/rooms/${encodeURIComponent(name)}`),

  restoreRoom: (name: string) =>
    post<RoomSceneRestoreResult>(`/rooms/${encodeURIComponent(name)}/restore`),

  createAuthoredRoom: (body: { name: string; devices: AuthoredDeviceInput[] }) =>
    post<RoomSceneSummary>("/rooms/authored", body),

  updateAuthoredRoom: (name: string, devices: AuthoredDeviceInput[]) =>
    put<RoomSceneSummary>(`/rooms/${encodeURIComponent(name)}`, { devices }),

  roomReferences: (name: string) =>
    request<RoomSceneReferences>(`/rooms/${encodeURIComponent(name)}/references`),

  /** §10 T23 — corrects the record, never the light. The route actually
   *  returns the full merged device state (`overlay_active_mode`'s
   *  `{...state, active}`, same shape as `GET /devices/{ref}`) rather than
   *  a bare `ActiveMode` — verified against the live route in mock mode:
   *  a `PUT` response includes `capabilities` and every basic field, not
   *  just `active`. Typing this as `ActiveMode` would make `.mode` read
   *  `undefined` off the real payload (the mode lives at `.active.mode`)
   *  for any future caller that used the return value directly. */
  setActiveMode: (ref: string, body: ActiveModeSetRequest) =>
    put<DeviceState>(`/devices/${encodeURIComponent(ref)}/active-mode`, body),
};
