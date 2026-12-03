import type { DeviceKind } from "@/lib/api";

/* ==================================================================
   A plug rule has exactly two commands. The server validates the same
   pair; this module keeps the editor from offering a grammar the plug
   cannot run, and gives the save path one shared answer.
   ================================================================== */

export const PLUG_COMMANDS = ["power on", "power off"] as const;

/** Canonical spelling: trimmed, lower-cased, single-spaced. */
function canonical(command: string): string {
  return command.trim().toLowerCase().replace(/\s+/g, " ");
}

export function isPlugCommand(command: string): boolean {
  return (PLUG_COMMANDS as readonly string[]).includes(canonical(command));
}

/** Why this command cannot target this device, or null when it can. A light
 *  (or an unloaded device list) keeps the whole CLI grammar. */
export function commandProblem(
  device: { kind?: DeviceKind } | undefined,
  command: string,
): string | null {
  if (device?.kind !== "plug") return null;
  return isPlugCommand(command)
    ? null
    : "a plug only supports power on or power off";
}

/** Keep a valid plug command; replace anything else with the safe default. */
export function normalizePlugCommand(command: string): string {
  return isPlugCommand(command) ? canonical(command) : "power on";
}
