import { describe, expect, it } from "vitest";

import {
  commandProblem,
  isPlugCommand,
  normalizePlugCommand,
} from "./rule-command";

const PLUG = { kind: "plug" } as const;
const LIGHT = { kind: "light" } as const;

describe("plug rule commands", () => {
  it("accepts exactly power on and power off", () => {
    expect(isPlugCommand("power on")).toBe(true);
    expect(isPlugCommand("power off")).toBe(true);
    expect(isPlugCommand("brightness 50")).toBe(false);
    expect(isPlugCommand("scene sunset")).toBe(false);
    expect(isPlugCommand("")).toBe(false);
  });

  it("names the only two verbs a plug understands", () => {
    expect(commandProblem(PLUG, "brightness 50")).toBe(
      "a plug only supports power on or power off",
    );
    expect(commandProblem(PLUG, "power off")).toBeNull();
    expect(commandProblem(PLUG, "power on")).toBeNull();
  });

  it("leaves a light's command grammar alone", () => {
    expect(commandProblem(LIGHT, "brightness 50")).toBeNull();
    expect(commandProblem(undefined, "scene sunset")).toBeNull();
  });

  it("keeps a valid plug command and replaces a light one on target change", () => {
    expect(normalizePlugCommand("power off")).toBe("power off");
    expect(normalizePlugCommand("brightness 50")).toBe("power on");
    expect(normalizePlugCommand("")).toBe("power on");
  });
});
