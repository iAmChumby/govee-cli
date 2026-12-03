import { describe, expect, it } from "vitest";

import type { CapturedDevice } from "@/lib/api";
import { aggregateBleed } from "./room-scene-bleed";

function device(over: Partial<CapturedDevice> = {}): CapturedDevice {
  return {
    device_id: "d1",
    model: "H6056",
    power: true,
    brightness: 70,
    color: null,
    color_temp_k: null,
    mode: "basic",
    label: null,
    payload: null,
    ...over,
  };
}

describe("aggregateBleed", () => {
  it("ignores a plug, even a plug that is on", () => {
    const only = aggregateBleed([
      device({ kind: "plug", power: true, color: [0, 0, 255], brightness: null }),
    ]);
    expect(only.on).toBe(false);
    expect(only.brightness).toBeNull();
  });

  it("still bleeds a light beside an on plug", () => {
    const both = aggregateBleed([
      device({ kind: "light", power: true, color: [255, 0, 0], brightness: 40 }),
      device({
        device_id: "p1",
        kind: "plug",
        power: true,
        color: [0, 0, 255],
        brightness: null,
      }),
    ]);
    expect(both.on).toBe(true);
    expect(both.brightness).toBe(40);
    // Red only: the plug's blue must not drag the mean toward magenta.
    expect(both.hsl[0]).toBeLessThan(20);
  });

  it("treats a plug with no readable power as off, never on", () => {
    const scene = aggregateBleed([
      device({ kind: "plug", power: null, brightness: null }),
    ]);
    expect(scene.on).toBe(false);
  });

  it("treats a light with no readable power as off", () => {
    const scene = aggregateBleed([
      device({ power: null, color: [255, 0, 0] }),
    ]);
    expect(scene.on).toBe(false);
  });
});
