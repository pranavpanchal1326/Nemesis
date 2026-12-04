# ADR-0073 — A saved view is not event-sourced

- **Status:** Accepted
- **Date:** 2026-12-04
- **Owner:** DESIGN · SEC
- **Blueprint:** §15.6, §9.1, §26.2

## Context

This system's strongest rule is §9.1: a state change and its event are one
transaction, projections are a cache of the log, and nothing is authoritative
except the chain. Thirteen phases have added exactly nothing that escaped it, and
`db/models/__init__.py` registers tenancy *from the schema* precisely so that an
exemption cannot be taken quietly.

§15.6 asks for saved triage-queue views: an officer names a filter set — "my
ward, overdue first" — and gets it back tomorrow. `work_order_saved_views` is the
first table in the domain that is not a projection of anything, and the rule
deserves an explicit decision rather than an omission.

The pull towards event-sourcing it is real. A shared view is configuration a
department relies on, and "who changed the shared view and when" is a question
somebody will eventually ask.

## Decision

**`work_order_saved_views` is a plain mutable table. Saving, renaming and
deleting a view append no event.**

- The table carries `tenant_id` and is tenant-scoped like every other, so the
  exemption is from the *log*, not from isolation.
- `is_shared` requires a `department_id` — a CHECK constraint, not a validation —
  because a view shared with a whole tenant is one person's bookmark promoted to
  unowned configuration, and there would be nobody to ask about it.
- `workflow.views` validates every filter key against `ALLOWED_FILTERS`, which is
  a projection of `queue.list_queue`'s signature. A bookmark that silently
  filters nothing is the failure mode worth spending a constraint on; its
  *history* is not.
- `test_workflow_views.py` asserts the no-event half directly: saving and
  removing a view leaves the tenant's event count unchanged. The absence is a
  test, not a convention.

**The reason is §26.2, not convenience.** A filter set is personal data about one
named officer's attention — which wards they watch, which contractor they keep an
eye on, what they look at first on a Monday. On the hash chain that becomes a
permanent, unerasable behavioural record, immune to the erasure path by
construction, in exchange for audit value nobody has asked for. The minimisation
rule and the append-only rule point in opposite directions here, and
minimisation wins because the data has no evidentiary purpose at all.

## Alternatives considered

**Event-source it like everything else.** Rejected on the privacy cost above. The
secondary cost is that it would make the rule *weaker* rather than stronger: once
UI preferences are on the chain, the chain stops being "the facts about this
city" and becomes "everything that ever happened in the product", and the next
thing nobody can justify appending gets appended by precedent.

**Event-source shared views only, leave private ones mutable.** Tempting, and
rejected for Phase 14. It is the shape that would survive a real audit
requirement, but it means two storage models behind one feature, a migration
path between them when a private view is shared, and a chain whose work-order
stream is interleaved with configuration changes. It is listed under *revisit
when* rather than argued away: if a tenant ever disputes who changed a shared
view, this is the answer.

**Keep them in browser storage and store nothing.** Rejected. A view that does
not survive a new laptop or follow an officer to the field app is not the feature
§15.6 describes, and a shared departmental view is impossible by construction.

**An `updated_by` column as a cheap middle ground.** Rejected for the same reason
as the full version, at lower value: it records the last writer and destroys the
previous one, so it answers no audit question while still storing a fact about a
person indefinitely. The `owner_id` the table already carries is the minimum that
makes ownership checks possible, and that is where the line sits.

## Consequences

**Easy.** A view is an `UPDATE` and a `DELETE`, not a replay. An officer deleting
a bookmark really deletes it, which is the behaviour they expect and the one
§26.2 requires. The erasure path has nothing special to do for this table beyond
deleting rows.

**Hard.** There is no record of who changed a shared view. A department whose
shared view quietly narrows will find out by noticing the queue looks short, and
the only recourse is to fix it. That is stated in `docs/BACKLOG.md` as a known
limit rather than left to be discovered.

**Committed to.** This is the one domain table that is not a projection, and it
is now the precedent for "personal UI state is not history". The next feature
that wants a preference stored cites this ADR; the next feature that wants a
*decision* stored does not get to.

## Revisit when

- A tenant disputes the contents of a shared view, or an auditor asks who
  changed one. The answer then is the split model rejected above — shared views
  event-sourced, private ones not — and it is a migration plus one event type.
- A view becomes something a *policy* references (a shared view that drives an
  escalation rule, say). At that point it is configuration with consequences, it
  belongs in the Phase 6 document lifecycle, and this table is the wrong home for
  it entirely.
