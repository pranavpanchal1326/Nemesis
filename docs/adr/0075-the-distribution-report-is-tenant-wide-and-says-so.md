# ADR-0075 — The distribution report is tenant-wide, and says so

- **Status:** Accepted
- **Date:** 2026-12-04
- **Owner:** BIZ · SEC
- **Blueprint:** §15.3, §17, §E28, §6.5

## Context

Phase 14's second gate clause is *contractor assignment distribution is visible
and auditable, so silent favouritism is detectable*. `workflow.distribution`
answers it: per-firm shares, a Herfindahl-Hirschman index, and — the signal that
separates a thin market from a pattern — how often the server's own top-ranked
candidate was passed over.

Every other work-order read in this phase is scoped to the caller's grant. A
department head sees their department's queue and their department's totals; the
`decisions.visible()` condition is applied as SQL so even the pagination count is
scoped. Applying the same scoping here is the obvious move, and it is the wrong
one.

**A favouritism pattern is not department-shaped.** The firm with 60% of the
roads work and 60% of the water work is the interesting case, and it is invisible
in either department's own cut. Worse, the scoping would make the measure
*flattering by construction*: the smaller the slice, the fewer firms in it, the
more ordinary a high concentration looks.

That leaves the honesty problem. A department head reading a tenant-wide number
on a screen where every other number is theirs will read it as theirs.

## Decision

**The report is tenant-wide for everyone who can read it, and the response says
`scope: "tenant"` out loud.**

- The permission to read it (`work_orders:distribution:read`) is held by
  `department_head` and `analyst` in the shipped role library. It is not a
  platform permission and it never crosses a tenant: the window is one tenant's
  assignment events.
- `DistributionResponse.scope` is a field, not a docstring. §E28's rule is that a
  figure whose scope is not stated is a figure that will be quoted with the wrong
  scope, and the place to state it is the payload — a caption can be cropped out
  of a screenshot, a JSON field travels with the number into whatever
  spreadsheet it ends up in.
- The value is constant today. It becomes meaningful when Phase 23's warehouse
  adds the per-department cut, at which point the same field distinguishes the
  two reports, and no consumer has to be told the old numbers meant something
  else.
- `scripts/gate_phase14.py` asserts the field is present and that the report
  catches a seeded pattern — three jobs dispatched to the deliberately
  second-ranked firm come back as `passed_over_fraction == 1.0` with the
  concentration warning raised. `test_workflow_distribution.py` carries the
  negative control: always choosing the top-ranked firm reports `0.0`.

**No accusation is made, and that is §6.5.** The report is a measurement with its
inputs attached. Phase 17 owns `anomaly_flagged`, the contractor's view of their
own record, and the appeal path, which has to ship in the same phase as any
finding against them.

## Alternatives considered

**Scope it to the caller's grant like every other read.** Rejected on the
construction argument above: it makes the most important case — one firm
concentrated across departments — unobservable, and it biases every remaining
number towards "normal". A control that is scoped to the thing it is controlling
is not a control.

**Restrict it to `tenant_admin` so the scope question never arises.** Rejected.
The person who makes the dispatch decisions is the department head, and an
oversight surface only the administrator can see is oversight that happens
quarterly instead of weekly. §15.3's own framing is that the distribution should
be visible *to the people whose behaviour it describes* — which is also the
condition under which it changes anything. The separation that matters is
elsewhere and is enforced: `tenant_admin` holds no `assign` permission, so "who
chose this firm" always has an answer that is not "the administrator".

**Report only the HHI, so no firm is individually named.** Rejected. The named
shares are the actionable part, the firms are commercial entities bidding for
public money rather than private individuals, and an index with no breakdown is a
number nobody can act on or dispute.

**Default the window to all history.** Rejected. A tenant two years in would
report a concentration that averaged away the last quarter, which is the quarter
somebody is asking about. The window is an explicit, validated parameter and the
`since` boundary is in the response.

## Consequences

**Easy.** One query, one read of the log, no per-caller scoping to get wrong. The
answer is the same for every reader, which makes it quotable in a meeting without
"whose screen was this from".

**Hard.** A department head sees other departments' contractor volumes. That is a
real widening of what a department-scoped grant reveals, it is deliberate, and it
is why the field exists: the report is labelled as tenant-wide rather than
presented as if it were theirs. A tenant that cannot accept this needs the
per-department cut, which is Phase 23 and is in `docs/BACKLOG.md`.

**Committed to.** `scope` is now part of a released API response, so the
per-department cut must arrive as a different value of this field rather than as
a differently-shaped endpoint.

## Revisit when

- Phase 23 lands the per-department cut. `scope` gains `"department"`, and the
  default for a department-scoped reader becomes a product decision rather than
  this ADR's.
- Phase 17 ships `anomaly_flagged` and the appeal path. The threshold moves from
  "a warning on a report somebody opens" to "a flag that reaches a contractor",
  and the fairness requirements on it change accordingly.
