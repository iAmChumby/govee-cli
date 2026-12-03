import type { PlugState } from "@/lib/api";

/* ==================================================================
   The plug honesty layer — pure, so every branch is testable in Node.
   A plug's `on` is `null` whenever the driver could not tell, and that
   is never "off". A bool carrying `assumed_from_ledger` is the last
   value this machine *commanded*, not a measurement, so it is shown as
   a sentence about the command and never as the plug's state.
   ================================================================== */

/** The word a plate or console shows as the plug's state. Offline is not a
 *  power state; it belongs to the online flag and the caption. */
export function plugPowerWord(
  state: PlugState | null | undefined,
): "on" | "off" | "unknown" {
  if (!state) return "unknown";
  if (state.online === false || state.assumed_from_ledger) return "unknown";
  return plugPowerWordFor(state.on);
}

/** True only when the driver actually measured a bool. An offline plug, an
 *  unreadable one, and a ledger-assumed bool are all NOT measured: the toggle
 *  must offer both actions rather than infer the opposite of a guess. */
export function isPlugMeasured(state: PlugState | null | undefined): boolean {
  return (
    !!state &&
    state.online !== false &&
    !state.assumed_from_ledger &&
    state.on !== null
  );
}

/** A captured room-scene plug stores power only; `null` was unreadable at
 *  capture and stays unknown, never off. */
export function plugPowerWordFor(
  power: boolean | null | undefined,
): "on" | "off" | "unknown" {
  if (power === true) return "on";
  if (power === false) return "off";
  return "unknown";
}

function clock(iso: string | null): string {
  if (!iso) return "an unrecorded time";
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "an unrecorded time";
  return `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
}

/**
 * The exact caption copy the spec pins:
 *
 *   measured on/off        "on" / "off"
 *   offline                "offline"
 *   unknown, no ledger     "state unknown — <detail>"
 *   unknown with ledger    "last commanded <on|off> at HH:MM — state unreadable"
 *
 * `now` is accepted so every caption call in a render shares one clock, but
 * the pinned copy names only HH:MM: a relative age would be a second claim
 * the spec did not pin, so none is computed here.
 */
export function plugCaption(state: PlugState, now: Date): string {
  void now;

  if (state.online === false) return "offline";

  if (state.assumed_from_ledger && state.on !== null) {
    const commanded = state.on ? "on" : "off";
    return `last commanded ${commanded} at ${clock(state.ledger_at)} — state unreadable`;
  }

  if (state.on === true) return "on";
  if (state.on === false) return "off";

  return `state unknown — ${state.detail ?? "no detail reported"}`;
}

/**
 * The state block a component renders, including the honest fallback for a
 * sidecar that sent a plug row with no block at all. The fallback claims
 * nothing: `on: null`, the device's own online flag, and the reason.
 */
export function plugStateOf(device: {
  online?: boolean | null;
  plug_state?: PlugState | null;
}): PlugState {
  return (
    device.plug_state ?? {
      on: null,
      online: device.online ?? null,
      detail: "no state block reported by the sidecar",
      assumed_from_ledger: false,
      ledger_at: null,
    }
  );
}

/** The status dot for a reported `online` value. `null`/absent is not a
 *  measurement, so it is "online unknown" — never "online". Shared so the
 *  rail, the groups list, settings and the plug plate cannot disagree. */
export function onlineDot(online: boolean | null | undefined): {
  tone: "ok" | "off" | "warn";
  label: string;
} {
  if (online === true) return { tone: "ok", label: "online" };
  if (online === false) return { tone: "off", label: "offline" };
  return { tone: "warn", label: "online unknown" };
}
