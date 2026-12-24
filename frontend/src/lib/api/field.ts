import type { components } from "@/generated/api";

import { detailOf } from "./bff-client";
import { ApiError } from "./complaints";

/**
 * The crew's two calls — §E21, ADR-0083. To this application's own BFF, never
 * to the API (ADR-0040).
 *
 * `ApiError` rather than `bff-client.ts`'s plain `Error`, because the outbox
 * decides by *status*: a 401 waits for a person to sign in, a 5xx is tried
 * again, and a 409 is over.
 */

export type FieldJobs = components["schemas"]["FieldJobs"];
export type FieldJob = components["schemas"]["FieldJob"];
export type FieldStage = components["schemas"]["FieldStage"];

/** The two moments a crew photographs a job. */
export const EVIDENCE_STAGES = ["start", "complete"] as const;
export type EvidenceStage = (typeof EVIDENCE_STAGES)[number];

/** A photograph for a job, before it has been sent. */
export interface EvidenceDraft {
  /** Minted with the draft and never with the request (`idempotency.ts`). */
  readonly idempotencyKey: string;
  readonly workOrderId: string;
  readonly stage: EvidenceStage;
  /** Who took it. The server records evidence as whoever is signed in when it
   *  arrives, so on a shared phone it must wait for this person. */
  readonly takenBy: string;
  readonly photo: Blob;
}

async function fail(response: Response, fallback: string): Promise<never> {
  const body: unknown = await response.json().catch(() => null);
  throw new ApiError(response.status, detailOf(body) ?? fallback);
}

export async function fetchFieldJobs(): Promise<FieldJobs> {
  const response = await fetch("/api/field/jobs", { cache: "no-store" });
  if (!response.ok) return fail(response, "Your jobs could not be read.");
  return (await response.json()) as FieldJobs;
}

/** Send one photograph. Resolves to whether the server already had it. */
export async function submitEvidence(
  draft: EvidenceDraft,
): Promise<{ readonly replayed: boolean }> {
  const form = new FormData();
  form.set("stage", draft.stage);
  form.set("photo", draft.photo, "capture.jpg");

  const response = await fetch(`/api/field/evidence/${encodeURIComponent(draft.workOrderId)}`, {
    method: "POST",
    body: form,
    headers: { "Idempotency-Key": draft.idempotencyKey },
  });
  if (!response.ok) return fail(response, "That photo could not be sent.");
  return { replayed: response.headers.get("Idempotent-Replay") === "true" };
}
