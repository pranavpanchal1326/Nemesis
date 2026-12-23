import type { components } from "@/generated/api";

/**
 * The closure console's pure half — §E19.4, §21.2, Phase 15, FE-5.
 *
 * The three rules this screen exists to make legible, as functions:
 *
 *   · which photographs are the before and the after,
 *   · which of §21.2's conditions are met, and
 *   · **who closed it** — a citizen, silence, or the department.
 *
 * The last is the one §44 cares about. `confirmation_kind` is three-valued on
 * the wire precisely so that an auto-confirmed closure cannot be rendered as
 * a citizen's agreement, and every function here keeps the three apart.
 */

export type ClosureRecord = components["schemas"]["ClosureRecord"];
export type Verification = components["schemas"]["ClosureVerificationResponse"];
type Milestone = components["schemas"]["WorkOrderDetail"]["milestones"][number];

export interface EvidencePair {
  readonly before: string | null;
  readonly after: string | null;
}

const SHA256 = /^[0-9a-f]{64}$/;

/**
 * The before and after photographs, from the milestone log.
 *
 * Before is the **first** `start` milestone with media, after the **last**
 * `complete` milestone with media. First and last rather than any: a job
 * returned for rework is completed twice, and verification must compare the
 * site as reported against the site as it is now, not against the first,
 * rejected repair.
 */
export function evidencePair(milestones: readonly Milestone[]): EvidencePair {
  const media = (entry: Milestone): string | null => {
    const value = entry["media_sha256"];
    return typeof value === "string" && SHA256.test(value) ? value : null;
  };
  const before = milestones.find((entry) => entry["stage"] === "start" && media(entry) !== null);
  const after = [...milestones]
    .reverse()
    .find((entry) => entry["stage"] === "complete" && media(entry) !== null);
  return {
    before: before === undefined ? null : media(before),
    after: after === undefined ? null : media(after),
  };
}

/** Who closed it. `pending` while a window is open, `open` before one is. */
export type ClosedBy =
  "citizen_confirmed" | "auto_unconfirmed" | "department_closed" | "pending" | "open";

export function closedBy(record: ClosureRecord): ClosedBy {
  switch (record.confirmation_kind) {
    case "citizen_confirmed":
    case "auto_unconfirmed":
    case "department_closed":
      return record.confirmation_kind;
    case null:
    default:
      return record.confirmation_requested_at === null ? "open" : "pending";
  }
}

export interface Condition {
  readonly key: "beforeAfter" | "verified" | "requested" | "answered";
  readonly met: boolean;
}

/**
 * §21.2's conditions, in the order they are met.
 *
 * `answered` is met only by a citizen's yes. An auto-confirmation closes the
 * job — the window is the promise — but it does **not** meet this condition,
 * and the screen says so: the difference between "closed" and "a citizen
 * agreed it is fixed" is the entire point of asking.
 */
export function conditions(record: ClosureRecord, pair: EvidencePair): readonly Condition[] {
  return [
    { key: "beforeAfter", met: pair.before !== null && pair.after !== null },
    { key: "verified", met: record.ssim_passed === true },
    { key: "requested", met: record.confirmation_requested_at !== null },
    { key: "answered", met: record.confirmation_kind === "citizen_confirmed" },
  ];
}

/**
 * The outcome spread, in a fixed order, zeros included.
 *
 * Zeros are kept: "0 disputed" beside "1 confirmed of 40 asked" is what makes
 * a job closed by one citizen out of forty visibly that, rather than a tick.
 */
export const OUTCOME_ORDER = [
  "confirmed",
  "auto_confirmed",
  "disputed",
  "pending",
  "superseded",
] as const;

export function outcomeSpread(
  record: ClosureRecord,
): readonly { readonly outcome: string; readonly count: number }[] {
  const known = OUTCOME_ORDER.map((outcome) => ({
    outcome,
    count: record.outcomes[outcome] ?? 0,
  }));
  // An outcome this build does not know is still shown, after the known ones,
  // rather than silently dropped from a count an auditor will add up.
  const extra = Object.entries(record.outcomes)
    .filter(([outcome]) => !(OUTCOME_ORDER as readonly string[]).includes(outcome))
    .map(([outcome, count]) => ({ outcome, count }));
  return [...known, ...extra];
}

/** A score to three places, as the backend's threshold is written. */
export function score(value: number | null): string {
  return value === null ? "—" : value.toFixed(3);
}
