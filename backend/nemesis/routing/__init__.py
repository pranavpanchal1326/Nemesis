"""§15.2 routing — which department owns an incident, and the job it opens.

**What this package is.** It turns a scored complaint into a work order against
its *cluster*, using the tenant's approved routing rules. The deciding is Phase
6's: ``RoutingRule.condition`` is compiled by ``policy.expressions`` at
document-validation time, so an unparseable or misspelled condition cannot be
saved, let alone approved, and ``evaluate_routing`` cannot raise. This package
supplies the facts, resolves the destination to a real department, and enforces
the one rule the documents cannot express: one live work order per incident.

**The split across modules mirrors what can go wrong.** ``facts`` reads state and
runs two queries, and can be wrong about the *inputs* — most interestingly the
zone, which is resolved by geometry here for the first time. ``work_orders``
knows the uniqueness predicate and the event shape. ``stage`` knows the pipeline
and, mostly, when not to act: four of its five outcomes create nothing, and
telling them apart is the whole diagnostic story of §15.2.
"""

from __future__ import annotations

from nemesis.routing.facts import RoutingInputs, gather
from nemesis.routing.stage import routing_stage
from nemesis.routing.work_orders import (
    TERMINAL_STATUSES,
    WorkOrderPlan,
    created_event,
    department_id_for,
    open_work_order_for,
)

__all__ = [
    "TERMINAL_STATUSES",
    "RoutingInputs",
    "WorkOrderPlan",
    "created_event",
    "department_id_for",
    "gather",
    "open_work_order_for",
    "routing_stage",
]
