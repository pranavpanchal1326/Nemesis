"""Recording which category a person says a report belongs to.

**This does not move the report.** Severity, deadline, department and any work
order already raised were all decided from the category the classifier chose.
Changing it underneath them would leave a case whose parts disagree, and
re-deciding them is a workflow of its own. ADR-0094 says so, and the API's
answer says so to whoever calls it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.control_plane import taxonomy
from nemesis.db.models.complaint import Complaint
from nemesis.events.store import AppendedEvent, EventStore
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.trust.errors import ReviewNotFoundError, ReviewValidationError

log = get_logger(__name__)

_COMPLAINT = "complaint"


async def judge_category(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    complaint_id: uuid.UUID,
    category: str,
    rationale: str,
    decided_by: uuid.UUID | None,
    decided_by_label: str,
    correlation_id: str | None = None,
) -> AppendedEvent:
    """Append one ``category_judged`` event. Nothing here commits.

    Agreeing with the classifier is recorded like disagreeing with it. A set
    holding only corrections would measure every model as wrong every time.
    """
    if not rationale.strip():
        raise ReviewValidationError("a category judgement must say why, in words")

    known = await session.scalar(
        select(Complaint.id).where(Complaint.tenant_id == tenant_id, Complaint.id == complaint_id)
    )
    if known is None:
        raise ReviewNotFoundError(f"no report {complaint_id} for this tenant")

    node = await taxonomy.get_node(session, tenant_id=tenant_id, key=category)
    if node is None or not node.is_active or not node.is_selectable:
        raise ReviewValidationError(
            f"{category!r} is not a category a report can be put in for this tenant"
        )

    event = await EventStore(session).append(
        entity_id=complaint_id,
        event_type="category_judged",
        payload={
            "category": category,
            "rationale": rationale.strip(),
            "decided_by": str(decided_by) if decided_by else None,
            "decided_by_label": decided_by_label,
        },
        tenant_id=tenant_id,
        actor_id=decided_by,
        correlation_id=correlation_id,
        occurred_at=datetime.now(tz=UTC),
    )
    projection = await replay_entity(
        session, tenant_id=tenant_id, entity_type=_COMPLAINT, entity_id=complaint_id
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)
    await outbox.enqueue(session, event)
    log.info("category_judged", complaint_id=str(complaint_id), category=category)
    return event


__all__ = ["judge_category"]
