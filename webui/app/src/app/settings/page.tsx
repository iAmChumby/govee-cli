"use client";

import { motion } from "motion/react";

import { panelIn, staggerParent } from "@/lib/motion";

import { ConnectionSection } from "./connection-section";
import { DefaultsSection } from "./defaults-section";
import { DevicesSection } from "./devices-section";
import { GroupsSection } from "./groups-section";
import { LocationSection } from "./location-section";
import { PlugDriversSection } from "./plug-drivers-section";

/* ==================================================================
   Settings — connection health, device registry, groups and config
   defaults. Every section is a flat hairline Panel with divide-y
   rows and mono metadata, per the optical v2 contract.
   ================================================================== */

export default function SettingsPage() {
  return (
    <main className="min-h-0 min-w-0 flex-1 overflow-y-auto">
      <motion.div
        variants={staggerParent}
        initial="hidden"
        animate="show"
        className="mx-auto max-w-space-1080 space-y-5 px-6 pb-16 pt-6"
      >
        {/* head */}
        <motion.section variants={panelIn} className="flex flex-wrap items-end justify-between gap-4">
          <div>
            <h1 className="text-xl font-semibold leading-tight tracking-display text-hi">
              Settings
            </h1>
            <p className="mt-1 font-mono text-label text-low">
              sidecar · registry · groups · defaults
            </p>
          </div>
        </motion.section>

        <ConnectionSection />
        <DevicesSection />
        <GroupsSection />
        <DefaultsSection />
        <LocationSection />
        <PlugDriversSection />
      </motion.div>
    </main>
  );
}
