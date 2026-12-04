"""The Beat and worker bindings for §21 — the sweep and the notification chain.

Two tasks, and the split between them is §21.1's requirement rather than a
convenience:

``nemesis.closure.sweep_confirmations``
    §21.2's "no response" branch. A clock and a session, the same shape
    ``sla.tasks`` has: the sweep takes ``now`` as an argument so it can be
    tested at an arbitrary instant, and this is the one place the real clock is
    read.

``nemesis.closure.deliver_notification``
    One hop-chain for one notification. **This is the decoupling**: the closure
    path writes a ``citizen_notifications`` row inside its own transaction and
    enqueues this task; nothing in the request awaits a transport. A task that
    fails has not blocked a work order, and a task that is redelivered is a
    no-op because ``notifications.deliver`` is idempotent on a delivered row.

On the ``io`` queue, like the other scheduled work: neither holds model weights
and neither must compete with the ``safety`` queue for a worker slot.

**Why the sweep resolves a policy per tenant through the live resolver and the
delivery task does not take a channel list.** The sweep's question is "what is
this tenant's window and does it auto-confirm", which is current policy. The
delivery task re-reads the chain from the tenant's policy at the moment it
runs, for the same reason: a tenant that removed a dead push hop this morning
should not have it attempted by a task enqueued last night. Both go through
``RESOLVER``, whose 30-second per-process cache is the only latency either
inherits.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from nemesis.closure import confirmation, notifications
from nemesis.db.session import session_scope
from nemesis.observability.logging import get_logger
from nemesis.policy.documents import ClosurePolicy
from nemesis.policy.resolver import RESOLVER
from nemesis.tenancy.context import tenant_scope
from nemesis.worker.celery_app import QUEUE_IO, celery_app
from nemesis.worker.loop import run_async

logger = get_logger(__name__)


@celery_app.task(name="nemesis.closure.sweep_confirmations", queue=QUEUE_IO, bind=False)
def sweep_confirmations(limit: int = confirmation.SWEEP_BATCH_SIZE) -> dict[str, Any]:
    """Auto-confirm every §21.2 window that expired unanswered."""
    return run_async(_sweep(limit))


async def _sweep(limit: int) -> dict[str, Any]:
    now = datetime.now(tz=UTC)
    async with session_scope() as session:

        async def policy_for(tenant_id: uuid.UUID) -> ClosurePolicy:
            # Inside the row's own tenant scope: the resolver's query is
            # tenant-scoped like every other read, and the sweep's scan
            # deliberately is not. See `confirmation.due`.
            with tenant_scope(tenant_id):
                resolved = await RESOLVER.closure_policy(session, tenant_id=tenant_id)
            return resolved.body

        result = await confirmation.sweep(session, now=now, policy_for=policy_for, limit=limit)
        pending = await _pending_notification_ids(session)

    # Enqueued after the transaction commits, not inside it: a task that ran
    # before its row was visible would find nothing, and Celery gives no
    # transactional guarantee. This is the same reasoning the outbox relay
    # exists for, applied to a notification instead of an event.
    for tenant_id, notification_id in pending:
        deliver_notification.delay(str(tenant_id), str(notification_id))

    if result.auto_confirmed:
        logger.info(
            "closure_sweep_completed",
            scanned=result.scanned,
            auto_confirmed=result.closed,
            notifications_enqueued=len(pending),
            swept_at=now.isoformat(),
            note="auto-confirmed closures are unconfirmed closures; §44 requires "
            "them to stay distinguishable everywhere they surface",
        )
    return {
        "scanned": result.scanned,
        "auto_confirmed": result.closed,
        "notifications_enqueued": len(pending),
        "swept_at": now.isoformat(),
    }


@celery_app.task(
    name="nemesis.closure.deliver_notification",
    queue=QUEUE_IO,
    bind=False,
    # No autoretry. §21.1's chain already ends at a hop that cannot fail, so a
    # task that returns has delivered the message to the only place that was
    # ever guaranteed; retrying would re-push a question the citizen can
    # already read. A genuine infrastructure failure before the chain runs is
    # covered by the row staying `pending`, which the next sweep picks up.
)
def deliver_notification(tenant_id: str, notification_id: str) -> dict[str, Any]:
    """Run §21.1's fallback chain for one notification."""
    return run_async(_deliver(uuid.UUID(tenant_id), uuid.UUID(notification_id)))


async def _deliver(tenant_id: uuid.UUID, notification_id: uuid.UUID) -> dict[str, Any]:
    async with session_scope() as session:
        # `tenant_scope` is a synchronous context manager — it sets a context
        # variable — so it cannot be chained into the `async with` above.
        with tenant_scope(tenant_id):
            policy = (await RESOLVER.closure_policy(session, tenant_id=tenant_id)).body
            result = await notifications.deliver(
                session,
                tenant_id=tenant_id,
                notification_id=notification_id,
                channels=policy.notification_channels,
            )
    return {
        "notification_id": str(result.notification_id),
        "state": result.state,
        "delivered_channel": result.delivered_channel,
        "hops": len(result.attempts),
    }


async def _pending_notification_ids(session: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Every notification row still waiting for the chain, across tenants.

    Deliberately not tenant-scoped, the same shape ``confirmation.due`` has and
    for the same reason: this is a platform sweep, each row carries its own
    tenant id, and the delivery task re-enters that row's tenant scope before
    it reads a policy or writes anything.

    **It picks up notifications the closure path enqueued too, not only the
    sweep's own.** A request handler cannot enqueue a Celery task safely —
    there is no transactional guarantee that the row it points at will commit —
    so the handler writes the row and this is what notices. The consequence is
    stated honestly: delivery latency for a citizen's confirmation request is
    up to one Beat interval, which for a 48-hour window is immaterial, and the
    in-app row is readable immediately regardless.
    """
    from sqlalchemy import select

    from nemesis.db.models.closure import CitizenNotification
    from nemesis.domain.lifecycle import NotificationState

    rows = await session.execute(
        # tenant-scope-exempt: platform-wide sweep; the delivery task scopes
        # itself per row.
        select(CitizenNotification.tenant_id, CitizenNotification.id)
        .where(CitizenNotification.state == NotificationState.PENDING.value)
        .order_by(CitizenNotification.created_at)
        .limit(confirmation.SWEEP_BATCH_SIZE)
        .execution_options(nemesis_tenant_scope_exempt=True)
    )
    return [(tenant_id, notification_id) for tenant_id, notification_id in rows.all()]


__all__ = ["deliver_notification", "sweep_confirmations"]
