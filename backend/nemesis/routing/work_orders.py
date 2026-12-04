"""Creating the work order a routed incident becomes.

**One work order per cluster, and the cluster is the unit on purpose.** Five
citizens reporting one pothole produce five complaints, one incident and *one*
repair job. ``work_orders.complaint_cluster_id`` is NOT NULL and the event
payload is keyed by cluster for that reason. So the second complaint of an
incident to reach routing must not create a second work order — it must find the
one already there and leave it alone.

**That uniqueness is enforced here rather than by a constraint, and the choice is
worth stating.** A unique index on ``complaint_cluster_id`` would be stronger,
and it is wrong for the domain: §14.3's merge reversal retires a cluster by
superseding it, Phase 15 will reopen closed work, and a contractor re-doing a
failed repair is a second work order against the same incident. A constraint
would make each of those a migration. What the domain actually forbids is *two
open work orders for one cluster at the same time*, which is a predicate over
status, and this module owns it.

**An unrouted complaint produces nothing.** ``RoutingRules`` deliberately has no
fallback department — "a fallback department is where misrouted work goes to be
ignored" — so a complaint no rule matched gets no work order, no event, and a log
line saying so. The triage queue is what surfaces it and an operator fixes it by
adding the rule that was missing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import ComplaintCluster
from nemesis.db.models.organisation import Department
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import WORK_ORDER_TERMINAL_STATUSES, EntityType
from nemesis.observability.logging import get_logger
from nemesis.pipeline.stages import EmittedEvent
from nemesis.sla.compute import SlaPlan

log = get_logger(__name__)

#: Re-exported from `domain.lifecycle`, which is where it lives: `sla.sweep`
#: needs the same set and this module imports `sla.compute`, so owning the
#: constant here closed a real import cycle.
TERMINAL_STATUSES = WORK_ORDER_TERMINAL_STATUSES


@dataclass(frozen=True, slots=True)
class WorkOrderPlan:
    """What routing concluded, before anything is written."""

    #: ``None`` when no rule matched. Nothing is created in that case.
    department_id: uuid.UUID | None
    department_code: str | None
    rule_id: str | None
    #: Set when the cluster already has an open work order, in which case this
    #: routing run is a no-op and the id is carried only for the log.
    existing_id: uuid.UUID | None = None

    @property
    def creates(self) -> bool:
        return self.existing_id is None and self.department_id is not None


async def department_id_for(
    session: AsyncSession, *, tenant_id: uuid.UUID, code: str
) -> uuid.UUID | None:
    """Resolve a rule's ``department_code`` to a row.

    ``None`` when the department does not exist or is inactive. The policy
    service validates codes at draft time, so this can only be reached by a
    department deactivated *after* a rule was approved — which is a real
    sequence and must not route work into a unit that has been stood down.
    """
    return (
        await session.execute(
            select(Department.id).where(
                Department.tenant_id == tenant_id,
                Department.code == code,
                Department.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()


async def open_work_order_for(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_id: uuid.UUID
) -> uuid.UUID | None:
    """The cluster's live work order, if it has one."""
    return (
        await session.execute(
            select(WorkOrder.id)
            .where(
                WorkOrder.tenant_id == tenant_id,
                WorkOrder.complaint_cluster_id == cluster_id,
                WorkOrder.status.notin_(TERMINAL_STATUSES),
            )
            .order_by(WorkOrder.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()


def created_event(
    *,
    work_order_id: uuid.UUID,
    cluster_id: uuid.UUID,
    plan: WorkOrderPlan,
    policy_version: str,
) -> EmittedEvent:
    """``work_order_created``, on the work order's own chain.

    The work order is a new entity, so this is the first event of a new chain
    rather than another event on the complaint's. ``routing_rule_id`` is carried
    because §15.2's whole diagnostic story is being able to ask *which rule sent
    this here* — a misroute with no recorded cause can only be investigated by
    re-running today's ruleset against a complaint whose facts have since
    changed.
    """
    return EmittedEvent(
        entity_type=EntityType.WORK_ORDER,
        entity_id=work_order_id,
        event_type="work_order_created",
        payload={
            "cluster_id": str(cluster_id),
            "department_id": str(plan.department_id) if plan.department_id else None,
            "routing_rule_id": plan.rule_id,
            "policy_version": policy_version,
        },
    )


async def started_at_for(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_id: uuid.UUID
) -> datetime:
    """When §27.2's clock starts for this incident.

    The cluster's **first** report, not the moment the work order opened. A
    citizen's SLA runs from when they told the city; charging the pipeline's own
    latency to the department would be both unfair and a perverse incentive to
    route slowly. It also makes the deadline *stable*: later duplicates joining
    the incident do not move it, which they would if the clock restarted on the
    most recent report.

    Falls back to now only if the cluster row has vanished between routing's own
    read and this one, which the foreign key makes close to impossible — stated
    rather than relied on, because a `None` here would crash the stage after the
    work order had already been decided.
    """
    first = (
        await session.execute(
            select(ComplaintCluster.first_reported).where(
                ComplaintCluster.tenant_id == tenant_id, ComplaintCluster.id == cluster_id
            )
        )
    ).scalar_one_or_none()
    if first is None:  # pragma: no cover - the FK makes this unreachable in practice
        log.warning(
            "sla_cluster_first_report_missing",
            cluster_id=str(cluster_id),
            consequence="the SLA clock was started at the current time instead",
        )
        return datetime.now(tz=UTC)
    return first


def sla_event(*, work_order_id: uuid.UUID, sla_plan: SlaPlan, policy_version: str) -> EmittedEvent:
    """``sla_assigned``, on the work order's own chain.

    A separate event from ``work_order_created`` rather than fields on it,
    because a deadline can legitimately move — a retuned matrix, a redrawn
    calendar, a reassignment to a department that works different hours — and an
    event of its own means each of those appends a new fact. Folding the fields
    into the creation event would make a moved deadline an *edit* of a past
    event, which the chain forbids outright.
    """
    return EmittedEvent(
        entity_type=EntityType.WORK_ORDER,
        entity_id=work_order_id,
        event_type="sla_assigned",
        payload=sla_plan.payload(policy_version=policy_version),
    )


__all__ = [
    "TERMINAL_STATUSES",
    "WorkOrderPlan",
    "created_event",
    "department_id_for",
    "open_work_order_for",
    "sla_event",
    "started_at_for",
]
