/**
 * Pins driven by real events — F10, §E27, execution-plan Law 3.
 *
 * > **Law 3 — no scene before the event that drives it.** A merge that cannot
 * > be fired by a real `cluster_match_found` fails its gate.
 *
 * This module is that law, as a reducer. `applyEnvelope()` takes the state of
 * the clay and one envelope off the M3 bus and returns the next state. Nothing
 * here can be triggered by a button, because nothing here has a parameter a
 * button could supply.
 *
 * ---
 *
 * **What the stream can actually drive today, and what it cannot.**
 *
 * `realtime/envelope.py` is default-deny: an event type with no declared public
 * shape publishes an *empty* payload, and that is a deliberate privacy property
 * rather than a gap to work around (ADR-0016). Only the types in
 * `REALTIME_SHAPED_EVENT_TYPES` carry one. Read against §E27's traceability
 * table, that gives the map exactly this:
 *
 * | Event | What arrives | What the clay does |
 * |---|---|---|
 * | `cluster_created` | a centroid coarsened to ~110 m | a pin, with the Settle motion |
 * | `cluster_match_found` | confidence, report count, distance | **the merge** |
 * | `severity_scored` | a 0–10 score, on the *complaint's* id | glazes that entity, if it is one we hold |
 * | `safety_trigger_fired` | the detection source | the bloom, and only ever this |
 * | `work_order_created` | the cluster it is a repair of | nothing — it remembers whose job it is |
 * | `citizen_confirmed` | whether it was auto-confirmed | the closure: one of two, below |
 *
 * **A closure has two endings and they are drawn apart (§44, G18).** A reporter
 * who says the repair is real fires the resolved glaze — §E9.4's ✓. A window
 * that ran out does not: the pin keeps the glaze its severity gave it, because
 * nothing about the place was agreed, and the list beside the map says in words
 * that nobody answered.
 *
 * **A closure also names a job, not a pin.** `citizen_confirmed` is published
 * against a *work order* and a pin is a *cluster*, so it reaches the map only
 * through `work_order_created`, the one shaped payload that joins the two. The
 * same closure arrives again on each report's chain as
 * `complaint_closure_recorded` (ADR-0081), for a figure that follows one
 * report; the map already has it from the job and draws nothing for that copy.
 *
 * **What the map does not draw: an abuse flag.** `abuse_pattern_flagged` once
 * restated a pin to `flagged`, and that branch could never run. The event names
 * a *report*, its payload on this stream is empty, and the pins here are
 * places, so the lookup always missed. It is left out on purpose rather than
 * wired up, for three reasons, any one of which would do:
 *
 * · Nothing on the stream joins a report to its place, and the field that
 *   would — `complaint_clustered`'s `cluster_id` — is the
 *   `merged_complaint_ids` ADR-0016 refused to publish.
 * · The backend does not let the flag change a report's status (ADR-0033:
 *   abuse detection flags and cannot block). A pin that changed would say
 *   something the record does not.
 * · A flag on a public place is a statement about everyone who reported there,
 *   and ADR-0039 lets a flag on screen only with its disclaimer and its appeal
 *   path, which a pin has no room for. §E27 gives this event to the console —
 *   *fluorescent hatch + disclaimer* — and not to the map.
 *
 * So the type falls through to `default` like any unshaped one: a hint to
 * refetch, not a picture.
 *
 * **And here is the honest gap, stated rather than papered over.** A pin on
 * this map is a *cluster*; a severity score is published against a *complaint*.
 * Those are different entity ids, and no shaped payload carries a cluster's
 * severity. So a cluster pin created by the stream stays **unglazed** until the
 * read path confirms it — which is `reconcile.ts` doing exactly what §E14.3
 * says it is for: *"the socket is a hint, so everything it touches is
 * provisional until refetched"*.
 *
 * The alternative — glazing a cluster with the severity of whichever complaint
 * scored most recently — would put a colour on the map that means nothing, and
 * a colour on this map means a severity band. §E3.3: a confidently wrong screen
 * is worse than an honest empty one. So the pin arrives as bare clay, which is
 * a true statement about what is known, and this paragraph is in the source
 * next to the branch that would otherwise be tempting to write.
 *
 * The backend-side fix is one shaper — a cluster severity on
 * `cluster_created` / `cluster_match_found` — and it is recorded as such rather
 * than worked around here.
 */

import { LENS } from "@/design/generated/tokens";
import { closureEnding } from "@/lib/realtime/closure";
import type { RealtimeEnvelope } from "@/lib/realtime/envelope";
import { EVENT_SCORE_SCALE } from "@/lib/severity";
import { order, type ClayEntity, type PinState } from "./entities";
import type { GeoPoint } from "./projection";

export interface LiveClay {
  /** Keyed by entity id. Seeded from the read path, then amended by events. */
  readonly entities: ReadonlyMap<string, ClayEntity>;
  /** Work order id → the pin it is a repair of. How a closure, which names a
   *  job, finds the place it closed. */
  readonly jobs: ReadonlyMap<string, string>;
  /**
   * The step the bloom stops at, or `null`.
   *
   * §E7.3: selective bloom is *"reserved exclusively for
   * `safety_trigger_fired`"*, and §E3.4 audits that as a usage grep. It is a
   * scene-level fact rather than a per-pin one because the fail-safe firing is
   * a fact about the system, and because the report it fired on is very often
   * one this map is not showing.
   */
  readonly bloomUntilStep: number | null;
  /** The last envelope the clay actually acted on, for the E2E gate to read. */
  readonly lastAppliedEvent: string | null;
}

export function seedLive(entities: readonly ClayEntity[]): LiveClay {
  return {
    entities: new Map(entities.map((entity) => [entity.id, entity])),
    jobs: new Map(),
    bloomUntilStep: null,
    lastAppliedEvent: null,
  };
}

/** Ordered for both renderers. The peer list and the instance buffer read this
 *  one array, which is the whole of §E22's "synchronised". */
export function liveEntities(state: LiveClay): readonly ClayEntity[] {
  return order([...state.entities.values()]);
}

export function applyEnvelope(state: LiveClay, envelope: RealtimeEnvelope, step: number): LiveClay {
  switch (envelope.event_type) {
    case "cluster_created":
      return withEntity(state, envelope, createCluster(state, envelope, step));

    case "cluster_match_found":
      return withEntity(
        state,
        envelope,
        restate(state, envelope.entity_id, "merging", reportCount(envelope)),
      );

    case "cluster_merge_reverted":
      // §E27: "the merge running backward; rings re-separate". At M8 the clay
      // owns only the state change; M9's Act 6 owns the animation that plays
      // it in reverse. Recording it now means that act has something real to
      // hang on when it lands, rather than a button.
      return withEntity(state, envelope, restate(state, envelope.entity_id, "resting", null));

    case "severity_scored":
      return withEntity(state, envelope, glaze(state, envelope));

    case "work_order_created":
      return openJob(state, envelope);

    case "citizen_confirmed":
      return withEntity(state, envelope, closeJob(state, envelope));

    case "safety_trigger_fired":
      return {
        ...state,
        bloomUntilStep: step + BLOOM_HOLD_STEPS,
        lastAppliedEvent: envelope.event_type,
      };

    default:
      // Every other type is a signal to refetch, not a picture. `reconcile.ts`
      // already owns that, and duplicating it here would give the map a second,
      // slightly different idea of what is true. `abuse_pattern_flagged` and
      // `complaint_closure_recorded` land here on purpose: see the module note.
      return state;
  }
}

/** Two seconds on the 12 fps clock, from `lens.bloom.holdSteps` — long
 *  enough to be seen, short enough that the deterministic fail-safe does not
 *  become ambient lighting. */
export const BLOOM_HOLD_STEPS = LENS.bloom.holdSteps;

export function bloomActive(state: LiveClay, step: number): boolean {
  return state.bloomUntilStep !== null && step < state.bloomUntilStep;
}

// --------------------------------------------------------------------------

function withEntity(
  state: LiveClay,
  envelope: RealtimeEnvelope,
  entity: ClayEntity | null,
): LiveClay {
  if (entity === null) return state;
  const entities = new Map(state.entities);
  entities.set(entity.id, entity);
  return { ...state, entities, lastAppliedEvent: envelope.event_type };
}

function createCluster(
  state: LiveClay,
  envelope: RealtimeEnvelope,
  step: number,
): ClayEntity | null {
  const point = centroid(envelope);
  if (point === null) return null;

  const existing = state.entities.get(envelope.entity_id);
  return {
    id: envelope.entity_id,
    kind: "cluster",
    // The stream publishes no name for a cluster, and inventing one — "Cluster
    // 4f2a" — would put a system identifier where a place name goes. The peer
    // list renders the coarse coordinate instead, which is what is actually
    // known about it.
    label: `${point.lat.toFixed(3)}, ${point.lng.toFixed(3)}`,
    point,
    // See the module docstring: no shaped payload carries a cluster's severity,
    // so a pin the stream created is bare clay until the read path says
    // otherwise.
    severityScore: existing?.severityScore ?? null,
    state: "settling",
    reports: { kind: "known", value: reportCount(envelope) ?? 1 },
    arrivedAtStep: step,
    href: null,
  };
}

function restate(
  state: LiveClay,
  id: string,
  next: PinState,
  reports: number | null,
): ClayEntity | null {
  const existing = state.entities.get(id);
  // An event about something this map is not showing is not an error and is
  // not a reason to invent a pin: the stream is tenant-wide and a ward view is
  // a filter on it.
  if (existing === undefined) return null;
  return {
    ...existing,
    state: next,
    reports: reports === null ? existing.reports : { kind: "known", value: reports },
  };
}

/**
 * Remember which pin a job is a repair of, and draw nothing.
 *
 * A job on an incident this map is not holding is dropped rather than kept for
 * later. Routing runs after clustering, so the `cluster_created` that would
 * have made its pin has already been and gone.
 */
function openJob(state: LiveClay, envelope: RealtimeEnvelope): LiveClay {
  const cluster = envelope.payload["cluster_id"];
  if (typeof cluster !== "string" || !state.entities.has(cluster)) return state;
  return { ...state, jobs: new Map(state.jobs).set(envelope.entity_id, cluster) };
}

/** The pin a closed job belongs to, in the state its ending leaves it in —
 *  `null` for a job on no pin here, and for an ending the envelope did not
 *  state. */
function closeJob(state: LiveClay, envelope: RealtimeEnvelope): ClayEntity | null {
  const pin = state.jobs.get(envelope.entity_id);
  const ending = closureEnding(envelope);
  if (pin === undefined || ending === null) return null;
  return restate(state, pin, ending === "citizen_confirmed" ? "resolved" : ending, null);
}

function glaze(state: LiveClay, envelope: RealtimeEnvelope): ClayEntity | null {
  const score = number(envelope.payload["new_severity"]);
  const existing = state.entities.get(envelope.entity_id);
  if (score === null || existing === undefined) return null;
  // `new_severity` is 0–10 on the wire (`events/catalog.py`) and everything
  // downstream of here is 0–100. The factor lives in `lib/severity.ts`, which
  // is the only place in the frontend allowed to know it.
  return { ...existing, severityScore: score * EVENT_SCORE_SCALE };
}

function centroid(envelope: RealtimeEnvelope): GeoPoint | null {
  const raw = envelope.payload["cluster_centroid"];
  if (typeof raw !== "object" || raw === null) return null;
  const record = raw as Record<string, unknown>;
  const lat = number(record["lat"]);
  const lng = number(record["lng"]);
  return lat === null || lng === null ? null : { lat, lng };
}

function reportCount(envelope: RealtimeEnvelope): number | null {
  return number(envelope.payload["report_count"]);
}

function number(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}
