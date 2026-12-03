import type { CapturedDevice } from "@/lib/api";
import {
  kelvinToRgb,
  prefersColorTemp,
  rgbToHsl,
  WARM_HSL,
  type Hsl,
} from "@/components/stage/color";

/* ==================================================================
   The room-scene card's aggregate bleed, pure and Node-testable.

   Only LIGHTS contribute. A plug has no colour and no brightness, so a
   scene whose only on-device is an on plug must read flat (on: false),
   not "dark because the lights are off" and never a colour invented from
   a socket. Plugs get their own on/off/unknown rows on the card.
   ================================================================== */

/** One captured device's colour as plain RGB, or null when it contributes
 *  nothing knowable (off, or captured with neither colour nor temp). */
function effectiveRgb(device: CapturedDevice): [number, number, number] | null {
  // `prefersColorTemp` because a capture taken in colour-temperature mode
  // records a placeholder white in `color` next to the live temperature.
  const tempK = device.color_temp_k ?? null;
  if (tempK !== null && prefersColorTemp(device.color ?? null, tempK)) {
    const [r, g, b] = kelvinToRgb(tempK);
    return [r, g, b];
  }
  if (device.color) return device.color;
  return null;
}

/**
 * "The palette this scene actually captured" — a plain RGB mean across the
 * devices that were on and had a known colour, per V3_VISUAL_DIRECTION.md
 * §C's own precedent (`dominant-hsl.ts`'s `paletteHsl` averages the same
 * way, for the same reason: two stops on opposite sides of the wheel should
 * settle to a neutral, not an arbitrary circular-mean side).
 *
 * Deliberately **not** a fabricated colour: a scene whose devices are all
 * off, or all `unknown`, resolves to `on: false`, which `useDeviceBleed`
 * renders as zero alpha — flat chassis, not a guessed hue. That is the
 * honesty rule applied one abstraction up: a card only shows colour when it
 * captured colour.
 *
 * Plugs are excluded by kind before anything else: they carry no colour or
 * brightness, and a plug that is on says nothing about the room's light.
 */
export function aggregateBleed(devices: CapturedDevice[]): {
  hsl: Hsl;
  on: boolean;
  brightness: number | null;
} {
  const lights = devices.filter((d) => d.kind !== "plug");
  const lit = lights.filter((d) => d.power === true);
  const rgbs = lit.map(effectiveRgb).filter((rgb): rgb is [number, number, number] => rgb !== null);
  if (rgbs.length === 0) return { hsl: WARM_HSL, on: false, brightness: null };

  const sum = rgbs.reduce<[number, number, number]>(
    (acc, [r, g, b]) => [acc[0] + r, acc[1] + g, acc[2] + b],
    [0, 0, 0],
  );
  const hsl = rgbToHsl([sum[0] / rgbs.length, sum[1] / rgbs.length, sum[2] / rgbs.length]);

  const brightnesses = lit.map((d) => d.brightness).filter((b): b is number => b != null);
  const brightness = brightnesses.length
    ? Math.round(brightnesses.reduce((a, b) => a + b, 0) / brightnesses.length)
    : null;

  return { hsl, on: true, brightness };
}
