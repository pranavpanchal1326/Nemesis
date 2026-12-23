import { describe, expect, it } from "vitest";

import type { RealtimeEnvelope } from "../src/lib/realtime/envelope.ts";
import { EVENT_SCORE_SCALE, levelFor } from "../src/lib/severity.ts";
import { rampIndexOf } from "../src/clay/clay-tsl.ts";
import { entityDigest, levelOf, type ClayEntity } from "../src/clay/entities.ts";
import {
  applyEnvelope,
  BLOOM_HOLD_STEPS,
  bloomActive,
  liveEntities,
  seedLive,
  type LiveClay,
} from "../src/clay/live.ts";
import { pinInstances } from "../src/clay/pins.ts";
import { createProjection } from "../src/clay/projection.ts";

/**
 * Law 3, in the one place it can be asserted without a browser.
 *
 * > **A scene that can only be fired by a button fails the gate.**
 *
 * The browser half of that — a pin appearing on a canvas because the backend
 * published an event — is in `tests/clay.spec.ts`. This is the half that says
 * *what an event means*, and it is where the honest gaps in that mapping are
 * pinned down so they cannot quietly close themselves later.
 */

const PUNE = { lat: 18.5204, lng: 73.8567 };

function envelope(
  eventType: RealtimeEnvelope["event_type"],
  entityId: string,
  payload: Record<string, unknown> = {},
): RealtimeEnvelope {
  return {
    event_type: eventType,
    entity_type: "complaint_cluster",
    entity_id: entityId,
    sequence: 1,
    timestamp: "2026-08-25T10:00:00Z",
    cursor: 1,
    payload,
  };
}

function existing(id: string, overrides: Partial<ClayEntity> = {}): ClayEntity {
  return {
    id,
    kind: "cluster",
    label: id,
    point: PUNE,
    severityScore: null,
    state: "resting",
    reports: { kind: "known", value: 2 },
    arrivedAtStep: null,
    href: null,
    ...overrides,
  };
}

describe("§E27 — a pin exists because an event said so", () => {
  it("creates a settling pin from `cluster_created`, at the centroid it carried", () => {
    const state = applyEnvelope(
      seedLive([]),
      envelope("cluster_created", "c1", {
        cluster_centroid: { lat: PUNE.lat, lng: PUNE.lng },
        report_count: 3,
      }),
      12,
    );

    const [pin] = liveEntities(state);
    expect(pin?.id).toBe("c1");
    expect(pin?.state).toBe("settling");
    expect(pin?.arrivedAtStep).toBe(12);
    expect(pin?.reports).toEqual({ kind: "known", value: 3 });
    expect(state.lastAppliedEvent).toBe("cluster_created");
  });

  it("**leaves a new cluster unglazed** — the honest gap, held open", () => {
    // A pin is a cluster; a severity is published against a *complaint*. No
    // shaped payload carries a cluster's severity, so glazing it with whichever
    // complaint scored most recently would put a colour on the map that means
    // nothing — and a colour on this map means a severity band.
    //
    // If a backend shaper ever adds cluster severity, this test is the thing
    // that has to be deliberately changed, which is the point of writing it.
    const state = applyEnvelope(
      seedLive([]),
      envelope("cluster_created", "c1", {
        cluster_centroid: PUNE,
        new_severity: 9,
      }),
      0,
    );
    const [pin] = liveEntities(state);
    expect(pin?.severityScore).toBeNull();
    expect(levelOf(pin ?? existing("x"))).toBeNull();
  });

  it("does not invent a pin for a cluster with no centroid", () => {
    const state = applyEnvelope(seedLive([]), envelope("cluster_created", "c1", {}), 0);
    expect(liveEntities(state)).toHaveLength(0);
  });

  it("converts `severity_scored` from the wire's 0–10 to the product's 0–100", () => {
    // The factor lives in `lib/severity.ts` and nowhere else. A factor of ten
    // applied in two places is a factor of ten applied wrongly in one of them.
    const state = applyEnvelope(
      seedLive([existing("c1")]),
      envelope("severity_scored", "c1", { new_severity: 8.2 }),
      0,
    );
    const [pin] = liveEntities(state);
    expect(pin?.severityScore).toBeCloseTo(8.2 * EVENT_SCORE_SCALE, 6);
    expect(levelOf(pin ?? existing("x"))).toBe(levelFor(82));
  });

  it("moves a matched cluster into `merging`, because dedup is not deletion", () => {
    const state = applyEnvelope(
      seedLive([existing("c1")]),
      envelope("cluster_match_found", "c1", { report_count: 5 }),
      0,
    );
    const [pin] = liveEntities(state);
    expect(pin?.state).toBe("merging");
    expect(pin?.reports).toEqual({ kind: "known", value: 5 });
  });

  it("records a reverted merge as a state change, ready for the act that plays it", () => {
    const merged = applyEnvelope(
      seedLive([existing("c1")]),
      envelope("cluster_match_found", "c1"),
      0,
    );
    const reverted = applyEnvelope(merged, envelope("cluster_merge_reverted", "c1"), 1);
    expect(liveEntities(reverted)[0]?.state).toBe("resting");
  });

  it("draws nothing for an abuse flag, which names a report and not a place", () => {
    // The wire's own shape: a complaint's chain, a report's id, an empty
    // payload. The case this replaces addressed the flag to the cluster, passed,
    // and hid that no flag could ever reach a pin. `clay/live.ts` says why the
    // map now leaves it to the console, which §E27 gives it to.
    const before = seedLive([existing("c1", { severityScore: 90 })]);
    const flag: RealtimeEnvelope = {
      ...envelope("abuse_pattern_flagged", "9e1d7c2b-3a4f-4b6e-8d05-6f2a1c9b8e70"),
      entity_type: "complaint",
    };
    expect(applyEnvelope(before, flag, 0)).toBe(before);
    // Nor, addressed to a pin, which the wire never does: there is no branch
    // for it at all.
    expect(applyEnvelope(before, envelope("abuse_pattern_flagged", "c1"), 0)).toBe(before);
  });

  it("ignores an event about something this map is not showing", () => {
    // The stream is tenant-wide and a ward view is a filter on it. Not an
    // error, and not a reason to invent a pin.
    const state = applyEnvelope(seedLive([]), envelope("severity_scored", "ghost", {}), 0);
    expect(liveEntities(state)).toHaveLength(0);
    expect(state.lastAppliedEvent).toBeNull();
  });

  it("treats an unshaped event as a signal to refetch, not as a picture", () => {
    const before = seedLive([existing("c1")]);
    expect(applyEnvelope(before, envelope("complaint_submitted", "c1"), 0)).toBe(before);
  });
});

/**
 * The two endings of §21.2's loop, in the shape the wire sends them.
 *
 * `citizen_confirmed` belongs to a **work order**, so its `entity_id` is a job
 * and never a pin. These cases therefore open the job first, as routing does.
 * The case they replace addressed the closure to the cluster itself, passed,
 * and hid the fact that no closure could reach a pin at all.
 */
describe("§44 — a closure nobody answered is not one a citizen agreed to (G18)", () => {
  const JOB = "w1";

  function onJob(
    eventType: RealtimeEnvelope["event_type"],
    payload: Record<string, unknown>,
    job = JOB,
  ): RealtimeEnvelope {
    return { ...envelope(eventType, job, payload), entity_type: "work_order" };
  }

  /** One incident on the map, and the job the department opened for it. */
  function underRepair(overrides: Partial<ClayEntity> = {}): LiveClay {
    return applyEnvelope(
      seedLive([existing("c1", overrides)]),
      onJob("work_order_created", { cluster_id: "c1" }),
      0,
    );
  }

  function closed(before: LiveClay, autoConfirmed: boolean): LiveClay {
    return applyEnvelope(before, onJob("citizen_confirmed", { auto_confirmed: autoConfirmed }), 1);
  }

  function pinOf(state: LiveClay): ClayEntity {
    const [pin] = liveEntities(state);
    if (pin === undefined) throw new Error("the map lost its pin");
    return pin;
  }

  it("fires the resolved glaze on a citizen's yes, whatever the report was scored", () => {
    const state = closed(underRepair({ severityScore: 95 }), false);
    expect(pinOf(state).state).toBe("resolved");
    expect(levelOf(pinOf(state))).toBe("resolved");
    expect(state.lastAppliedEvent).toBe("citizen_confirmed");
  });

  it("**never fires it for a window that ran out**, and says which ending it was", () => {
    const state = closed(underRepair({ severityScore: 95 }), true);
    expect(pinOf(state).state).toBe("auto_unconfirmed");
    // What the report was scored is still true of it. "Resolved" never was.
    expect(levelOf(pinOf(state))).toBe(levelFor(95));
    expect(state.lastAppliedEvent).toBe("citizen_confirmed");
  });

  it("does not glaze an unscored pin because a timer ran out", () => {
    // The common case: no shaped payload carries a cluster's severity, so a pin
    // the stream created is bare clay when its job closes.
    expect(levelOf(pinOf(closed(underRepair(), true)))).toBeNull();
    expect(levelOf(pinOf(closed(underRepair(), false)))).toBe("resolved");
  });

  it("hands the scene two different pins, and the list two different digests", () => {
    const projection = createProjection(PUNE);
    const glazeOf = (state: LiveClay) =>
      pinInstances(liveEntities(state), projection, 1)[0]?.severityIndex;

    const before = underRepair({ severityScore: 95 });
    const agreed = closed(before, false);
    const silent = closed(before, true);

    expect(glazeOf(agreed)).toBe(rampIndexOf("resolved"));
    expect(glazeOf(silent)).toBe(glazeOf(before));
    expect(glazeOf(silent)).not.toBe(glazeOf(agreed));
    expect(entityDigest(liveEntities(silent))).not.toBe(entityDigest(liveEntities(agreed)));
    expect(entityDigest(liveEntities(silent))).not.toBe(entityDigest(liveEntities(before)));
  });

  it("claims neither ending when the flag did not arrive", () => {
    // ADR-0016 is default-deny, so a field can legitimately stop arriving. Not
    // knowing who closed a job is not a reason to say somebody agreed to it,
    // nor a reason to say nobody answered.
    const before = underRepair();
    for (const payload of [{}, { auto_confirmed: null }, { auto_confirmed: "false" }]) {
      expect(applyEnvelope(before, onJob("citizen_confirmed", payload), 1)).toBe(before);
    }
  });

  it("finds the pin through the job, and ignores a job it was never told about", () => {
    const before = underRepair();
    const stranger = onJob("citizen_confirmed", { auto_confirmed: false }, "w2");
    expect(applyEnvelope(before, stranger, 1)).toBe(before);
  });

  it("does not remember a job on an incident this map is not showing", () => {
    // The stream is tenant-wide and a ward view is a filter on it.
    const before = seedLive([existing("c1")]);
    for (const payload of [{ cluster_id: "elsewhere" }, {}, { cluster_id: null }]) {
      expect(applyEnvelope(before, onJob("work_order_created", payload), 0)).toBe(before);
    }
  });

  it("changes nothing on the map when a job is opened", () => {
    // The link is bookkeeping. A pin that moved because a department was
    // assigned would be a picture of something nobody asked the map to show.
    const before = seedLive([existing("c1", { severityScore: 40 })]);
    const state = applyEnvelope(before, onJob("work_order_created", { cluster_id: "c1" }), 0);
    expect(liveEntities(state)).toEqual(liveEntities(before));
    expect(state.lastAppliedEvent).toBeNull();
  });
});

describe("§E7.3 — the bloom fires for one event and holds for a stated window", () => {
  it("is off until the fail-safe fires", () => {
    const state = seedLive([existing("c1")]);
    expect(state.bloomUntilStep).toBeNull();
    expect(bloomActive(state, 0)).toBe(false);
  });

  it("fires on `safety_trigger_fired` and stops on its own", () => {
    const fired = applyEnvelope(seedLive([]), envelope("safety_trigger_fired", "s1"), 100);
    expect(fired.bloomUntilStep).toBe(100 + BLOOM_HOLD_STEPS);
    expect(bloomActive(fired, 100)).toBe(true);
    expect(bloomActive(fired, 100 + BLOOM_HOLD_STEPS - 1)).toBe(true);
    expect(bloomActive(fired, 100 + BLOOM_HOLD_STEPS)).toBe(false);
  });

  it("is a fact about the system, not about a pin", () => {
    // The report a fail-safe fired on is very often one this map is not
    // showing, so the bloom is scene-level and touches no entity.
    const fired = applyEnvelope(
      seedLive([existing("c1")]),
      envelope("safety_trigger_fired", "somewhere-else"),
      0,
    );
    expect(liveEntities(fired)[0]).toEqual(existing("c1"));
  });

  it("is the only event that can start it", () => {
    // §E3.4 audits this as a usage grep; this is the same claim, from the data
    // side. Every other shaped event must leave the bloom exactly as it was.
    const others = [
      "cluster_created",
      "cluster_match_found",
      "cluster_merge_reverted",
      "severity_scored",
      "work_order_created",
      "citizen_confirmed",
      "abuse_pattern_flagged",
      "complaint_submitted",
    ];
    for (const eventType of others) {
      const state = applyEnvelope(
        seedLive([existing("c1")]),
        envelope(eventType, "c1", { cluster_centroid: PUNE, new_severity: 5 }),
        0,
      );
      expect(state.bloomUntilStep, `${eventType} must not bloom`).toBeNull();
    }
  });
});
