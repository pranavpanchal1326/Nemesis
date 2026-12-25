"""The Celery half: one task per investigation, and the sweep that finds the rest.

**One investigation at a time across the deployment.** Ollama answers one
request at a time, and ``worker-io`` has four slots it shares with the safety
queue. Without the lock, a burst of unclear duplicates would fill all four with
tasks waiting on the same GPU, and a danger signal would wait behind them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import redis.asyncio as redis
from celery import Task
from sqlalchemy import String, cast, exists, or_, select

from nemesis.agent.service import COMPLAINT, CONCLUDED, FLAG, INVOKED, investigate_item
from nemesis.config import get_settings
from nemesis.db.models.event import Event
from nemesis.db.models.trust import ReviewQueueItem
from nemesis.db.session import session_scope
from nemesis.flags import get_flags
from nemesis.observability.logging import get_logger, set_correlation_id
from nemesis.trust.review import ReviewReason
from nemesis.worker.celery_app import QUEUE_IO, celery_app
from nemesis.worker.loop import run_async

log = get_logger(__name__)

TASK_INVESTIGATE: Final = "nemesis.agent.investigate"
_LOCK_KEY: Final = "nemesis:agent:running"
_BUSY_RETRY_SECONDS: Final = 20
_BUSY_RETRIES: Final = 6
#: Give the task dedup enqueued a head start before the sweep looks.
_SWEEP_AFTER: Final = timedelta(minutes=2)
#: Older items have been waiting long enough that a person has them.
_SWEEP_WITHIN: Final = timedelta(hours=24)
_SWEEP_LIMIT: Final = 10


@celery_app.task(name=TASK_INVESTIGATE, bind=True, queue=QUEUE_IO)
def investigate(
    self: Task, tenant_id: str, review_item_id: str, correlation_id: str | None = None
) -> dict[str, Any]:
    """Investigate one review item, or wait for the one that is running."""
    set_correlation_id(correlation_id)
    outcome = run_async(_investigate(tenant_id, review_item_id, correlation_id))
    if outcome is None:
        if int(self.request.retries or 0) >= _BUSY_RETRIES:
            # Not lost: the sweep picks it up.
            return {"review_item_id": review_item_id, "outcome": "busy"}
        raise self.retry(countdown=_BUSY_RETRY_SECONDS, max_retries=_BUSY_RETRIES)
    return {"review_item_id": review_item_id, "outcome": outcome}


async def _investigate(
    tenant_id: str, review_item_id: str, correlation_id: str | None
) -> str | None:
    settings = get_settings()
    client = redis.from_url(settings.redis_url, decode_responses=True)
    lock = client.lock(_LOCK_KEY, timeout=settings.agent.run_budget_seconds + 30, blocking=False)
    try:
        if not await lock.acquire():
            return None
        try:
            return await investigate_item(
                tenant_id=uuid.UUID(tenant_id),
                item_id=uuid.UUID(review_item_id),
                correlation_id=correlation_id,
            )
        finally:
            if await lock.owned():
                await lock.release()
    finally:
        await client.aclose()  # type: ignore[attr-defined]


@celery_app.task(name="nemesis.agent.sweep", queue=QUEUE_IO, bind=False)
def sweep(limit: int = _SWEEP_LIMIT) -> dict[str, Any]:
    """Enqueue unclear duplicates whose investigation never finished."""
    return run_async(_sweep(limit))


async def _sweep(limit: int) -> dict[str, Any]:
    now = datetime.now(tz=UTC)
    event_for_item = (
        Event.tenant_id == ReviewQueueItem.tenant_id,
        Event.entity_type == COMPLAINT,
        Event.entity_id == ReviewQueueItem.complaint_id,
        Event.payload["review_item_id"].astext == cast(ReviewQueueItem.id, String),
    )
    unfinished = (
        ReviewQueueItem.status == "open",
        ReviewQueueItem.reason == ReviewReason.AMBIGUOUS_DEDUP.value,
        ReviewQueueItem.created_at <= now - _SWEEP_AFTER,
        ReviewQueueItem.created_at >= now - _SWEEP_WITHIN,
        ~exists().where(*event_for_item, Event.event_type == CONCLUDED),
    )
    async with session_scope() as session:
        # Each row carries its own tenant, and the task re-enters that tenant's
        # scope before it reads a report or writes anything.
        # tenant-scope-exempt: a platform sweep.
        waiting = await session.scalars(
            select(ReviewQueueItem.tenant_id)
            .where(*unfinished)
            .distinct()
            .execution_options(nemesis_tenant_scope_exempt=True)
        )
        # Decided before the limit applies. The agent is off by default, and the
        # items of tenants without it would otherwise fill every sweep.
        flags = get_flags()
        switched_on = [t for t in waiting if await flags.is_enabled(FLAG, tenant_id=str(t))]
        # tenant-scope-exempt: the same platform sweep, second half.
        rows = (
            await session.execute(
                select(ReviewQueueItem.tenant_id, ReviewQueueItem.id)
                .where(
                    *unfinished,
                    or_(
                        ReviewQueueItem.tenant_id.in_(switched_on),
                        # Begun before the agent was turned off: still to be closed.
                        exists().where(*event_for_item, Event.event_type == INVOKED),
                    ),
                )
                .order_by(ReviewQueueItem.created_at.desc())
                .limit(limit)
                .execution_options(nemesis_tenant_scope_exempt=True)
            )
        ).all()
    for tenant_id, item_id in rows:
        investigate.delay(str(tenant_id), str(item_id))
    if rows:
        log.info("agent_sweep_enqueued", count=len(rows))
    return {"enqueued": len(rows)}
