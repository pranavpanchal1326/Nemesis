"""§15.1's triage queue — what a department has to do, in the order it matters.

**Sorted by SLA, then severity, and the order of those two is a decision.** A
queue sorted by severity alone works on the worst thing in the city until it is
finished, which is how a hundred medium-severity jobs quietly breach while
nobody is wrong. Sorted by deadline alone, a gas leak with a long calendar
budget sits behind a pothole that is nearly late. So: anything already breached
first, then by deadline, then by severity inside the same deadline. A caller can
ask for severity-first explicitly — a supervisor triaging the morning's new work
genuinely wants that view — and the sort is named in the response so a screenshot
of a queue can be explained.

**Scoping arrives as a SQL condition, not as a post-filter.** The Phase 13 gate
clause is that one department's officer cannot read another's rows *including
pagination counts*, and a count is computed before any row is seen. So the
caller passes the condition from ``identity.resources`` and it is applied to the
page and the count alike. ``trust.review.list_items`` made the same choice for
the same reason.

**The unrouted list is part of this surface, not an afterthought.**
``RoutingRules`` has no fallback department — "a fallback department is where
misrouted work goes to be ignored" — so a complaint that matched no rule has no
work order and appears on no board. ``list_unrouted`` is what makes that visible,
and it is the reason a missing routing rule is a thing an operator notices in a
morning rather than in a quarterly review.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import ColumnElement, Select, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.organisation import Department
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import WORK_ORDER_TERMINAL_STATUSES, ComplaintStatus
from nemesis.workflow.errors import WorkflowValidationError

#: Sort orders this queue offers. Two, deliberately: every additional sort is a
#: claim that some other order is the right way to work a queue, and a saved
#: view already covers "my department, newest first" by filtering.
SORT_SLA: Final = "sla"
SORT_SEVERITY: Final = "severity"
SORTS: Final[tuple[str, ...]] = (SORT_SLA, SORT_SEVERITY)

DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 200


@dataclass(frozen=True, slots=True)
class QueueRow:
    """One card on the board, with everything the badge needs.

    ``severity`` and ``report_count`` come from the *cluster*, not from a
    complaint: the work order is against the incident, and a card showing one
    reporter's severity for an incident five people reported would understate it
    by exactly the thing dedup exists to measure.
    """

    work_order_id: uuid.UUID
    cluster_id: uuid.UUID
    status: str
    department_id: uuid.UUID | None
    department_code: str | None
    assigned_to_type: str | None
    assigned_to_id: uuid.UUID | None
    category: str | None
    ward: str | None
    severity: float | None
    report_count: int
    first_reported: datetime
    sla_deadline: datetime | None
    sla_response_deadline: datetime | None
    sla_escalate_at: datetime | None
    sla_escalated_at: datetime | None
    budgeted_cost: str | None
    actual_cost: str | None
    fund_released: bool
    milestone_stage: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class UnroutedRow:
    """A scored complaint that no approved rule matched. See the module docstring."""

    complaint_id: uuid.UUID
    category: str | None
    ward: str | None
    severity_score: float | None
    cluster_id: uuid.UUID | None
    reported_at: datetime


def _earliest_complaint_lateral(tenant_id: uuid.UUID) -> Select[tuple[str | None, str | None]]:
    """The incident's category and ward, from its first report.

    A lateral rather than a ``GROUP BY``: the queue wants two columns from *one
    particular row* of a one-to-many, and the alternatives are an aggregate that
    can mix a category from one report with a ward from another, or a second
    round trip per card.

    The **earliest** report, so the answer does not move when a duplicate joins
    the cluster. A card whose category changed because somebody else reported
    the same pothole is a card an officer stops trusting.
    """
    return (
        select(Complaint.category.label("category"), Complaint.ward.label("ward"))
        .where(
            Complaint.tenant_id == tenant_id,
            Complaint.cluster_id == WorkOrder.complaint_cluster_id,
        )
        .order_by(Complaint.reported_at)
        .limit(1)
    )


async def list_queue(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    status: str | None = None,
    open_only: bool = True,
    department_id: uuid.UUID | None = None,
    assigned_to_id: uuid.UUID | None = None,
    unassigned_only: bool = False,
    overdue_only: bool = False,
    sort: str = SORT_SLA,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    now: datetime | None = None,
    condition: ColumnElement[bool] | None = None,
) -> tuple[tuple[QueueRow, ...], int]:
    """A page of the queue, and the total under the same restrictions."""
    if sort not in SORTS:
        raise WorkflowValidationError(f"sort must be one of {', '.join(SORTS)}, not {sort!r}")
    if not 1 <= limit <= MAX_LIMIT:
        raise WorkflowValidationError(f"limit must be between 1 and {MAX_LIMIT}, not {limit}")
    if offset < 0:
        raise WorkflowValidationError(f"offset must not be negative, not {offset}")
    if overdue_only and now is None:
        raise WorkflowValidationError(
            "overdue_only needs the current time passed in. This function takes its clock "
            "as an argument so the queue is testable without waiting — the same reason "
            "sla.sweep does."
        )

    earliest = _earliest_complaint_lateral(tenant_id).lateral("earliest")
    # **The tenant predicate is repeated on every joined table, not only on the
    # driving one.** ``tenancy.guard`` requires it per table and is right to:
    # a join whose only tenant predicate is on ``work_orders`` is correct today
    # because the foreign keys happen to point within the tenant, and becomes a
    # cross-tenant read the first time a row is repointed or a table gains a
    # second path into it. Found by the guard in testing, which is the whole
    # argument for having it.
    filters: list[ColumnElement[bool]] = [WorkOrder.tenant_id == tenant_id]
    if status is not None:
        filters.append(WorkOrder.status == status)
    elif open_only:
        filters.append(WorkOrder.status.notin_(WORK_ORDER_TERMINAL_STATUSES))
    if department_id is not None:
        filters.append(WorkOrder.department_id == department_id)
    if assigned_to_id is not None:
        filters.append(WorkOrder.assigned_to_id == assigned_to_id)
    if unassigned_only:
        filters.append(WorkOrder.assigned_to_id.is_(None))
    if overdue_only and now is not None:
        filters.append(WorkOrder.sla_deadline.is_not(None))
        filters.append(WorkOrder.sla_deadline < now)
    if condition is not None:
        filters.append(condition)

    total = (
        await session.execute(
            select(func.count())
            .select_from(WorkOrder)
            .join(
                ComplaintCluster,
                (ComplaintCluster.id == WorkOrder.complaint_cluster_id)
                & (ComplaintCluster.tenant_id == tenant_id),
            )
            .where(*filters)
        )
    ).scalar_one()

    statement = (
        select(
            WorkOrder,
            Department.code,
            ComplaintCluster.current_severity,
            ComplaintCluster.report_count,
            ComplaintCluster.first_reported,
            earliest.c.category,
            earliest.c.ward,
        )
        .join(
            ComplaintCluster,
            (ComplaintCluster.id == WorkOrder.complaint_cluster_id)
            & (ComplaintCluster.tenant_id == tenant_id),
        )
        .outerjoin(
            Department,
            (Department.id == WorkOrder.department_id) & (Department.tenant_id == tenant_id),
        )
        .outerjoin(earliest, true())
        .where(*filters)
        .limit(limit)
        .offset(offset)
    )
    statement = statement.order_by(*_order_by(sort, now=now))

    rows = (await session.execute(statement)).all()
    return (
        tuple(
            QueueRow(
                work_order_id=order.id,
                cluster_id=order.complaint_cluster_id,
                status=order.status,
                department_id=order.department_id,
                department_code=code,
                assigned_to_type=order.assigned_to_type,
                assigned_to_id=order.assigned_to_id,
                category=category,
                ward=ward,
                severity=severity,
                report_count=report_count,
                first_reported=first_reported,
                sla_deadline=order.sla_deadline,
                sla_response_deadline=order.sla_response_deadline,
                sla_escalate_at=order.sla_escalate_at,
                sla_escalated_at=order.sla_escalated_at,
                # Money leaves this layer as an exact decimal *string*. A float
                # in a JSON response is the same defect the NUMERIC columns
                # exist to avoid, one layer out.
                budgeted_cost=str(order.budgeted_cost) if order.budgeted_cost is not None else None,
                actual_cost=str(order.actual_cost) if order.actual_cost is not None else None,
                fund_released=order.fund_released,
                milestone_stage=order.milestone_stage,
                created_at=order.created_at,
                updated_at=order.updated_at,
            )
            for order, code, severity, report_count, first_reported, category, ward in rows
        ),
        total,
    )


def _order_by(sort: str, *, now: datetime | None) -> tuple[ColumnElement[Any], ...]:
    """The ``ORDER BY`` for one sort. See the module docstring on the ordering.

    ``NULLS LAST`` on both keys, and it is load-bearing in opposite directions:
    a job with no deadline must not sort ahead of a breached one, and an
    unscored incident must not sort ahead of a severe one. Postgres defaults
    nulls *last* for ``ASC`` and *first* for ``DESC``, so the severity key needs
    it stated and the deadline key would be right by accident — which is not a
    reason to leave it unstated.
    """
    severity = ComplaintCluster.current_severity.desc().nullslast()
    deadline = WorkOrder.sla_deadline.asc().nullslast()
    if sort == SORT_SEVERITY:
        return (severity, deadline, WorkOrder.created_at.asc())
    breached = (
        (WorkOrder.sla_deadline < now).desc().nullslast()
        if now is not None
        else WorkOrder.sla_escalated_at.is_not(None).desc()
    )
    return (breached, deadline, severity, WorkOrder.created_at.asc())


async def list_unrouted(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    condition: ColumnElement[bool] | None = None,
) -> tuple[tuple[UnroutedRow, ...], int]:
    """Scored complaints that never became work.

    ``status == 'scored'`` is the whole test, and it is exact rather than
    approximate: the routing stage halts without appending an event when no rule
    matches, so the complaint keeps the status severity scoring gave it. A
    complaint that *was* routed carries ``routed`` or something later.

    Ordered by severity descending then by age, because the question an operator
    is answering here is "what am I failing to dispatch", and the worst of it
    first is the only useful answer.
    """
    if not 1 <= limit <= MAX_LIMIT:
        raise WorkflowValidationError(f"limit must be between 1 and {MAX_LIMIT}, not {limit}")
    if offset < 0:
        raise WorkflowValidationError(f"offset must not be negative, not {offset}")

    filters: list[ColumnElement[bool]] = [
        Complaint.tenant_id == tenant_id,
        Complaint.status == ComplaintStatus.SCORED.value,
    ]
    if condition is not None:
        filters.append(condition)

    total = (
        await session.execute(select(func.count()).select_from(Complaint).where(*filters))
    ).scalar_one()
    rows = (
        await session.execute(
            select(
                Complaint.id,
                Complaint.category,
                Complaint.ward,
                Complaint.severity_score,
                Complaint.cluster_id,
                Complaint.reported_at,
            )
            .where(*filters)
            .order_by(Complaint.severity_score.desc().nullslast(), Complaint.reported_at.asc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return (
        tuple(
            UnroutedRow(
                complaint_id=complaint_id,
                category=category,
                ward=ward,
                severity_score=severity,
                cluster_id=cluster_id,
                reported_at=reported_at,
            )
            for complaint_id, category, ward, severity, cluster_id, reported_at in rows
        ),
        total,
    )


__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "SORTS",
    "SORT_SEVERITY",
    "SORT_SLA",
    "QueueRow",
    "UnroutedRow",
    "list_queue",
    "list_unrouted",
]
