# ADR-0071 — One transition event, not one per action

- **Status:** Accepted
- **Date:** 2026-12-04
- **Owner:** DESIGN · PROD
- **Blueprint:** §15.1, §9.1, §E27

## Context

§15.1 gives a work order eight statuses and seven moves between them: `start`,
`submit_for_verification`, `verify`, `return_for_rework`, `close`, `dispute`,
`reopen`. Phase 14's exit gate names the invariant that governs all of them —
*every workflow transition is an event; no status is directly editable* — so each
move has to land on the hash chain before the `work_orders.status` column means
anything.

That leaves one modelling question, and it is not a small one in an event-sourced
system, because an event type is the most expensive thing in this codebase to
change: a registered schema, a fingerprint in `events/schema_lock.json`, a
projector arm, an upcaster path for every later version, a row in the §E27 audit
vocabulary, a generated TypeScript union, and a console binding. A type is
forever in a way a column is not.

The two candidate shapes were a type per action (`work_order_started`,
`work_order_returned_for_rework`, …) and a single `work_order_transitioned`
carrying the action as a validated field.

## Decision

**One `work_order_transitioned` event, with `action`, `from_status` and
`to_status` in the payload.**

- `workflow.transitions` is the only module that appends it. It checks the move
  against `domain.lifecycle.WORK_ORDER_TRANSITIONS` *before* appending, so an
  illegal move produces a 409 and **no event at all** — a refusal is not history.
- `from_status` is read from the projection and written into the payload, which
  makes the chain self-describing: replaying a work order's events yields an
  unbroken `to_status → from_status` sequence with no need to consult the table
  the events produce.
- The status column is written by `projections/writer.py` from the replayed log,
  and `scripts/check_work_order_status.py` fails the build if any other module
  assigns it or names it in an `UPDATE`. The event is not merely the preferred
  path; it is the only one that passes CI.

**`assign` is the deliberate exception and is refused here.**
`work_order_assigned` already existed when Phase 12 routed the first work order,
already carries the §15.3 ranking inputs, and is already bound by the console's
evidence trail. `workflow.assignment` owns it; `transitions` answers an `assign`
action with a 422 naming `/assignment` rather than appending a second,
differently-shaped description of one decision.

## Alternatives considered

**One event type per action.** Rejected. Seven types, each carrying the same
three fields, each with its own schema fingerprint and upcaster path. The action
is *data about* the transition, not a different kind of fact: nothing reads
`work_order_started` that would not also read `work_order_returned_for_rework`,
because every consumer wants "the status changed, here is how". The visible cost
is seven places for the state machine to drift from itself; the invisible one is
that the next phase to add a move — Phase 15's closure loop, Phase 19's appeal —
pays the whole type-registration cost again to say one more verb.

**A generic `work_order_updated` carrying a field diff.** Rejected, and it is the
worse end of the same axis. A diff event makes every reader reconstruct the state
machine for itself, and it makes `status` look like one editable field among
many, which is precisely the reading the gate clause exists to forbid.

**Keeping the status column authoritative and emitting the event afterwards.**
Rejected. It is two writes that can disagree, and the one that survives a crash
is the wrong one. §9.1's rule is that the state change and the event are the same
transaction, which this shape gets for free because the state change *is* the
projection of the event.

## Consequences

**Easy.** Adding a move is a row in `WORK_ORDER_TRANSITIONS` and a member on
`WorkOrderAction` — no migration, no new event type, no upcaster. The console's
evidence trail renders every move with one component. The audit surface answers
"what happened to this job" with a single `event_type` filter.

**Hard.** A consumer that cares about exactly one move has to filter on a payload
field rather than subscribe to a type, which matters for the §E27 webhook
subscriptions: a tenant wanting notification on `close` and nothing else
subscribes to `work_order_transitioned` and filters. That is a real ergonomic
cost and it is paid by the few, not the many.

**Committed to.** `action` is a validated enum in the payload, which means the
legal vocabulary is now part of a *released event schema*. Renaming a move is a
version bump with an upcaster, exactly as `work_order_assigned` needed in
ADR-0072 — so the names in `WorkOrderAction` were chosen as domain verbs an
officer would use, not as implementation labels.

## Revisit when

- A move needs fields the others do not have. One optional field on a shared
  payload is fine; three would mean the types really had diverged, and the right
  answer then is a new type for that move rather than a payload with mutually
  exclusive halves.
- §E27 subscriptions grow filtering by payload field in the product itself. If
  tenants are writing filter expressions to get the notification they want, the
  type-per-action shape has become the cheaper one for them, whatever it costs
  us.
