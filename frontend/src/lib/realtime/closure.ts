import type { RealtimeEnvelope } from "./envelope";

/**
 * Who closed it, read off the stream — §21.2, §44, ADR-0078, G18.
 *
 * **One event type, two opposite facts.** The backend appends
 * `citizen_confirmed` when a reporter says the repair is real, and appends the
 * same type when the confirmation window runs out and nobody has said anything.
 * Both close the job. Only the first is a person agreeing, and `auto_confirmed`
 * is the only thing on the envelope that says which one happened.
 *
 * It is read here, once, because two surfaces draw this event — the map
 * (`clay/live.ts`) and the figure (`ink/live-ink.ts`) — and both of them used to
 * take silence for agreement. The names are the API's own, from
 * `ClosureRecord.confirmation_kind`, so the map, the figure and the closure
 * console call one fact by one name.
 */
export type ClosureEnding = "citizen_confirmed" | "auto_unconfirmed";

/**
 * The ending this envelope records, or `null` where it does not record one.
 *
 * A flag that is missing, or is not a boolean, is `null` too. ADR-0016 is
 * default-deny, so a field can legitimately stop arriving, and an ending nobody
 * stated is neither a yes nor a silence. A surface handed `null` draws nothing.
 */
export function closureEnding(envelope: RealtimeEnvelope): ClosureEnding | null {
  if (envelope.event_type !== "citizen_confirmed") return null;
  const automatic = envelope.payload["auto_confirmed"];
  if (automatic === false) return "citizen_confirmed";
  if (automatic === true) return "auto_unconfirmed";
  return null;
}
