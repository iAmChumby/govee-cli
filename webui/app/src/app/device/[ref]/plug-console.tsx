"use client";

import * as React from "react";
import { motion } from "motion/react";
import { Plug } from "lucide-react";

import { Chip, Panel, StatusDot } from "@/components/ui";
import type { PlugState } from "@/lib/api";
import { cn } from "@/lib/cn";
import { panelIn, staggerParent } from "@/lib/motion";
import {
  isPlugMeasured,
  plugCaption,
  plugPowerWord,
  plugStateOf,
} from "@/components/device/plug-caption";
import { PlugToggle } from "@/components/device/plug-toggle";

/* ==================================================================
   /device/[ref] for a plug. Deliberately mounts NO LampStage: plugs
   have no 3D model, and the app has exactly one WebGLRenderer serving
   the lamps — a plug must never be handed to it. The instrument box is
   a flat glyph and the measured state word; the caption states the
   provenance (measured / offline / unreadable / last commanded).
   ================================================================== */

export function PlugConsole({
  refId,
  device,
}: {
  refId: string;
  /** Only the fields a plug page reads. `DeviceState.active` is null on the
   *  wire for a plug, so taking the whole `DeviceState` would type a lie. */
  device: {
    ref: string;
    id: string;
    model: string | null;
    name: string | null;
    driver?: string | null;
    online: boolean | null;
    plug_state?: PlugState | null;
  };
}) {
  const state = plugStateOf(device);
  const word = plugPowerWord(state);
  const caption = plugCaption(state, new Date());
  const showCaption = caption !== word;
  const measured = isPlugMeasured(state);
  const name = device.name ?? device.ref;
  const online = state.online;
  const dotTone = online === false ? "off" : online === true ? "ok" : "warn";
  const dotLabel =
    online === false ? "offline" : online === true ? "online" : "online unknown";
  const [error, setError] = React.useState<string | null>(null);

  return (
    <motion.div
      variants={staggerParent}
      initial="hidden"
      animate="show"
      className="mt-4 max-md:mt-2 grid min-w-0 items-start gap-5 max-md:gap-3 lg:grid-cols-[minmax(0,11fr)_minmax(0,9fr)]"
    >
      <motion.section variants={panelIn} className="lg:sticky lg:top-6">
        <Panel className="relative flex min-h-space-260 flex-col items-center justify-center gap-3 px-6 py-6 sm:min-h-space-380 lg:min-h-space-480">
          <Plug
            size={92}
            strokeWidth={1}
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
          {showCaption ? (
            <p
              data-plug-caption
              className="relative z-20 max-w-prose whitespace-normal break-words px-6 text-center font-mono text-data leading-snug text-mid"
            >
              {caption}
            </p>
          ) : null}
        </Panel>
        <p className="mt-3 px-1 font-mono text-data leading-relaxed text-low">
          {device.id} · {device.driver ?? "no driver"} · plug
        </p>
      </motion.section>

      <motion.section variants={panelIn}>
        <Panel className="px-5 pb-5 pt-4">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <StatusDot tone={dotTone} label={dotLabel} />
            <h1 className="min-w-0 break-words text-title-sm font-medium leading-tight text-hi">
              {name}
            </h1>
            <Chip className="ml-auto shrink-0">
              {device.driver ?? "plug"}
            </Chip>
          </div>
          <p className="mt-1 font-mono text-data text-low">
            kind · plug{device.model ? ` · ${device.model}` : ""}
          </p>

          <div className="mt-8">
            <span className="block text-label uppercase leading-none tracking-micro text-mid">
              power
            </span>
            <div className="mt-3 flex flex-wrap items-center gap-4">
              <PlugToggle
                refId={refId}
                name={name}
                state={state}
                onError={setError}
              />
              <span className="font-mono text-data text-mid">
                {measured ? "state measured" : "state unmeasured"}
              </span>
            </div>
            {error ? (
              <p
                role="alert"
                className="relative z-20 mt-3 whitespace-normal break-words font-mono text-data leading-snug text-ember"
              >
                {error}
              </p>
            ) : null}
          </div>

          <p className="mt-8 border-t border-hairline pt-4 font-mono text-micro leading-snug text-low">
            a plug has one control. this console never reads &ldquo;off&rdquo; from an
            unreadable state; the caption above says what was measured and what was only
            commanded.
          </p>
        </Panel>
      </motion.section>
    </motion.div>
  );
}
