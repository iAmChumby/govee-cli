import { describe, expect, it } from "vitest";

import type { PlugState } from "@/lib/api";
import {
  onlineDot,
  isPlugMeasured,
  plugCaption,
  plugPowerWord,
  plugPowerWordFor,
  plugStateOf,
} from "./plug-caption";

function state(over: Partial<PlugState> = {}): PlugState {
  return {
    on: null,
    online: true,
    detail: null,
    assumed_from_ledger: false,
    ledger_at: null,
    ...over,
  };
}

/** A fixed reference instant. The pinned copy names only HH:MM, so the day
 *  this points at must not change any caption. */
const NOW = new Date(2026, 11, 2, 20, 30);

/** Local 09:12 regardless of the machine's zone: built from local fields,
 *  then serialised exactly the way the ledger serialises UTC. */
const AT_0912 = new Date(2026, 11, 2, 9, 12).toISOString();

describe("plugCaption", () => {
  it("says on or off only for a measured state", () => {
    expect(plugCaption(state({ on: true }), NOW)).toBe("on");
    expect(plugCaption(state({ on: false }), NOW)).toBe("off");
  });

  it("names the detail when the state could not be read", () => {
    expect(plugCaption(state({ detail: "state unreadable" }), NOW)).toBe(
      "state unknown — state unreadable",
    );
  });

  it("never invents a detail", () => {
    expect(plugCaption(state(), NOW)).toBe("state unknown — no detail reported");
  });

  it("reports the ledger as a command, not as state", () => {
    expect(
      plugCaption(
        state({ on: true, assumed_from_ledger: true, ledger_at: AT_0912 }),
        NOW,
      ),
    ).toBe("last commanded on at 09:12 — state unreadable");
    expect(
      plugCaption(
        state({ on: false, assumed_from_ledger: true, ledger_at: AT_0912 }),
        NOW,
      ),
    ).toBe("last commanded off at 09:12 — state unreadable");
  });

  it("says offline before anything else", () => {
    expect(
      plugCaption(
        state({ online: false, on: true, detail: "plug is offline" }),
        NOW,
      ),
    ).toBe("offline");
  });

  it("does not claim a ledger time it cannot parse", () => {
    expect(
      plugCaption(
        state({ on: true, assumed_from_ledger: true, ledger_at: "not-a-date" }),
        NOW,
      ),
    ).toBe("last commanded on at an unrecorded time — state unreadable");
  });

  it("never returns off when on is null, in any combination", () => {
    for (const online of [true, false, null]) {
      for (const assumed of [true, false]) {
        for (const detail of [null, "timed out", "plug is offline"]) {
          const caption = plugCaption(
            state({
              on: null,
              online,
              assumed_from_ledger: assumed,
              detail,
            }),
            NOW,
          );
          expect(caption).not.toBe("off");
        }
      }
    }
  });
});

describe("plugPowerWord", () => {
  it("shows a measured bool as on or off", () => {
    expect(plugPowerWord(state({ on: true }))).toBe("on");
    expect(plugPowerWord(state({ on: false }))).toBe("off");
  });

  it("shows unknown for an assumed ledger value", () => {
    expect(
      plugPowerWord(state({ on: true, assumed_from_ledger: true })),
    ).toBe("unknown");
  });

  it("shows unknown for an offline or unreadable plug", () => {
    expect(plugPowerWord(state({ online: false, on: true }))).toBe("unknown");
    expect(plugPowerWord(state({ on: null }))).toBe("unknown");
    expect(plugPowerWord(null)).toBe("unknown");
  });
});

describe("plugPowerWordFor", () => {
  it("maps a captured bool and keeps null unknown", () => {
    expect(plugPowerWordFor(true)).toBe("on");
    expect(plugPowerWordFor(false)).toBe("off");
    expect(plugPowerWordFor(null)).toBe("unknown");
    expect(plugPowerWordFor(undefined)).toBe("unknown");
  });
});

describe("isPlugMeasured", () => {
  it("is true only for a bool the driver actually read", () => {
    expect(isPlugMeasured(state({ on: true }))).toBe(true);
    expect(isPlugMeasured(state({ on: false }))).toBe(true);
    expect(isPlugMeasured(state({ on: null }))).toBe(false);
    expect(isPlugMeasured(state({ on: true, assumed_from_ledger: true }))).toBe(false);
    expect(isPlugMeasured(state({ on: true, online: false }))).toBe(false);
    expect(isPlugMeasured(null)).toBe(false);
  });
});

describe("plugStateOf", () => {
  it("keeps a real block verbatim", () => {
    const real = state({ on: false });
    expect(plugStateOf({ online: true, plug_state: real })).toBe(real);
  });

  it("synthesises an honest unknown block when the sidecar sent none", () => {
    expect(plugStateOf({ online: false })).toMatchObject({
      on: null,
      online: false,
      assumed_from_ledger: false,
      ledger_at: null,
    });
    expect(plugStateOf({ online: false }).detail).toMatch(/state block/i);
  });
});

describe("onlineDot", () => {
  it("never calls an unreported online value online", () => {
    expect(onlineDot(null)).toEqual({ tone: "warn", label: "online unknown" });
    expect(onlineDot(undefined).label).toBe("online unknown");
    expect(onlineDot(true)).toEqual({ tone: "ok", label: "online" });
    expect(onlineDot(false)).toEqual({ tone: "off", label: "offline" });
  });
});
