import type { EvidenceStage, FieldJob, FieldJobs } from "@/lib/api/field";
import { evidenceOf, type QueuedSubmission } from "@/lib/offline/queue";

/**
 * What the job list says, decided away from the component that says it — §E21.
 */

export type PhotoState =
  | "none"
  /** On this phone. The city does not have it. */
  | "unsent"
  /** Sent, and not evidence until it has been redacted (ADR-0083). */
  | "checking"
  | "recorded"
  | "unreadable"
  | "job_moved_on"
  | "not_processed";

/**
 * Where one stage's photograph has got to.
 *
 * The phone's own row speaks first while it is unsent: a crew that has just
 * retaken a refused photograph must not still be reading the old refusal.
 */
export function photoState(
  job: FieldJob,
  stage: EvidenceStage,
  rows: readonly QueuedSubmission[],
): PhotoState {
  const mine = rows.filter((row) => {
    const evidence = evidenceOf(row);
    return evidence?.workOrderId === job.work_order_id && evidence.stage === stage;
  });
  if (mine.some((row) => row.state !== "sent" && row.state !== "parked")) return "unsent";

  const known = job.evidence.find((entry) => entry.stage === stage);
  if (known?.state === "pending") return "checking";
  if (known?.state === "recorded") return "recorded";
  if (known?.state === "refused") {
    return known.refusal === "unreadable" || known.refusal === "job_moved_on"
      ? known.refusal
      : "not_processed";
  }
  // Sent, and the list on screen was read before it arrived.
  return mine.some((row) => row.state === "sent") ? "checking" : "none";
}

/** Whether another read of the list could say something new. */
export function stillChecking(jobs: FieldJobs | null, rows: readonly QueuedSubmission[]): boolean {
  return (jobs?.items ?? []).some((job) =>
    (["start", "complete"] as const).some((stage) => photoState(job, stage, rows) === "checking"),
  );
}

interface Place {
  readonly latitude: number;
  readonly longitude: number;
}

/** Metres between two places. Two jobs can share a category and a ward, and
 *  this is what tells them apart to somebody standing at one of them. */
export function metresBetween(a: Place, b: Place): number {
  const radians = Math.PI / 180;
  const half = (angle: number): number => Math.sin((angle * radians) / 2) ** 2;
  const h =
    half(b.latitude - a.latitude) +
    Math.cos(a.latitude * radians) *
      Math.cos(b.latitude * radians) *
      half(b.longitude - a.longitude);
  return 2 * 6_371_000 * Math.asin(Math.sqrt(h));
}

const SAVED = "nemesis.field.jobs";

/** The last list this phone was given, for the basement it is opened in. */
export function savedJobs(): FieldJobs | null {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(SAVED) ?? "null");
    return typeof parsed === "object" &&
      parsed !== null &&
      Array.isArray((parsed as FieldJobs).items)
      ? (parsed as FieldJobs)
      : null;
  } catch {
    return null;
  }
}

/** Keep the list, or with `null` forget it: a phone nobody is signed in on
 *  does not go on listing somebody's work. */
export function saveJobs(jobs: FieldJobs | null): void {
  try {
    if (jobs === null) localStorage.removeItem(SAVED);
    else localStorage.setItem(SAVED, JSON.stringify(jobs));
  } catch {
    // Storage is blocked. The list still works while there is signal.
  }
}
