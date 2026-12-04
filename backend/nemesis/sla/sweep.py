"""§27.2's escalation sweep — the part that fires without anybody asking.

**The clock is an argument, not a call to ``now()``.** Phase 12's gate clause is
that *escalation fires within one sweep interval of the deadline, clock-controlled*
— and a sweep that read the wall clock internally could only be tested by waiting,
which means either a slow test or a `sleep` that passes on a fast machine and
fails on a loaded one. ``sweep`` takes ``now``; the Beat task passes the real
clock and a test passes whatever instant it wants to stand at.

**One query, and that is why the two instants are stored.**
``work_orders.sla_escalate_at`` and ``sla_escalated_at`` exist so this is a single
indexed scan over rows that are actually due, rather than a calendar walk per work
order on every tick. The partial index
``ix_work_orders_sla_escalation_due`` is built for exactly this predicate.

**Nothing here repairs or reassigns anything.** The sweep appends an event, sets
the flag that makes itself idempotent, and increments a counter. Who gets woken
and what they do about it is §27.3's alert routing and a human's decision — the
same division ``pipeline.integrity`` states for the chain sweep: a background job
that acts on its own findings is one whose findings nobody reviews.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import WORK_ORDER_TERMINAL_STATUSES
from nemesis.events.catalog import ESCALATION_KINDS
from nemesis.events.store import EventStore
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope

log = get_logger(__name__)

#: Most work orders a single sweep will escalate. A cap rather than an unbounded
#: scan: the first sweep after a deployment that was down for a day could
#: otherwise append tens of thousands of events in one transaction, and the
#: escalations that did not fit are still due on the next tick a minute later.
SWEEP_BATCH_SIZE: int = 500

BREACHED, APPROACHING = ESCALATION_KINDS[1], ESCALATION_KINDS[0]


@dataclass(frozen=True, slots=True)
class Escalation:
    """One work order that needed escalating, and which kind it was."""

    work_order_id: uuid.UUID
    tenant_id: uuid.UUID
    kind: str
    deadline: datetime
    #: How late the escalation is: the gap between the instant that became due
    #: and the sweep that noticed. **This is the gate clause's measurement** —
    #: "within one sweep interval" is a claim about this number, so it is
    #: computed and returned rather than inferred from two timestamps later.
    lateness_seconds: float
    policy_version: str | None


@dataclass(frozen=True, slots=True)
class SweepResult:
    scanned: int = 0
    escalated: tuple[Escalation, ...] = field(default_factory=tuple)

    @property
    def breached(self) -> int:
        return sum(1 for item in self.escalated if item.kind == BREACHED)

    @property
    def approaching(self) -> int:
        return sum(1 for item in self.escalated if item.kind == APPROACHING)

    @property
    def worst_lateness_seconds(self) -> float:
        return max((item.lateness_seconds for item in self.escalated), default=0.0)


async def due(
    session: AsyncSession, *, now: datetime, limit: int = SWEEP_BATCH_SIZE
) -> list[WorkOrder]:
    """Work orders whose warning or deadline has passed and which have not been
    escalated yet.

    Deliberately *not* tenant-scoped: this is a platform sweep across every
    tenant, the same shape ``pipeline.integrity.sweep_chains`` has. Each
    escalation is then written inside that work order's own tenant scope, which
    is what keeps the event and the projection correctly attributed.

    Ordered by the deadline so the most overdue work is escalated first when the
    cap binds — a sweep that escalated an arbitrary page would leave the oldest
    breach un-alerted for as long as the backlog lasted.
    """
    # tenant-scope-exempt: §27.2's sweep is a platform job across every tenant,
    # the same shape `pipeline.integrity.sweep_chains` has. Each row carries its
    # own `tenant_id`, and every write below happens inside that row's tenant
    # scope — so the escalation event and the projection are correctly
    # attributed even though the scan that found them is not scoped.
    # A platform sweep across every tenant, the same shape
    # `pipeline.integrity.sweep_chains` has. Each row carries its own tenant_id
    # and every write below happens inside that row's own tenant scope, so the
    # escalation event and the projection stay correctly attributed even though
    # the scan that found them is not scoped.
    rows = await session.execute(
        # tenant-scope-exempt: platform-wide sweep; writes are per-row scoped.
        select(WorkOrder)
        .where(
            WorkOrder.status.notin_(WORK_ORDER_TERMINAL_STATUSES),
            WorkOrder.sla_escalated_at.is_(None),
            or_(
                WorkOrder.sla_deadline <= now,
                WorkOrder.sla_escalate_at <= now,
            ),
        )
        .order_by(WorkOrder.sla_deadline)
        .limit(limit)
        .execution_options(nemesis_tenant_scope_exempt=True)
    )
    return list(rows.scalars().all())


def _classify(order: WorkOrder, *, now: datetime) -> tuple[str, datetime, float]:
    """Which escalation this is, the instant it is about, and how late we are.

    A breach wins over a warning when both are due: by the time a sweep sees a
    work order whose deadline has passed, telling anybody that the deadline is
    *approaching* would be worse than saying nothing.
    """
    deadline = order.sla_deadline
    warning = order.sla_escalate_at
    if deadline is not None and deadline <= now:
        return BREACHED, deadline, (now - deadline).total_seconds()
    # `due` guarantees one of the two is set and past, so this branch has a
    # warning instant; the assertion documents that rather than trusting it.
    assert warning is not None
    return APPROACHING, deadline or warning, (now - warning).total_seconds()


async def sweep(
    session: AsyncSession, *, now: datetime, limit: int = SWEEP_BATCH_SIZE
) -> SweepResult:
    """Escalate every work order that is due, once each."""
    if now.tzinfo is None:
        raise ValueError(
            "sweep needs a timezone-aware `now`; a naive instant here would be "
            "compared against timestamptz columns in the worker's locale and would "
            "escalate everything or nothing depending on the container's zone"
        )

    orders = await due(session, now=now, limit=limit)
    escalated: list[Escalation] = []

    for order in orders:
        kind, deadline, lateness = _classify(order, now=now)
        with tenant_scope(order.tenant_id):
            event = await EventStore(session).append(
                entity_id=order.id,
                event_type="sla_escalated",
                payload={
                    "kind": kind,
                    "deadline": deadline.isoformat(),
                    "observed_at": now.isoformat(),
                    "policy_version": order.sla_policy_version,
                },
                tenant_id=order.tenant_id,
                occurred_at=now,
                # Keyed on the work order and the kind, so a warning and a later
                # breach are both allowed to fire while a redelivered sweep of
                # either is a no-op. Keying on the work order alone would let the
                # warning suppress the breach, which is the one escalation
                # somebody is actually waiting for.
                idempotency_key=f"sla:escalated:{order.id}:{kind}",
            )
            projection = await replay_entity(
                session,
                tenant_id=order.tenant_id,
                entity_type="work_order",
                entity_id=order.id,
            )
            await write_projection(session, tenant_id=order.tenant_id, result=projection)
            await outbox.enqueue(session, event)

        metrics.sla_escalations_total.labels(kind=kind).inc()
        metrics.sla_escalation_lateness_seconds.observe(max(lateness, 0.0))
        escalated.append(
            Escalation(
                work_order_id=order.id,
                tenant_id=order.tenant_id,
                kind=kind,
                deadline=deadline,
                lateness_seconds=lateness,
                policy_version=order.sla_policy_version,
            )
        )
        log.info(
            "sla_escalated",
            work_order_id=str(order.id),
            tenant_id=str(order.tenant_id),
            kind=kind,
            deadline=deadline.isoformat(),
            observed_at=now.isoformat(),
            lateness_seconds=round(lateness, 3),
            policy_version=order.sla_policy_version,
            runbook="docs/runbooks/sla-escalation.md",
        )

    return SweepResult(scanned=len(orders), escalated=tuple(escalated))


__all__ = [
    "APPROACHING",
    "BREACHED",
    "SWEEP_BATCH_SIZE",
    "Escalation",
    "SweepResult",
    "due",
    "sweep",
]
