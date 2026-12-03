"use client";

import * as React from "react";
import { motion, useReducedMotion } from "motion/react";
import { AlertTriangle, CheckCircle2, MinusCircle, Pencil, Plug, RotateCcw, Trash2, XCircle } from "lucide-react";

import { Button, Chip, Panel } from "@/components/ui";
import {
  type CapturedDevice,
  type RoomSceneRestoreResult,
  type RoomSceneSummary,
} from "@/lib/api";
import { useDeleteRoom, useDevices, useRestoreRoom, useRoomReferences } from "@/lib/queries";
import { AuthoredSceneDialog } from "@/components/rooms/authored-scene-dialog";
import { referenceWarning } from "@/components/rooms/authored-scene";
import { aggregateBleed } from "@/components/rooms/room-scene-bleed";
import { plugPowerWordFor } from "@/components/device/plug-caption";
import { useDeviceBleed } from "@/lib/device-bleed";
import { cn } from "@/lib/cn";

/* ==================================================================
   RoomSceneCard — WEBUI_V3_SPEC.md §10 T28. Tier: card surface is
   SIGNAL-SPILL (aggregate bleed, real captured data, never invented —
   see room-scene-bleed.ts); restore/delete are CONTROL-RESPONSE via
   the shared Button's own press physics, nothing added here.
   ================================================================== */

/** "3m ago" / "2h ago" / "5d ago" / a plain date past a month. */
function formatCapturedAt(iso: string): string {
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  const minutes = Math.round((Date.now() - then) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 30) return `${days}d ago`;
  return new Date(iso).toLocaleDateString();
}

export function RoomSceneCard({
  scene,
  detail,
}: {
  scene: RoomSceneSummary;
  /** the full per-device capture. `GET /rooms` carries this for every scene
   *  (room scenes are a local file, so sending it costs nothing upstream),
   *  which is what lets a card tint itself correctly on a cold page load and
   *  not just for a scene captured in this session. */
  detail?: CapturedDevice[];
}) {
  const cardRef = React.useRef<HTMLDivElement>(null);
  const devices = useDevices();
  const restoreRoom = useRestoreRoom();
  const deleteRoom = useDeleteRoom();
  const reduced = useReducedMotion();

  const [restoring, setRestoring] = React.useState(false);
  const [deleting, setDeleting] = React.useState(false);
  const [armDelete, setArmDelete] = React.useState(false);
  const [editOpen, setEditOpen] = React.useState(false);
  // Arming delete fetches which schedule rules point at this scene, so the
  // confirm step can name what will stop firing.
  const references = useRoomReferences(armDelete ? scene.name : null);
  const warning = armDelete && references.data ? referenceWarning(references.data.rules) : null;
  const checkingRefs = armDelete && references.isFetching;
  const [lastRestore, setLastRestore] = React.useState<RoomSceneRestoreResult | null>(null);

  const plugs = React.useMemo(
    () => (detail ?? []).filter((d) => d.kind === "plug"),
    [detail],
  );
  const { hsl, on, brightness } = React.useMemo(() => aggregateBleed(detail ?? []), [detail]);
  useDeviceBleed(cardRef, hsl, on, brightness);

  React.useEffect(() => {
    if (!armDelete) return;
    const id = window.setTimeout(() => setArmDelete(false), 10_000);
    return () => window.clearTimeout(id);
  }, [armDelete]);

  const nameOf = React.useCallback(
    (ref: string) => devices.data?.find((d) => d.ref === ref || d.id === ref)?.name ?? ref,
    [devices.data],
  );

  async function handleRestore() {
    setRestoring(true);
    try {
      setLastRestore(await restoreRoom(scene.name));
    } catch {
      // useRestoreRoom's own onError already toasted; nothing to add.
    } finally {
      setRestoring(false);
    }
  }

  async function handleDelete() {
    if (!armDelete) {
      setArmDelete(true);
      return;
    }
    if (checkingRefs) return;
    setArmDelete(false);
    setDeleting(true);
    try {
      await deleteRoom(scene.name);
    } catch {
      // useDeleteRoom's own onError already toasted.
    } finally {
      setDeleting(false);
    }
  }

  return (
    <div ref={cardRef} className="min-w-0">
      <Panel bleed className="relative flex h-full min-w-0 flex-col p-4">
        <div className="flex items-start gap-2">
          <div className="min-w-0 flex-1">
            <p className="break-words text-title-sm font-medium leading-tight text-hi">{scene.name}</p>
            <p className="mt-0.5 font-mono text-data text-low">{formatCapturedAt(scene.created_at)}</p>
          </div>
          <div className="flex shrink-0 flex-wrap justify-end gap-1">
            <Chip>{scene.source === "authored" ? "authored" : "captured"}</Chip>
            <Chip>
              {scene.device_count} {scene.device_count === 1 ? "device" : "devices"}
            </Chip>
          </div>
        </div>

        {scene.note ? (
          <p className="mt-2 whitespace-normal break-words font-mono text-data leading-snug text-low">
            {scene.note}
          </p>
        ) : null}

        {scene.unknown_count > 0 ? (
          <p className="mt-2 flex items-start gap-1.5 font-mono text-data leading-snug text-ember">
            <AlertTriangle size={12} strokeWidth={1.75} aria-hidden className="mt-px shrink-0" />
            {scene.unknown_count} {scene.unknown_count === 1 ? "device was" : "devices were"} unknown
            at capture — skipped on restore, not guessed
          </p>
        ) : null}

        {/* Plugs are listed separately and never tint the card: a socket has
            no colour, and an on plug says nothing about the room's light.
            A plug captured unreadable reads "unknown", never "off". */}
        {plugs.length > 0 ? (
          <ul className="mt-3 space-y-1 border-t border-hairline pt-2.5">
            {plugs.map((plug) => {
              const word = plugPowerWordFor(plug.power);
              return (
                <li
                  key={plug.device_id}
                  className="flex flex-wrap items-center gap-1.5 font-mono text-data leading-snug"
                >
                  <Plug size={11} strokeWidth={1.75} aria-hidden className="shrink-0 text-low" />
                  <span className="min-w-0 break-words text-mid">
                    <span className="sr-only">plug </span>
                    {nameOf(plug.device_id)}
                  </span>
                  <span
                    className={cn(
                      "ml-auto shrink-0 uppercase tracking-caps",
                      word === "on" ? "text-hi" : word === "off" ? "text-mid" : "text-low",
                    )}
                  >
                    {word}
                  </span>
                </li>
              );
            })}
          </ul>
        ) : null}

        <div className="mt-auto flex items-center gap-2 pt-3">
          <Button
            variant="solid"
            size="sm"
            busy={restoring}
            onClick={() => void handleRestore()}
            className="flex-1"
          >
            <RotateCcw size={13} strokeWidth={1.75} aria-hidden />
            restore
          </Button>
          {scene.source === "authored" ? (
            <Button
              size="sm"
              variant="ghost"
              aria-label={`Edit ${scene.name}`}
              onClick={() => setEditOpen(true)}
              className="shrink-0"
            >
              <Pencil size={13} strokeWidth={1.5} aria-hidden />
              edit
            </Button>
          ) : null}
          <Button
            size="sm"
            variant={armDelete ? "danger" : "ghost"}
            busy={deleting || checkingRefs}
            aria-label={armDelete ? `Confirm delete ${scene.name}` : `Delete ${scene.name}`}
            onClick={() => void handleDelete()}
            className={cn("shrink-0 justify-center", armDelete ? "px-2.5" : "w-8 px-0")}
          >
            {armDelete ? "confirm?" : <Trash2 size={13} strokeWidth={1.5} aria-hidden />}
          </Button>
        </div>

        {armDelete && !checkingRefs ? (
          <p role="alert" className="mt-2 flex items-start gap-1.5 font-mono text-data leading-snug text-ember">
            <AlertTriangle size={12} strokeWidth={1.75} aria-hidden className="mt-px shrink-0" />
            {references.isError
              ? "could not check which schedule rules use this scene — deleting may stop them firing"
              : (warning ?? "no schedule rules use this scene")}
          </p>
        ) : null}

        {/* restore results — per device, including skipped_reason. Surfaced
            here rather than left to the mutation's toast alone, which can
            only summarise a whole scene, not enumerate every device. */}
        {lastRestore ? (
          <motion.ul
            initial={reduced ? undefined : { opacity: 0, height: 0 }}
            animate={{ opacity: 1, height: "auto" }}
            className="mt-3 space-y-1 overflow-hidden border-t border-hairline pt-2.5"
          >
            {lastRestore.results.map((step) => (
              <li key={step.ref} className="flex flex-wrap items-start gap-1.5 font-mono text-data leading-snug">
                {/* A skip gets its own mark. The route reports it as ok:true —
                    correctly, since nothing failed — but a green tick beside
                    the word "skipped" tells the eye the device was restored
                    when it deliberately wasn't, which is the one thing this
                    whole feature is built not to do. */}
                {step.skipped_reason ? (
                  <MinusCircle size={11} strokeWidth={2} aria-hidden className="mt-px shrink-0 text-low" />
                ) : step.ok ? (
                  <CheckCircle2 size={11} strokeWidth={2} aria-hidden className="mt-px shrink-0 text-sage" />
                ) : (
                  <XCircle size={11} strokeWidth={2} aria-hidden className="mt-px shrink-0 text-ember" />
                )}
                {/* Neither the name nor the reason truncates: on a
                    phone the reason is long enough to squeeze every name down
                    to one letter ("B… — skipped: mode was unknown when…"),
                    which loses the only part identifying which light it is. */}
                <span className="shrink-0 text-mid">{nameOf(step.ref)}</span>
                {/* §11.2(6): this is the entire reason room scenes exist —
                    a device that got skipped rather than guessed, and why.
                    The sentence wraps at every width and is never hidden behind
                    a tooltip or an ellipsis. */}
                {step.skipped_reason ? (
                  <span
                    className="min-w-0 flex-1 basis-40 whitespace-normal break-words text-low"
                  >
                    — skipped: {step.skipped_reason}
                  </span>
                ) : step.error ? (
                  <span
                    className="min-w-0 flex-1 basis-40 whitespace-normal break-words text-ember"
                  >
                    — {step.error}
                  </span>
                ) : null}
                {step.notes && step.notes.length > 0 ? (
                  <span className="block min-w-0 basis-full break-words pl-space-17 text-low">
                    {step.notes.map((note, i) => (
                      <span key={i} className="block">
                        {note}
                      </span>
                    ))}
                  </span>
                ) : null}
              </li>
            ))}
          </motion.ul>
        ) : null}
      </Panel>
      {scene.source === "authored" ? (
        <AuthoredSceneDialog open={editOpen} onOpenChange={setEditOpen} scene={scene} />
      ) : null}
    </div>
  );
}
