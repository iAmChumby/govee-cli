"use client";

import * as React from "react";
import { useParams } from "next/navigation";
import { motion } from "motion/react";
import { RefreshCw } from "lucide-react";

import { BackUp, Button, Panel, Skeleton } from "@/components/ui";
import { LampStage } from "@/lib/lamp3d/LampStage";
import { useDeviceState } from "@/lib/queries";
import { ApiError } from "@/lib/api";
import { panelIn, staggerParent } from "@/lib/motion";
import { ControlDeck } from "./control-deck";
import { PlugConsole } from "./plug-console";

/* ==================================================================
   /device/[ref] — Device console (WEBUI_SPEC §5.3).
   Left: the large faithful stage renderer. Right: control deck tabs.
   Collapses to a stacked column on narrow screens; StatusStrip footer.
   ================================================================== */

/** Next hands params already URL-encoded-safe; decode defensively. */
function safeDecode(raw: string | undefined): string {
  if (!raw) return "";
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

export default function DeviceConsolePage() {
  const params = useParams<{ ref: string }>();
  const ref = safeDecode(Array.isArray(params?.ref) ? params.ref[0] : params?.ref);

  // Keyed by ref: navigating between devices remounts the whole console, so
  // tab state, dial scrub, segment selection and scroll never leak from one
  // device into the next. The query cache keeps revisits instant regardless.
  return ref !== "" ? <DeviceConsoleContent key={ref} ref={ref} /> : null;
}

function DeviceConsoleContent({ ref }: { ref: string }) {
  const state = useDeviceState(ref);

  return (
    <main className="min-h-0 min-w-0 flex-1 overflow-y-auto pointer-coarse:pb-safe-bottom">
      {/*
        T34 (WEBUI_V3_SPEC §11.6): the dial's vertical position is chassis-
        above-it plus the stage height. Every `max-md:` here shaves the
        chassis stack (container padding, back-link-to-grid margin, the
        caption's margin/line-height, the grid gap) *before* the stage
        height is touched at all, per the task's ordering. Total chassis
        recovery below md is ~59px; the stage's bare value below picks up
        the rest. None of these are resets of a shared class — each is a
        pure `max-md:` addition, inert at and above md by construction
        (§11.1), so 1440x900 cannot move.
      */}
      {/*
        #10 landscape (measured, see reports/wave2-fix.md): on a landscape
        phone the deck's brightness dial has to be *fully* inside the
        scroll viewport on first paint, and the fold there is `main`'s
        bottom edge, not the window's — the 48px top bar and the 32px
        status strip are the app's chrome, and `main` is the scroller
        between them. At 667×375 that leaves 295px of height for a
        160px dial, a 44px tab rail, a 44px power switch and a 49px back
        link, so every pixel of chrome above the dial is spent.

        The container's padding is part of that chrome: `pt-6` (24px) at
        landscape widths put 24px of nothing between the top bar and the
        back link, and `px-6` (24px a side) took 48px of the 667px width
        away from the two columns. `pointer-coarse:landscape:` only —
        desktop and portrait phone keep every value they have today.
      */}
      <div className="mx-auto max-w-space-1200 px-6 pb-14 pt-6 max-md:pt-3 pointer-coarse:landscape:px-3 pointer-coarse:landscape:pt-2">
        {/*
          §11.3: this is the only way back to the dashboard other than the
          top-bar nav, and it measures 87x17 — nowhere near the 44px floor.
          `pointer-coarse:py-4` adds 16px above and below, taking the box to
          ~49px (17 + 32), comfortably past 44 rather than landing on it.

          Growing padding alone would push T34's chassis stack down: that
          task already trimmed the container padding, this margin and the
          caption just to get the brightness dial above the fold at
          390x844, and 32px of added flow height here would eat straight
          back into that budget. `pointer-coarse:-my-4` cancels it exactly
          in the flow, without touching the box's own rendered size: for a
          statically-positioned element, the next sibling's flow position
          is (elementBottom + marginBottom). Padding moves elementBottom
          down by 16px; margin-bottom of -16px subtracts the same 16px
          back off, so the grid below sits at the identical y it had
          before this change (elementTop shifts up 16px into the
          container's own top padding for the same reason, in the other
          direction — nothing else lives above this link to collide with).
          Net: the tappable box grows to 49px tall, the document flow does
          not grow at all.

          Both utilities are `pointer-coarse:`-gated, so a mouse-driven
          1440x900 desktop never matches the media query and the link's
          box stays exactly 87x17 — the padding/margin pair doesn't merely
          cancel *each other*, it's inert in its entirety at fine pointer,
          which is what the gate in §11.1 checks.
        */}
        <BackUp />

        {state.isLoading ? (
          <LoadingSkeleton />
        ) : state.isError || !state.data ? (
          <ErrorPanel
            message={
              state.error instanceof ApiError
                ? state.error.message
                : "The sidecar could not resolve that device."
            }
            onRetry={() => void state.refetch()}
          />
        ) : state.data.kind === "plug" ? (
          // No LampStage on this branch: a plug is not a lamp and must never
          // reach the shared WebGL renderer.
          <PlugConsole refId={ref} device={state.data} />
        ) : (
          <motion.div
            variants={staggerParent}
            initial="hidden"
            animate="show"
            // #10 landscape: the grid is the other half of the fold
            // budget. `mt-4`/`gap-5` are chrome above the dial, so
            // landscape trims them (`mt-3`, `gap-3`); and the two columns
            // split evenly instead of 11:9, because the *deck* column is
            // what the dial lives in and at 667px the 9fr column was
            // 273px — too narrow for the device header (306px of name,
            // model chip, transport chip and power switch) to stay on one
            // line, and too narrow for the dial's own row (dial + the
            // power/odometer column) to fit without overlapping. An
            // equal split gives the deck 316px at 667×375 and 404px at
            // 844×390; the stage gives up 18px and 23px of width, which
            // is invisible in a stage whose height is capped at 52dvh
            // anyway. `pointer-coarse:landscape:` only.
            className="mt-4 max-md:mt-2 grid min-w-0 items-start gap-5 max-md:gap-3 lg:grid-cols-[minmax(0,11fr)_minmax(0,9fr)] pointer-coarse:landscape:mt-3 pointer-coarse:landscape:gap-3 pointer-coarse:landscape:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]"
          >
            {/* stage column */}
            <motion.section variants={panelIn} className="lg:sticky lg:top-6">
              {/*
                Bare value only (T34): sm:/lg: already fully override this
                property at their breakpoints, so lowering the bare value
                only touches widths below sm (the 390px gate included) and
                cannot move the sm/lg/desktop renders — unlike a shared
                class elsewhere in this codebase, there is no "forgotten
                override" failure mode here because the overrides already
                exist and already win unconditionally above sm. 320->260
                is the stage's contribution to T34's fold budget; the rest
                comes from the max-md: chassis trims around it.

                #10 landscape: `pointer-coarse:landscape:` only. A landscape
                phone (844×390, 667×375) is ≥sm wide, so sm:h-space-380 would
                otherwise own the stage at 380px and push the deck's dial
                under the fold. The stacked variant sorts after sm: in
                Tailwind's emitted CSS (two variant bits > one), so the
                token wins exactly where it applies; portrait phones and
                fine-pointer desktops never match it at all.
              */}
              <LampStage state={state.data} className="h-space-260 sm:h-space-380 lg:h-space-480 pointer-coarse:landscape:h-stage-height-landscape" />
              <p className="mt-3 max-md:mt-1.5 px-1 font-mono text-data leading-relaxed max-md:leading-snug text-low">
                {state.data.id}
                {state.data.model === "H6022" ? " · 132-led 12×11 wrapped matrix" : ""}
                {state.data.capabilities?.segments
                  ? ` · ${state.data.capabilities.segment_count_cloud} cloud segments`
                  : ""}
              </p>
            </motion.section>

            {/* control deck column */}
            <ControlDeck refId={ref} state={state.data} />
          </motion.div>
        )}
      </div>
    </main>
  );
}

/* ---------------------------------------------------------------- states */

function LoadingSkeleton() {
  return (
    <div className="mt-4 max-md:mt-2 grid min-w-0 items-start gap-5 max-md:gap-3 lg:grid-cols-[minmax(0,11fr)_minmax(0,9fr)] pointer-coarse:landscape:mt-3 pointer-coarse:landscape:gap-3 pointer-coarse:landscape:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
      {/* stage skeleton — mirrors the loaded stage's bare-value height (T34) so the skeleton-to-content swap doesn't itself jump the layout; landscape mirror per #10 */}
      <div className="flex h-space-260 items-center justify-center rounded-stage border border-hairline bg-raised sm:h-space-380 lg:h-space-480 pointer-coarse:landscape:h-stage-height-landscape">
        <Skeleton className="h-40 w-40 rounded-full" />
      </div>
      {/* deck skeleton */}
      <Panel className="px-5 pb-5 pt-4 max-md:pt-3 pointer-coarse:landscape:pt-2">
        <Skeleton className="h-6 w-48" />
        <Skeleton className="mt-4 h-7 w-full max-w-xs" />
        {/* mirrors the loaded cluster's deliberate no-wrap arrangement below md (T34) */}
        <div className="mt-8 flex flex-wrap justify-around gap-6 max-md:flex-nowrap max-md:justify-between max-md:gap-4">
          {/* the dial's landscape size, so the skeleton-to-content swap does
              not jump (see control-deck.tsx's `--dial-size`) */}
          <Skeleton className="h-space-160 w-space-160 shrink-0 rounded-full pointer-coarse:landscape:h-space-136 pointer-coarse:landscape:w-space-136" />
          <div className="w-36 max-md:w-space-120 space-y-3 py-4">
            <Skeleton className="h-3 w-20" />
            <Skeleton className="h-9 w-full" />
          </div>
        </div>
        <Skeleton className="mt-8 h-5 w-full" />
        <Skeleton className="mt-6 h-7 w-full max-w-sm" />
      </Panel>
    </div>
  );
}

function ErrorPanel({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <Panel className="mt-4 border-ember/40 p-5">
      <p className="text-body font-medium text-hi">Device unavailable</p>
      <p className="mt-1 font-mono text-data leading-relaxed text-mid">{message}</p>
      <Button variant="ghost" size="sm" className="mt-4" onClick={onRetry}>
        <RefreshCw size={12} strokeWidth={1.75} aria-hidden />
        retry
      </Button>
    </Panel>
  );
}
