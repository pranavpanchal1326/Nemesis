# ADR-0072 — A released event schema is widened by a version, not an edit

- **Status:** Accepted
- **Date:** 2026-12-04
- **Owner:** DATA · PROD
- **Blueprint:** §9.1, §9.2, §15.3

## Context

`work_order_assigned` was written in Phase 12, when the only way a work order got
assigned was through routing, and routing always ran after the SLA stage. Its
payload therefore declared `sla_deadline: str` — required.

Phase 14 gives a department head a dispatch screen, and a department head can
dispatch a job that has no deadline: an incident whose severity fell below every
tier in the SLA matrix, or one in a tenant that has not activated a matrix at
all. The field had to become nullable.

The one-character version of that change is to edit the model. The schema lock
(`events/schema_lock.json`) fingerprints every registered `(type@version)`
precisely so that one-character version fails CI, and the question this ADR
settles is whether that rule should have an "obviously compatible" exemption —
because this particular change genuinely is compatible in one direction: every
v1 payload already satisfies the widened model.

## Decision

**`work_order_assigned` v2, with an identity upcaster, and no exemption for
compatible-looking edits.**

- `WorkOrderAssignedV1` stays registered, exactly as written, and is marked as
  no longer produced. Nothing writes it; the replay path still reads it.
- `WorkOrderAssignedV2` declares `sla_deadline: str | None = None`.
- `_assignment_v1_to_v2` copies the payload unchanged. The registry requires an
  upcaster for every version above 1 and this one is the identity function,
  which is the point: **an upcaster that may be omitted when it is obvious is an
  upcaster somebody omits when it is not.** The function is three lines and a
  docstring saying so, and the next widening of this event inherits a working
  upcaster chain rather than having to invent one.
- Upcasting happens **on read**, in the registry, never as a migration over the
  `events` table. The stored bytes of a v1 event are never rewritten, because
  rewriting them would break the hash chain that makes the row evidence.

## Alternatives considered

**Edit v1's model and relax the schema lock.** Rejected, and this is the decision
the ADR exists for. The lock's value is that it is unconditional: a reviewer
seeing a lock diff knows an event's meaning changed, with no judgement call about
whether it changed *enough*. An exemption for widenings also only reads one way —
a producer on the new code emits `null` into a payload that a consumer on the old
code validated as required, and the failure surfaces in the consumer, at
deployment-skew time, as a validation error about a field nobody touched.

**Keep the field required and write a sentinel** — the epoch, or a far-future
date. Rejected outright. A work order with no deadline and a work order due in
1970 are different facts, and the SLA countdown on the triage card would render
the second one as a job overdue by fifty-six years. §9.2's own rule is that an
absent value is absent; this is the same argument the severity breakdown's
`missing_components` makes.

**A separate `work_order_dispatched` event for the manual path.** Rejected on
ADR-0071's reasoning read backwards: two event types describing one decision, so
"who is this job assigned to" would need a union of two shapes, and the §15.3
distribution report — which reads assignment history out of the log — would have
to know about both or silently under-count one.

## Consequences

**Easy.** Every v1 event in every deployment still reads, with no migration and
no backfill. The frontend's generated union gained a nullable field, which TypeScript
made visible at the one call site that formatted the deadline.

**Hard.** The catalog now carries two classes for one event, and will carry three
the next time this field moves. That is the cost of versioned schemas and it is
paid per change, forever; the mitigation is that a superseded version is a
read-only artefact — nobody has to keep it correct, only keep it.

**Committed to.** The precedent is now explicit: **no edit to a released event
payload, however compatible it looks.** The deferred-events list and
`schema_lock.json` enforce it mechanically, and `test_phase14_wiring.py` asserts
the new types are registered against the right entity and off the deferred list.

## Revisit when

- A version bump is needed for a field that no event has ever carried a value
  for, in a type nothing has yet consumed. There is an argument that an event
  type which has never left a single phase's own code is not "released" — but it
  needs the deployment facts to back it, not a reviewer's guess, so it would be a
  rule about deployment state rather than an exemption for small diffs.
- The upcaster chain on any one type reaches three or four hops. At that point
  reading an old event runs several transformations, and a periodic *snapshot*
  of the projection becomes cheaper than replaying through the chain — which is
  a Phase 23 concern, and `event_snapshots` already exists for it.
