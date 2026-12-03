"use client";

import { motion } from "motion/react";

import { Chip, Panel, SectionLabel, Skeleton, StatusDot } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { usePlugDrivers } from "@/lib/queries";
import { panelIn } from "@/lib/motion";

/* ==================================================================
   Plug drivers — `GET /plugs/drivers`. Both halves are shown: a failed
   source that merely disappeared would read as "no drivers", and the
   registry's own import error is the actionable half. A plug whose
   driver failed to load reads "driver failed to load: <reason>" on its
   own card, never off.
   ================================================================== */

export function PlugDriversSection() {
  const drivers = usePlugDrivers();
  const loaded = drivers.data?.loaded ?? [];
  const failed = drivers.data?.failed ?? [];

  return (
    <motion.section variants={panelIn}>
      <SectionLabel index={6} title="plug drivers" />
      <Panel className="mt-3 p-5">
        {drivers.isLoading ? (
          <div className="space-y-3">
            {Array.from({ length: 2 }, (_, i) => (
              <Skeleton key={i} className="h-9 w-full" />
            ))}
          </div>
        ) : drivers.isError ? (
          <p role="alert" className="font-mono text-data leading-snug text-ember">
            could not load plug drivers:{" "}
            {drivers.error instanceof ApiError
              ? drivers.error.message
              : String(drivers.error)}
          </p>
        ) : loaded.length === 0 && failed.length === 0 ? (
          <p className="font-mono text-label leading-relaxed text-low">
            no plug drivers are loaded — plugs cannot be switched until one is
            installed
          </p>
        ) : (
          <>
            {loaded.length > 0 ? (
              <ul className="divide-y divide-hairline">
                {loaded.map((driver) => (
                  <li
                    key={`${driver.source}:${driver.name}`}
                    className="flex flex-col gap-1 py-3 first:pt-0 last:pb-0 sm:flex-row sm:items-center sm:gap-3"
                  >
                    <span className="flex min-w-0 items-center gap-2.5 sm:w-44">
                      <StatusDot tone="ok" label="loaded" />
                      <span className="break-words text-body font-medium text-hi">
                        {driver.name}
                      </span>
                    </span>
                    <span className="min-w-0 flex-1 break-words font-mono text-data text-low">
                      {driver.source}
                    </span>
                    <Chip className="shrink-0">api v{driver.api_version}</Chip>
                  </li>
                ))}
              </ul>
            ) : null}

            {failed.length > 0 ? (
              <div
                className={
                  loaded.length > 0
                    ? "mt-4 border-t border-hairline pt-4"
                    : undefined
                }
              >
                <p className="text-label uppercase leading-none tracking-micro text-ember">
                  failed to load
                </p>
                <ul className="mt-2 space-y-2">
                  {failed.map((failure, index) => (
                    <li
                      key={`${failure.source}:${index}`}
                      className="rounded-btn border border-ember/40 p-3"
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="min-w-0 break-words text-body font-medium text-hi">
                          {failure.name ?? failure.source}
                        </span>
                        <Chip tone="warn" className="ml-auto shrink-0">
                          failed
                        </Chip>
                      </div>
                      <p className="mt-1 break-words font-mono text-micro text-low">
                        {failure.source}
                      </p>
                      {/* The import error verbatim: it is the only actionable
                          half of a driver that never loaded. */}
                      <p className="mt-1 whitespace-normal break-words font-mono text-data leading-snug text-ember">
                        {failure.error}
                      </p>
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
          </>
        )}
      </Panel>
    </motion.section>
  );
}
