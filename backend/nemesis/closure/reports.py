"""Appending a closure to the *reports* behind it — one chain each.

**Why this is its own module rather than a function in ``verification``.** Two
callers need it and they sit on opposite sides of a dependency edge:
``closure.verification`` and ``closure.confirmation`` are above
``workflow.transitions``, and ``workflow.transitions`` itself has to record a
department's own ``close`` or ``reopen`` on every report in the cluster. A
function living in ``closure.verification`` would therefore have
``workflow.transitions`` importing a module that imports it back. This module
imports only infrastructure — the event store, the projection layer, the
outbox — so it is a leaf for both.

That edge is not an accident of layout. It is the shape of the domain: *every*
route to a closed job has to tell the citizens who reported it, and there is
more than one route (a citizen confirmed, nobody answered, a department closed
it, a dispute reopened it). One shared appender means a new route cannot forget.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import Complaint
from nemesis.domain.lifecycle import EntityType
from nemesis.events.store import EventStore
from nemesis.outbox import writer as outbox
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection


async def record_complaint_closure(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    cluster_id: uuid.UUID,
    work_order_id: uuid.UUID,
    outcome: str,
    ssim_score: float | None = None,
    auto_confirmed: bool | None = None,
    actor_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> tuple[uuid.UUID, ...]:
    """Append ``complaint_closure_recorded`` to every report in the cluster.

    **One event per complaint, not one per cluster**, for the reason
    ``events.catalog`` gives at that payload: §9.1 requires an entity's state to
    derive from its own log, and forty citizens who each reported one pothole
    each have a report whose status they will look at.

    Returns the complaint ids it moved, in a stable order, so a caller can say
    how many reports a single closure answered — which is the one number that
    makes the §3.1 argument concrete for a city.
    """
    moment = now or datetime.now(tz=UTC)
    complaint_ids = tuple(
        (
            await session.execute(
                select(Complaint.id)
                .where(Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id)
                .order_by(Complaint.reported_at, Complaint.id)
            )
        )
        .scalars()
        .all()
    )
    store = EventStore(session)
    for complaint_id in complaint_ids:
        payload: dict[str, object] = {
            "work_order_id": str(work_order_id),
            "outcome": outcome,
            "ssim_score": ssim_score,
        }
        if outcome == "confirmed":
            payload["auto_confirmed"] = auto_confirmed
        event = await store.append(
            entity_id=complaint_id,
            event_type="complaint_closure_recorded",
            payload=payload,
            tenant_id=tenant_id,
            actor_id=actor_id,
            correlation_id=correlation_id,
            occurred_at=moment,
        )
        projection = await replay_entity(
            session,
            tenant_id=tenant_id,
            entity_type=EntityType.COMPLAINT.value,
            entity_id=complaint_id,
        )
        await write_projection(session, tenant_id=tenant_id, result=projection)
        await outbox.enqueue(session, event)
    return complaint_ids


__all__ = ["record_complaint_closure"]
