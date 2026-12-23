import type { RealtimeEnvelope } from "./envelope";

/**
 * Who closed it, read off the stream — §21.2, §44, ADR-0078, G18, ADR-0081.
 *
 * **One closure, two opposite facts.** The backend records a closure when a
 * reporter says the repair is real, and records it in exactly the same events
 * when the confirmation window runs out and nobody has said anything. Both
 * close the job. Only the first is a person agreeing, and `auto_confirmed` is
 * the only thing on the envelope that says which one happened.
 *
 * **And one closure, two chains.** `citizen_confirmed` names the work order,
 * once per job. `complaint_closure_recorded` names each report the job answers,
 * appended in the same transaction, and since ADR-0081 it carries the same
 * flag. A surface reads the chain it holds an id on: the map holds clusters and
 * finds the job through `work_order_created`, and a figure that follows one
 * report holds that report's id and no job's.
 *
 * It is read here, once, because two surfaces draw it — the map
 * (`clay/live.ts`) and the figure (`ink/live-ink.ts`) — and both of them used to
 * take silence for agreement. The names are the API's own, from
 * `ClosureRecord.confirmation_kind`, so the map, the figure and the closure
 * console call one fact by one name.
 */
export type ClosureEnding = "citizen_confirmed" | "auto_unconfirmed";

/** The two event types that can record a closure's ending, one per chain. */
const CLOSURE_EVENTS: ReadonlySet<string> = new Set([
  "citizen_confirmed",
  "complaint_closure_recorded",
]);

/**
 * The ending this envelope records, or `null` where it does not record one.
 *
 * A flag that is missing, or is not a boolean, is `null` too. ADR-0016 is
 * default-deny, so a field can legitimately stop arriving, and an ending nobody
 * stated is neither a yes nor a silence. A surface handed `null` draws nothing.
 *
 * That covers the report's closure steps that end nothing: the repair passing
 * its photograph check, a dispute, a reopening, a department closing the job
 * itself. Nobody was asked in any of them, so the backend publishes the flag as
 * `null`, and this returns `null` for them without having to know their names.
 */
export function closureEnding(envelope: RealtimeEnvelope): ClosureEnding | null {
  if (!CLOSURE_EVENTS.has(envelope.event_type)) return null;
  const automatic = envelope.payload["auto_confirmed"];
  if (automatic === false) return "citizen_confirmed";
  if (automatic === true) return "auto_unconfirmed";
  return null;
}
