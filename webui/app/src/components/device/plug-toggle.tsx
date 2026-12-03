"use client";

import * as React from "react";

import { Pressable, Switch } from "@/components/ui";
import { ApiError, type PlugState } from "@/lib/api";
import { usePlugPower } from "@/lib/queries";
import { cn } from "@/lib/cn";

import { isPlugMeasured } from "./plug-caption";

/* ==================================================================
   PlugToggle — the one place a plug is commanded.

   A measured bool gets the Switch. Anything else (on=null, offline, or a
   bool that only the ledger remembers) gets BOTH explicit actions: a
   switch positioned at "off" would be asserting a state nobody measured,
   and toggling it would command the opposite of a guess.

   Nothing here is optimistic. The route's response is the follow-up read,
   and the parent renders that; a failure leaves the server's state alone
   and reports the error to the parent, which places it where the layout
   can show a full sentence.
   ================================================================== */

export function PlugToggle({
  refId,
  name,
  state,
  onError,
  className,
}: {
  refId: string;
  name: string;
  state: PlugState;
  /** Called with the failure message, or null when a new command starts. */
  onError?: (message: string | null) => void;
  className?: string;
}) {
  const power = usePlugPower();
  const busy = power.isPending;
  const measured = isPlugMeasured(state);

  async function command(on: boolean) {
    onError?.(null);
    try {
      await power.mutateAsync({ ref: refId, on });
    } catch (err) {
      onError?.(err instanceof ApiError ? err.message : String(err));
    }
  }

  return (
    <div className={cn("min-w-0", className)}>
      {measured ? (
        <Switch
          checked={state.on === true}
          onCheckedChange={(on) => void command(on)}
          ariaLabel={`Power ${name}`}
          pending={busy}
          disabled={busy}
        />
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {([true, false] as const).map((on) => (
            <Pressable
              key={on ? "on" : "off"}
              type="button"
              disabled={busy}
              aria-busy={busy || undefined}
              onClick={() => void command(on)}
              className="flex cursor-pointer items-center justify-center pointer-coarse:min-h-11 disabled:cursor-default disabled:opacity-40"
            >
              {/* The hit area grows under a coarse pointer; the ink does not. */}
              <span
                className={cn(
                  "inline-flex h-7 items-center rounded-btn border px-3 font-mono text-data leading-none transition-colors duration-motion-150",
                  on
                    ? "border-hairline-strong bg-accent-dim text-hi"
                    : "border-hairline text-mid hover:border-hairline-strong hover:text-hi",
                )}
              >
                turn {on ? "on" : "off"}
              </span>
            </Pressable>
          ))}
        </div>
      )}
    </div>
  );
}
