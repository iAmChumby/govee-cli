"use client";

import * as React from "react";
import Link from "next/link";
import { Plug } from "lucide-react";

import { Chip, Panel, StatusDot } from "@/components/ui";
import type { DeviceSummary } from "@/lib/api";
import { cn } from "@/lib/cn";

import {
  isPlugMeasured,
  plugCaption,
  plugPowerWord,
  plugStateOf,
} from "./plug-caption";
import { PlugToggle } from "./plug-toggle";

/* ==================================================================
   PlugPlate — the dashboard card for a smart plug.

   Deliberately not a DevicePlate: a plug has no 3D model, no brightness,
   no colour and no scene, and it must never be mounted in the lamp stage
   (one WebGLRenderer serves every lamp). The instrument box holds a flat
   glyph and the measured state word; the caption carries the honesty
   case (offline / unreadable / last commanded) and wraps rather than
   truncating.
   ================================================================== */

export function PlugPlate({ device }: { device: DeviceSummary }) {
  const state = plugStateOf(device);
  const word = plugPowerWord(state);
  const caption = plugCaption(state, new Date());
  // A measured on/off needs no second copy of the same word. Every other
  // case (offline, unreadable, ledger-assumed) adds information.
  const showCaption = caption !== word;
  const measured = isPlugMeasured(state);
  const name = device.name ?? device.ref;
  const href = `/device/${encodeURIComponent(device.ref)}`;
  const online = state.online;
  const dotTone = online === false ? "off" : online === true ? "ok" : "warn";
  const dotLabel =
    online === false ? "offline" : online === true ? "online" : "online unknown";
  const [error, setError] = React.useState<string | null>(null);

  return (
    <Panel className="relative flex h-full min-w-0 flex-col p-4">
      <div className="flex min-w-0 items-center gap-2">
        <StatusDot tone={dotTone} label={dotLabel} />
        <Link
          href={href}
          className="min-w-0 flex-1 break-words text-title-sm font-medium leading-tight text-hi hover:underline hover:underline-offset-4 pointer-coarse:py-2"
        >
          {name}
        </Link>
        {device.driver ? (
          <Chip className="ml-auto shrink-0">{device.driver}</Chip>
        ) : null}
        {measured ? (
          <PlugToggle
            refId={device.ref}
            name={name}
            state={state}
            onError={setError}
            className="shrink-0"
          />
        ) : null}
      </div>

      <Link
        href={href}
        aria-label={`Open ${name} console — state ${word}`}
        className="group/stage mt-3 flex aspect-[4/3] flex-col items-center justify-center gap-2 rounded-stage border border-hairline bg-raised transition-colors duration-motion-200 group-hover/stage:border-hairline-strong sm:aspect-[16/10]"
      >
        <Plug
          size={42}
          strokeWidth={1.25}
          aria-hidden
          className={cn(
            "transition-colors duration-motion-200",
            word === "on" ? "text-hi" : "text-low",
          )}
        />
        <span
          data-plug-state={word}
          className={cn(
            "font-mono text-display uppercase leading-none tracking-caps",
            word === "on" ? "text-hi" : word === "off" ? "text-mid" : "text-low",
          )}
        >
          {word}
        </span>
        <span className="font-mono text-micro uppercase tracking-caps text-low">
          plug
        </span>
      </Link>

      {showCaption ? (
        <p
          data-plug-caption
          className="relative z-20 mt-3 whitespace-normal break-words font-mono text-data leading-snug text-mid"
        >
          {caption}
        </p>
      ) : null}

      {/* An unknown plug offers both actions explicitly; there is no switch
          position to infer the opposite of. */}
      {!measured ? (
        <div className="mt-3">
          <PlugToggle
            refId={device.ref}
            name={name}
            state={state}
            onError={setError}
          />
        </div>
      ) : null}

      {error ? (
        <p
          role="alert"
          className="relative z-20 mt-2 whitespace-normal break-words font-mono text-data leading-snug text-ember"
        >
          {error}
        </p>
      ) : null}

      <p className="mt-auto break-words pt-2 font-mono text-micro leading-snug text-low">
        {device.id}
      </p>
    </Panel>
  );
}
