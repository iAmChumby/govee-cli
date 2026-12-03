"use client";

/**
 * React Query bindings over the sidecar API.
 *
 * State polls at 10s (the cloud tolerates ~2 req/s; the sidecar's TTL cache
 * absorbs bursts). Control mutations are optimistic where the result is
 * predictable — power, brightness, color, temperature — and roll back with an
 * error toast when the device or cloud refuses. Scene/DIY/music/toggle
 * mutations invalidate instead: the device reports "" for those, so there is
 * nothing meaningful to preview optimistically.
 *
 * Sync discipline: every state read passes through the intent ledger
 * (`reconcile`) so a lagging cloud read can never visibly undo a command, and
 * writes to one device are serialized through a per-ref promise chain so five
 * quick toggles land in order instead of racing.
 */

import * as React from "react";
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryKey,
} from "@tanstack/react-query";

import {
  api,
  ApiError,
  type ActiveModeSetRequest,
  type AuthoredDeviceInput,
  type DeviceState,
  type DeviceSummary,
  type EffectCreateRequest,
  type ExternalSchedule,
  type ScheduleWrite,
  type SegmentCalibrationRequest,
} from "@/lib/api";
import {
  clearIntents,
  isPending,
  recordIntent,
  reconcile,
  subscribeIntents,
  type IntentPatch,
} from "@/lib/intent";
import {
  commandIntentFields,
  failedGroupMembers,
} from "@/lib/group-rollback";
import { useToast } from "@/components/ui/toaster";

export const POLL_MS = 10_000;

function errMessage(err: unknown): string {
  return err instanceof ApiError ? err.message : String(err);
}

/** Invalidate everything derived from a device's state. */
function deviceKeys(ref: string): QueryKey[] {
  return [
    ["devices"],
    ["device", ref],
    ["group-state"],
  ];
}

/* --------------------------------------------------------- write ordering */

/**
 * One in-flight write per device, in command order. The cloud processes
 * concurrent writes to the same lamp out of order; serializing keeps five
 * quick toggles deterministic and halves the burst rate as a bonus.
 */
const writeChains = new Map<string, Promise<unknown>>();

function enqueueWrite<T>(ref: string, task: () => Promise<T>): Promise<T> {
  const previous = writeChains.get(ref) ?? Promise.resolve();
  // Run regardless of whether the previous write resolved or rejected.
  const next = previous.then(task, task);
  writeChains.set(ref, next.catch(() => undefined));
  return next;
}

/* ---------------------------------------------------------------- queries */

export function useHealth() {
  return useQuery({
    queryKey: ["health"],
    queryFn: api.health,
    staleTime: 30_000,
    refetchInterval: 60_000,
  });
}

export function useDevices() {
  return useQuery({
    queryKey: ["devices"],
    queryFn: async () => {
      const devices = await api.devices();
      return devices.map((d) => reconcile(d.ref, d));
    },
    refetchInterval: POLL_MS,
  });
}

export function useDeviceState(ref: string | null) {
  return useQuery({
    queryKey: ["device", ref],
    queryFn: async () => reconcile(ref as string, await api.deviceState(ref as string)),
    enabled: ref !== null,
    refetchInterval: POLL_MS,
  });
}

export function useScenes(ref: string | null) {
  return useQuery({
    queryKey: ["scenes", ref],
    queryFn: () => api.scenes(ref as string),
    enabled: ref !== null,
    staleTime: 5 * 60_000,
  });
}
export function useDiyScenes(ref: string | null) {
  return useQuery({
    queryKey: ["diy", ref],
    queryFn: () => api.diyScenes(ref as string),
    enabled: ref !== null,
    staleTime: 60_000,
  });
}

export function useSnapshots(ref: string | null) {
  return useQuery({
    queryKey: ["snapshots", ref],
    queryFn: () => api.snapshots(ref as string),
    enabled: ref !== null,
    staleTime: 60_000,
  });
}

export function useMusicModes(ref: string | null) {
  return useQuery({
    queryKey: ["music", ref],
    queryFn: () => api.musicModes(ref as string),
    enabled: ref !== null,
    staleTime: 5 * 60_000,
  });
}

export function useToggles(ref: string | null) {
  return useQuery({
    queryKey: ["toggles", ref],
    queryFn: () => api.toggles(ref as string),
    enabled: ref !== null,
    staleTime: 60_000,
  });
}

export function useGroups() {
  return useQuery({
    queryKey: ["groups"],
    queryFn: api.groups,
    refetchInterval: POLL_MS,
  });
}

export function useGroupState(name: string | null) {
  return useQuery({
    queryKey: ["group-state", name],
    queryFn: async () => {
      const state = await api.groupState(name as string);
      return {
        ...state,
        devices: state.devices.map((d) => reconcile(d.ref, d)),
      };
    },
    enabled: name !== null,
    refetchInterval: POLL_MS,
  });
}

/** Issue #2: polls so the owner strip's "last cycle" and staleness stay true;
 *  the owner record is the one thing on this page that changes on its own. */
export function useSchedules() {
  return useQuery({
    queryKey: ["schedules"],
    queryFn: api.schedules,
    refetchInterval: 30_000,
  });
}

/** Create (id null) or full-edit (id set) a rule. Invalidates the list; the
 *  server's canonical time and next run come back with the refetch. */
export function useSaveSchedule() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, body }: { id: string | null; body: ScheduleWrite }) =>
      id === null ? api.createSchedule(body) : api.updateSchedule(id, body),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["schedules"] });
    },
  });
}

/** The rule dialog's resolved line. Server-side so the browser never does sun maths. */
export function useSchedulePreview(time: string, days: string[], enabled: boolean) {
  return useQuery({
    queryKey: ["schedule-preview", time, [...days].sort().join(",")],
    queryFn: () => api.previewSchedule({ time, days }),
    enabled: enabled && time.trim() !== "",
    staleTime: 60_000,
  });
}

export function useEffects() {
  return useQuery({
    queryKey: ["effects"],
    queryFn: api.effects,
    staleTime: 5 * 60_000,
  });
}

export function usePlayingEffects() {
  return useQuery({
    queryKey: ["effects-playing"],
    queryFn: api.playingEffects,
    refetchInterval: 3_000,
  });
}

/* --------------------------------------------------------- pending state */

/** Reactive view of a device's unconfirmed commands — drives syncing pulses. */
export function usePendingState(ref: string | null): boolean {
  const subscribe = React.useCallback(
    (listener: () => void) => (ref ? subscribeIntents(listener) : () => undefined),
    [ref],
  );
  const snapshot = React.useCallback(
    () => (ref ? isPending(ref) : false),
    [ref],
  );
  return React.useSyncExternalStore(subscribe, snapshot, snapshot);
}

/* ------------------------------------------------------------- mutations */

interface MutationMeta {
  /** short label for toasts, e.g. "Light Bars · power" */
  label: string;
}

function useOptimisticDeviceMutation<TVars>(
  meta: MutationMeta,
  mutationFn: (ref: string, vars: TVars) => Promise<DeviceState>,
  applyOptimistic: (
    previous: DeviceState | undefined,
    vars: TVars,
  ) => DeviceState | undefined,
  successTitle: (vars: TVars) => string,
  intent: (vars: TVars) => IntentPatch,
) {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: ({ ref, vars }: { ref: string; vars: TVars }) =>
      enqueueWrite(ref, () => mutationFn(ref, vars)),
    onMutate: async ({ ref, vars }) => {
      // Ledger first: every read from now on holds the commanded value until
      // the cloud confirms it, however fast the user keeps toggling.
      recordIntent(ref, intent(vars));
      await queryClient.cancelQueries({ queryKey: ["device", ref] });
      const key: QueryKey = ["device", ref];
      const previous = queryClient.getQueryData<DeviceState>(key);
      const optimistic = applyOptimistic(previous, vars);
      if (optimistic) queryClient.setQueryData(key, optimistic);
      // Device plates read from the list cache too.
      queryClient.setQueryData<DeviceSummary[]>(["devices"], (old) =>
        old?.map((d) =>
          d.ref === ref && optimistic
            ? {
                ...d,
                power: optimistic.power,
                brightness: optimistic.brightness,
                color: optimistic.color,
                color_temp_k: optimistic.color_temp_k,
              }
            : d,
        ),
      );
      return { previous, key };
    },
    onError: (err, { ref }, context) => {
      if (context?.previous) {
        queryClient.setQueryData(context.key, context.previous);
      }
      void queryClient.invalidateQueries({ queryKey: ["devices"] });
      void queryClient.invalidateQueries({ queryKey: ["device", ref] });
      toast({
        variant: "error",
        title: `${meta.label} failed`,
        description: errMessage(err),
      });
    },
    onSuccess: (state, { ref, vars }) => {
      // The sidecar echoes commanded values over lagging cloud reads, so this
      // state is intent-aware; reconcile confirms the ledger entry.
      queryClient.setQueryData(["device", ref], reconcile(ref, state));
      void queryClient.invalidateQueries({ queryKey: ["devices"] });
      toast({
        variant: "ok",
        title: successTitle(vars),
        description: `${state.name ?? ref} · ${state.transport}`,
      });
    },
  }).mutateAsync;
}

/**
 * Returns stable mutate helpers. Each takes {ref, ...vars}; each is
 * optimistic, intent-recorded, and self-toasting.
 */
export function useDeviceControls() {
  const power = useOptimisticDeviceMutation<boolean>(
    { label: "power" },
    (ref, on) => api.setPower(ref, on),
    (prev, on) => (prev ? { ...prev, power: on } : prev),
    (on) => (on ? "Powered on" : "Powered off"),
    (on) => ({ power: on }),
  );

  const brightness = useOptimisticDeviceMutation<number>(
    { label: "brightness" },
    (ref, value) => api.setBrightness(ref, value),
    (prev, value) => (prev ? { ...prev, brightness: value } : prev),
    (value) => `Brightness ${value}%`,
    (value) => ({ brightness: value }),
  );

  const color = useOptimisticDeviceMutation<string>(
    { label: "color" },
    (ref, hex) => api.setColor(ref, hex),
    (prev, hex) =>
      prev
        ? {
            ...prev,
            color: { hex, rgb: hexToRgb(hex) },
            color_temp_k: null,
          }
        : prev,
    (hex) => `Color ${hex.toUpperCase()}`,
    (hex) => ({ color: { hex, rgb: hexToRgb(hex) }, color_temp_k: null }),
  );

  const temperature = useOptimisticDeviceMutation<number>(
    { label: "temperature" },
    (ref, kelvin) => api.setTemperature(ref, kelvin),
    (prev, kelvin) =>
      prev ? { ...prev, color_temp_k: kelvin, color: null } : prev,
    (kelvin) => `Temperature ${kelvin}K`,
    (kelvin) => ({ color_temp_k: kelvin, color: null }),
  );

  return { power, brightness, color, temperature };
}

/**
 * A plug power write. Deliberately NOT optimistic: the route returns the
 * follow-up read, and the plate/console render exactly that block — a
 * commanded value is never shown as measured state. The response also
 * replaces the cached summary so the card does not wait for the next poll.
 */
export function usePlugPower() {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: ({ ref, on }: { ref: string; on: boolean }) =>
      enqueueWrite(ref, () => api.setPlugPower(ref, on)),
    onSuccess: (detail, { ref }) => {
      queryClient.setQueryData(["device", ref], detail);
      queryClient.setQueryData<DeviceSummary[]>(["devices"], (old) =>
        old?.map((d) =>
          d.ref === ref
            ? { ...d, online: detail.online, plug_state: detail.plug_state }
            : d,
        ),
      );
      const shown = detail.plug_state.on;
      toast({
        variant: "ok",
        title:
          shown === null
            ? "Plug command sent"
            : shown
              ? "Plug switched on"
              : "Plug switched off",
        description: detail.name ?? ref,
      });
      void queryClient.invalidateQueries({ queryKey: ["devices"] });
    },
    onError: (err) => {
      // The command changed nothing we can vouch for; drop any stale read
      // rather than let a pre-attempt "on" stand.
      void queryClient.invalidateQueries({ queryKey: ["devices"] });
      toast({
        variant: "error",
        title: "Plug command failed",
        description: errMessage(err),
      });
    },
  });
}

/** Loaded and failed plug drivers, for Settings. */
export function usePlugDrivers() {
  return useQuery({
    queryKey: ["plug-drivers"],
    queryFn: api.plugDrivers,
    staleTime: 60_000,
  });
}

/**
 * Fire-and-forget mutations that only invalidate + toast.
 */
export function useApplyMutation<TResult>(
  label: string,
  fn: (args: { ref: string; vars: TResult }) => Promise<unknown>,
  successDetail?: (vars: TResult) => string,
) {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: ({ ref, vars }: { ref: string; vars: TResult }) => fn({ ref, vars }),
    onSuccess: (_data, { ref, vars }) => {
      for (const key of deviceKeys(ref)) {
        void queryClient.invalidateQueries({ queryKey: key });
      }
      toast({
        variant: "info",
        title: `${label} applied`,
        description: successDetail?.(vars),
      });
    },
    onError: (err) => {
      toast({ variant: "error", title: `${label} failed`, description: errMessage(err) });
    },
  }).mutateAsync;
}

export interface GroupRunVars {
  command: string;
  /** member refs — used to record intents so plates hold the commanded value */
  members: string[];
}

/** What #18's snapshot/restore captures for one broadcast. */
interface GroupRunContext {
  /** pre-broadcast ["devices"] list cache — what the plates honestly showed */
  devicesPrevious: DeviceSummary[] | undefined;
  /** pre-broadcast ["group-state", name] cache, if a group page was open */
  groupStatePrevious: unknown;
  vars: GroupRunVars;
}

/** Broadcast a CLI-style command to a group; records intents per member.
 *
 * #18: mirrors `useOptimisticDeviceMutation`'s snapshot/restore. A failed
 * broadcast stops asserting the commanded value — on a total error the
 * captured caches are restored and every member's just-recorded intents
 * are cleared from the ledger, so `reconcile` can no longer overlay them
 * onto honest reads; a partial failure clears only the members whose own
 * result row failed. Successful members keep their intents so their
 * plates still hold through the cloud's 2–6 s read lag. */
export function useGroupRun() {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: ({ name, vars }: { name: string; vars: GroupRunVars }) =>
      api.runGroupCommand(name, vars.command),
    onMutate: ({ name, vars }): GroupRunContext => {
      // Snapshot before any intent can leak into a poll's reconcile.
      const devicesPrevious = queryClient.getQueryData<DeviceSummary[]>([
        "devices",
      ]);
      const groupStatePrevious = queryClient.getQueryData(["group-state", name]);
      for (const ref of vars.members) {
        recordIntentForCommand(ref, vars.command);
      }
      return { devicesPrevious, groupStatePrevious, vars };
    },
    onSuccess: (data, { name, vars }, context) => {
      void name;
      const failed = data.results.filter((r) => !r.ok);
      // #18 partial failure: a member that errored never got the command —
      // drop its intents so its plate reverts on the next read, not after
      // the 12 s hold expires.
      for (const ref of failedGroupMembers(context?.vars.members ?? vars.members, data)) {
        clearIntents(ref, commandIntentFields(vars.command));
      }
      if (data.ok) {
        toast({
          variant: "ok",
          title: `Group "${vars.command}" sent`,
          // "acknowledged" claimed the lamps had confirmed the command, but
          // the cloud read lags 2–6 s and the only confirmed signal is the
          // switch's pending halo clearing. Say exactly what is known.
          description: `${data.results.length} device${data.results.length === 1 ? "" : "s"} sent — confirmation pending`,
        });
      } else {
        toast({
          variant: "error",
          title: `Group "${vars.command}" partially failed`,
          description: failed.map((r) => `${r.ref}: ${r.error}`).join(" · "),
        });
      }
      for (const key of [["devices"], ["group-state"]]) {
        void queryClient.invalidateQueries({ queryKey: key });
      }
    },
    onError: (err, { name, vars }, context) => {
      // #18 total failure: restore what the plates showed before the
      // broadcast and clear every member's just-recorded intents — the
      // app stops claiming the lights changed (house honesty rule).
      if (context) {
        if (context.devicesPrevious !== undefined) {
          queryClient.setQueryData(["devices"], context.devicesPrevious);
        }
        if (context.groupStatePrevious !== undefined) {
          queryClient.setQueryData(["group-state", name], context.groupStatePrevious);
        }
        const fields = commandIntentFields(vars.command);
        for (const ref of failedGroupMembers(vars.members, null)) {
          clearIntents(ref, fields);
        }
      }
      void queryClient.invalidateQueries({ queryKey: ["devices"] });
      void queryClient.invalidateQueries({ queryKey: ["group-state"] });
      toast({ variant: "error", title: "Group command failed", description: errMessage(err) });
    },
  }).mutateAsync;
}

/** Map a CLI-style command string onto intent fields for each member. */
function recordIntentForCommand(ref: string, command: string): void {
  const [verb, arg] = command.split(/\s+/, 2);
  if (!arg) return;
  switch (verb) {
    case "power":
      recordIntent(ref, { power: arg === "on" });
      break;
    case "brightness": {
      const value = Number(arg);
      if (Number.isFinite(value)) recordIntent(ref, { brightness: value });
      break;
    }
    case "color": {
      const hex = `#${arg.replace("#", "").toUpperCase()}`;
      recordIntent(ref, { color: { hex, rgb: hexToRgb(hex) }, color_temp_k: null });
      break;
    }
    case "temp": {
      const kelvin = Number(arg);
      if (Number.isFinite(kelvin)) recordIntent(ref, { color_temp_k: kelvin, color: null });
      break;
    }
    default:
      break;
  }
}

export function hexToRgb(hex: string): [number, number, number] {
  const v = hex.replace("#", "");
  return [
    parseInt(v.slice(0, 2), 16),
    parseInt(v.slice(2, 4), 16),
    parseInt(v.slice(4, 6), 16),
  ];
}

/* -------------------------------------------------- T10 — v3 endpoint hooks */

/**
 * The manual "that is not what I see" reset (§3.6) — clears the ledger entry
 * server-side. Returns 204/no body, so there is no optimistic state to apply
 * (the honest next state is "unknown," decided by the server's own merge
 * rules, not guessed here); invalidates so the next read reflects it.
 */
export function useDeleteActiveMode() {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: (ref: string) => enqueueWrite(ref, () => api.deleteActiveMode(ref)),
    onSuccess: (_data, ref) => {
      for (const key of deviceKeys(ref)) {
        void queryClient.invalidateQueries({ queryKey: key });
      }
      toast({ variant: "info", title: "Active mode reset", description: ref });
    },
    onError: (err) => {
      toast({ variant: "error", title: "Reset failed", description: errMessage(err) });
    },
  }).mutateAsync;
}

/**
 * Save a studio-authored effect as a real, playable `scenes/*.json` file.
 * Fire-and-forget: T13's "Save as effect" does zero device I/O, so there is
 * nothing to optimistically preview — only the library list changes.
 */
export function useCreateEffect() {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: (body: EffectCreateRequest) => api.createEffect(body),
    onSuccess: (effect) => {
      void queryClient.invalidateQueries({ queryKey: ["effects"] });
      toast({
        variant: "ok",
        title: "Effect saved",
        description: `${effect.name} · ${effect.file}.json`,
      });
    },
    onError: (err) => {
      toast({ variant: "error", title: "Save effect failed", description: errMessage(err) });
    },
  }).mutateAsync;
}

/**
 * §5.3's honesty mechanism, bundled: the persisted calibration (`calibrated:
 * false` is the normal, expected state — never an error) plus `save`, the
 * PUT that records a completed calibration-wizard run. Query fields
 * (`data`/`isLoading`/`error`/…) are spread directly onto the return value
 * alongside `save`, so callers destructure both in one place:
 * `const { data, save } = useSegmentCalibration(ref)`.
 */
export function useSegmentCalibration(ref: string | null) {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  const query = useQuery({
    queryKey: ["segment-calibration", ref],
    queryFn: () => api.getSegmentCalibration(ref as string),
    enabled: ref !== null,
    staleTime: 60_000,
  });

  const save = useMutation({
    mutationFn: (body: SegmentCalibrationRequest) =>
      api.putSegmentCalibration(ref as string, body),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["segment-calibration", ref] });
      toast({ variant: "ok", title: "Calibration saved" });
    },
    onError: (err) => {
      toast({ variant: "error", title: "Calibration save failed", description: errMessage(err) });
    },
  }).mutateAsync;

  return { ...query, save };
}

/**
 * §6.2/§6.6 — crontab-discovered automation (wake-ramp + any other
 * govee-cli cron line). Polled coarser than device state (the endpoint
 * shells out up to twice and is itself cached 30-60s server-side); a
 * `crontab.readable === false` payload is a normal, first-class response
 * here, not a query error — the panel/timeline own rendering that honestly.
 */
export function useExternalSchedules() {
  return useQuery({
    queryKey: ["schedules-external"],
    queryFn: api.externalSchedules,
    staleTime: 30_000,
    refetchInterval: 60_000,
  });
}

function useWakeRampAction(action: "arm" | "disarm") {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const fn = action === "arm" ? api.armWakeRamp : api.disarmWakeRamp;

  return useMutation({
    mutationFn: fn,
    onSuccess: (entry) => {
      // Optimistic-by-fresh-fetch: the response IS the freshly re-read entry
      // (§6.2 — arm state is always re-read live, never cached client-side
      // across the action), so splice it straight into the cached list.
      queryClient.setQueryData<ExternalSchedule>(["schedules-external"], (old) =>
        old
          ? {
              ...old,
              entries: old.entries.map((e) => (e.id === entry.id ? entry : e)),
            }
          : old,
      );
      void queryClient.invalidateQueries({ queryKey: ["schedules-external"] });
      void queryClient.invalidateQueries({ queryKey: ["health"] });
      toast({
        variant: "ok",
        title: action === "arm" ? "Wake-ramp armed" : "Wake-ramp disarmed",
      });
    },
    onError: (err) => {
      toast({
        variant: "error",
        title: action === "arm" ? "Arm failed" : "Disarm failed",
        description: errMessage(err),
      });
    },
  }).mutateAsync;
}

export function useWakeRampArm() {
  return useWakeRampAction("arm");
}

export function useWakeRampDisarm() {
  return useWakeRampAction("disarm");
}

/* --------------------------------- T25 — meter, room scenes, active-mode correction §10 */

/**
 * §10.2 — the route is loopback-cheap (zero upstream Govee calls) so 15s is
 * fine even though device state polls at POLL_MS; measured counts only, no
 * invented denominator. Do not fold this into POLL_MS — §10.1 says measure
 * first, and changing an existing interval in the same pass that ships the
 * meter would make its first readings uninterpretable.
 */
export function useMeter() {
  return useQuery({
    queryKey: ["meter"],
    queryFn: api.meter,
    refetchInterval: 15_000,
  });
}

export function useRooms() {
  return useQuery({
    queryKey: ["rooms"],
    queryFn: api.rooms,
  });
}

/** Issue #2: create (name new) or replace (existing authored) a hand-authored scene.
 *  Zero device writes: authoring only stores a plan. Invalidates schedules too,
 *  because a rule's target_problem depends on which scenes exist. */
export function useSaveAuthoredRoom() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ name, devices, isNew }: {
      name: string; devices: AuthoredDeviceInput[]; isNew: boolean;
    }) =>
      isNew
        ? api.createAuthoredRoom({ name, devices })
        : api.updateAuthoredRoom(name, devices),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["rooms"] });
      void queryClient.invalidateQueries({ queryKey: ["schedules"] });
    },
  });
}

/** Which schedule rules target a scene, asked before a delete (spec: delete warns). */
export function useRoomReferences(name: string | null) {
  return useQuery({
    queryKey: ["room-references", name],
    queryFn: () => api.roomReferences(name as string),
    enabled: name !== null,
  });
}

/**
 * Capture does zero device writes (it only reads current state + the
 * ledger), so there is nothing to optimistically preview — only the
 * `unknown` list in the response, which the capture dialog (T28) surfaces
 * before the user commits to a name.
 */
export function useCaptureRoom() {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: (name: string) => api.captureRoom(name),
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: ["rooms"] });
      // One channel only. The toast IS the screen-reader channel: the
      // mounted `Toaster` is itself an `aria-live="polite"` region
      // (components/ui/toaster.tsx), so a toast is spoken when it lands.
      // Calling `announce()` with the same string as well made a screen
      // reader hear "Room scene … saved" twice — once from the live
      // region and once from the toast stack — which is exactly what
      // `lib/announce.ts`'s own contract forbids ("nothing announced here
      // is also toasted … callers pick exactly one channel"). The toast
      // stays (it is the channel sighted users read, and it carries the
      // capture detail); the live region stays silent for this one.
      const incomplete = result.unknown.length > 0;
      toast({
        variant: incomplete ? "info" : "ok",
        title: `Room scene "${result.name}" saved`,
        description: incomplete
          ? `${result.unknown.length} device${result.unknown.length === 1 ? "" : "s"} unknown: ${result.unknown.join(", ")}`
          : `${result.devices.length} device${result.devices.length === 1 ? "" : "s"} captured`,
      });
    },
    onError: (err) => {
      toast({ variant: "error", title: "Room capture failed", description: errMessage(err) });
    },
  }).mutateAsync;
}

export function useDeleteRoom() {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: (name: string) => api.deleteRoom(name),
    onSuccess: (_data, name) => {
      void queryClient.invalidateQueries({ queryKey: ["rooms"] });
      toast({ variant: "info", title: "Room scene deleted", description: name });
    },
    onError: (err) => {
      toast({ variant: "error", title: "Delete failed", description: errMessage(err) });
    },
  }).mutateAsync;
}

/**
 * Restore commands every captured device — real cloud/BLE writes, unlike
 * capture — so it goes through the same `enqueueWrite` serialisation as a
 * single-device mutation. `enqueueWrite`'s key is just a map key, not
 * necessarily a device ref; keying by scene name here stops a double-clicked
 * restore on the same scene from racing itself. Each restored device is
 * invalidated individually (from the response's per-device `results`, not
 * guessed), plus `["devices"]` for the list/plates.
 */
export function useRestoreRoom() {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: (name: string) =>
      enqueueWrite(`room:${name}`, () => api.restoreRoom(name)),
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: ["devices"] });
      for (const step of result.results) {
        void queryClient.invalidateQueries({ queryKey: ["device", step.ref] });
      }
      const failed = result.results.filter((r) => !r.ok && !r.skipped_reason);
      const skipped = result.results.filter((r) => r.skipped_reason);
      if (result.ok) {
        toast({
          variant: "ok",
          title: `Room scene "${result.name}" restored`,
          description: skipped.length > 0 ? `${skipped.length} skipped` : undefined,
        });
      } else {
        toast({
          variant: "error",
          title: `Room scene "${result.name}" partially failed`,
          description: failed.map((r) => `${r.ref}: ${r.error}`).join(" · "),
        });
      }
    },
    onError: (err) => {
      toast({ variant: "error", title: "Room restore failed", description: errMessage(err) });
    },
  }).mutateAsync;
}

/**
 * §10 T23/T27 — corrects the ledger's record of what is playing; the route
 * makes zero device commands. No `recordIntent` call here: recording one
 * would claim a write happened, which is the honesty bug inverted (T27's
 * copy has to say the same thing to the user).
 */
export function useSetActiveMode() {
  const queryClient = useQueryClient();
  const { toast } = useToast();

  return useMutation({
    mutationFn: ({ ref, vars }: { ref: string; vars: ActiveModeSetRequest }) =>
      api.setActiveMode(ref, vars),
    onSuccess: (_active, { ref }) => {
      void queryClient.invalidateQueries({ queryKey: ["devices"] });
      void queryClient.invalidateQueries({ queryKey: ["device", ref] });
      toast({ variant: "ok", title: "Active mode corrected" });
    },
    onError: (err) => {
      toast({ variant: "error", title: "Correction failed", description: errMessage(err) });
    },
  }).mutateAsync;
}
