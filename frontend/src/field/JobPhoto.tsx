"use client";

import { useRef, useState } from "react";

import { newIdempotencyKey } from "@/lib/api/idempotency";
import type { EvidenceStage } from "@/lib/api/field";
import { t, type Strings } from "@/lib/i18n/strings";
import { compressPhoto, type CompressionResult } from "@/lib/media/compress";
import { drain, enqueue } from "@/lib/offline/queue";
import { CUES } from "@/sound/cues";
import { sound } from "@/sound/graph";

import { CaptureResult } from "./CaptureResult";
import type { PhotoState } from "./job-list";

/**
 * One photograph of one job — §E21, ADR-0083.
 *
 * It writes to the outbox and never to the network, exactly as the report
 * camera does (ADR-0056), so it works in a basement and it does not wait for a
 * location fix: the job already has a place.
 *
 * The control stays usable whatever the state says. A job sent back for rework
 * needs a new photograph of a stage that already has one.
 */
export function JobPhoto({
  workOrderId,
  stage,
  takenBy,
  state,
  describedBy,
  strings,
}: {
  readonly workOrderId: string;
  readonly stage: EvidenceStage;
  readonly takenBy: string;
  readonly state: PhotoState;
  /** The job's heading, so two "Before the work" controls are not one name. */
  readonly describedBy: string;
  readonly strings: Strings;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [last, setLast] = useState<CompressionResult | null>(null);
  const [failed, setFailed] = useState(false);

  async function onFile(file: File | undefined): Promise<void> {
    if (file === undefined) return;
    setBusy(true);
    setFailed(false);
    try {
      sound.play("shutter", CUES.shutter.bus, CUES.shutter.recipe);
      const compressed = await compressPhoto(file);
      const queued = await enqueue({
        idempotencyKey: newIdempotencyKey(),
        workOrderId,
        stage,
        takenBy,
        photo: compressed.blob,
      });
      setLast(queued ? compressed : null);
      setFailed(!queued);
      if (queued) void drain();
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
      if (input.current !== null) input.current.value = "";
    }
  }

  return (
    <div className="jobs__photo" data-stage={stage} data-photo={state}>
      <label className="jobs__button type-heading">
        <input
          ref={input}
          type="file"
          accept="image/*"
          capture="environment"
          className="jobs__input"
          aria-describedby={describedBy}
          disabled={busy}
          onChange={(event) => {
            void onFile(event.target.files?.[0]);
          }}
        />
        {t(strings, busy ? "field.capture.working" : `field.jobs.photo.${stage}`)}
      </label>
      <p className="jobs__state type-body" role="status">
        {t(strings, `field.jobs.state.${state}`)}
      </p>
      {failed ? (
        <p className="field__warning type-body" role="alert">
          {t(strings, "field.jobs.notSaved")}
        </p>
      ) : null}
      {last === null ? null : <CaptureResult result={last} strings={strings} />}
    </div>
  );
}
