"""§15 department workflow — what happens to a work order after routing opens it.

**Read in this order.** This file is a reading order, not an API surface: the
modules import each other and a reader who starts in the middle will see the
state machine enforced in four places and conclude it is enforced nowhere.

``errors``
    What can go wrong, as types the API maps once. ``IllegalTransitionError``
    is the interesting one: it carries the statuses an action *would* have been
    legal from, so a refusal can say what would have worked.
``transitions``
    The state machine, executed. Every move is an appended event; the status
    column is written by ``projections.writer`` from the replayed log and by
    nothing else. The table itself is ``domain.lifecycle.WORK_ORDER_TRANSITIONS``
    — below this package, because ``events.catalog`` validates against it and
    ``projections.handlers`` applies it, and neither may import an application
    package.
``assignment``
    §15.3. Ranks contractors on workload and rating, assigns to staff or to a
    firm, and — the part the Phase 14 gate turns on — computes the selection
    rank itself rather than accepting one from the caller.
``budget``
    §15.4/§17.2. Prices lines against the tenant's effective rate card. The rate
    never comes from the request.
``milestones``
    §15.5. Evidence per stage, and the **simulated** fund release. The honesty
    label is in the event type's name: ``fund_release_simulated``.
``queue``
    §15.1. The triage queue, sorted by SLA then severity, scoped by a condition
    the caller supplies — plus ``list_unrouted``, which is the only surface in
    the product where a missing routing rule becomes visible.
``distribution``
    The §15.3/§17 favouritism surface: shares, concentration, and how often the
    top-ranked candidate was passed over, read back out of the event log.
``views``
    §15.6 saved views. The one table here that is not event-sourced, with the
    argument in ADR-0073.

**What this package deliberately does not do.** It does not verify that an
"after" photograph shows a repaired road (Phase 15's closure loop), it does not
raise a finding against a contractor (Phase 17, which owns the appeal path
§6.5 requires to ship alongside one), and it does not render a kanban — the
board is Track E's, and the handover says so.
"""

from __future__ import annotations
