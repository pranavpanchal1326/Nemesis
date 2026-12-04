"""§21.1's notification fallback chain, on a worker that cannot block a closure.

**The requirement is one sentence and it is the whole design**: "decoupled from
the main pipeline via a Celery-based notification worker so a notification
failure never blocks a work order from being created". So:

* ``enqueue`` writes a ``citizen_notifications`` row in the caller's
  transaction and returns. It makes no network call, touches no transport, and
  cannot raise for a transport reason. A closure that commits has its
  notification recorded as ``pending``; a closure that rolls back has no row.
* ``deliver`` runs the chain. It is called by a Celery task
  (``worker.loop``'s ``closure.deliver_notifications``) and, in tests and the
  gate, directly. Every hop's result is appended to ``attempts``; the first hop
  that accepts ends the chain.
* **Nothing in the closure path ever awaits delivery.** Not even the in-app
  hop, which cannot fail — because "cannot fail" is a property of today's
  implementation and the requirement is about the shape, not about the odds.

**The chain ends at a row, which is why it cannot lose a message.** §21.1's last
hop is "in-app log fallback (always available on next visit)", and the
``citizen_notifications`` row *is* that fallback: it exists from ``enqueue``, so
a citizen's next visit reads the message whether or not any transport worked.
The in-app hop is therefore not a delivery, it is the acknowledgement that the
row was always there — which is why ``_deliver_in_app`` does nothing but succeed
and why that is not a lie.

**Push and SMS, honestly.** Neither is implemented, and this module does not
pretend otherwise:

* *SMS* is marked ROADMAP in the blueprint itself (§21.1). There is no gateway
  and no phone number — this product collects no contact details at all
  (§22.1), so there is nowhere to send one even if a gateway existed.
* *Push* needs a stored Web Push subscription, which is produced by a service
  worker in the browser. That is Track E's, and the handover says the console
  does not yet subscribe to anything.

Both record ``unavailable`` rather than ``failed``, and the distinction is load
bearing: ``failed`` means a transport was tried and refused, which is an
incident; ``unavailable`` means this deployment has no such transport, which is
a roadmap item. A metric that collapsed them would show a permanent 100% push
failure rate and teach everyone to ignore the alert.

A deployment that *does* implement one registers a provider with
``register_provider`` and the chain picks it up with no change here — the same
shape ``trust.providers`` uses for the perception stages, and the reason
``NotificationChannel`` is a closed set.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.closure.errors import NotificationError
from nemesis.db.models.closure import CitizenNotification
from nemesis.db.models.complaint import Complaint
from nemesis.domain.lifecycle import NotificationChannel, NotificationState
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger

log = get_logger(__name__)

#: Message kinds, as keys the browser renders a localised string for. §19's rule
#: is that the backend sends keys and the client owns the words — a notification
#: persisted as an English sentence stays English after the citizen switches
#: locale, and this row outlives the request that made it.
KIND_CLOSURE_VERIFIED: Final = "closure.verified"
KIND_CLOSURE_CONFIRMED: Final = "closure.confirmed"
KIND_CLOSURE_AUTO_CONFIRMED: Final = "closure.auto_confirmed"
KIND_CLOSURE_DISPUTED: Final = "closure.disputed"

#: What a hop reported. ``unavailable`` is not a failure — see the module
#: docstring.
RESULT_DELIVERED: Final = "delivered"
RESULT_FAILED: Final = "failed"
RESULT_UNAVAILABLE: Final = "unavailable"

#: A provider takes the row and either returns (accepted) or raises (refused).
#: It is given the whole row rather than a rendered message because a real push
#: provider needs the ``kind`` and the ``body`` to build its own payload, and a
#: signature that passed a string would have this module rendering text it has
#: just argued it must not render.
Provider = Callable[[CitizenNotification], Awaitable[None]]

_PROVIDERS: dict[NotificationChannel, Provider] = {}


def register_provider(channel: NotificationChannel, provider: Provider) -> None:
    """Install a transport for one channel.

    Replaces any provider already registered, deliberately: the test suite and
    the Phase 15 gate both install a failing provider to prove the chain
    absorbs it, and a registry that refused a replacement would make that
    unprovable without reaching into a private dict.
    """
    _PROVIDERS[channel] = provider


def reset_providers() -> None:
    """Drop every registered provider. For tests, mirroring ``trust.stores.reset``."""
    _PROVIDERS.clear()


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    notification_id: uuid.UUID
    state: str
    delivered_channel: str | None
    attempts: tuple[tuple[str, str], ...]


async def enqueue(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    complaint_id: uuid.UUID,
    work_order_id: uuid.UUID | None,
    kind: str,
    body: dict[str, object],
    now: datetime | None = None,
) -> CitizenNotification:
    """Record a notification. Makes no network call and raises for no transport.

    The device fingerprint is read from the complaint rather than passed in, so
    there is no code path on which a caller can direct a citizen's notification
    at a device of its choosing.
    """
    row = (
        await session.execute(
            select(Complaint.submitter_device_fingerprint).where(
                Complaint.tenant_id == tenant_id, Complaint.id == complaint_id
            )
        )
    ).first()
    if row is None:
        raise NotificationError(
            f"no complaint {complaint_id} in this tenant to notify about. This is a "
            f"programming error rather than a delivery failure — see closure.errors."
        )
    notification = CitizenNotification(
        tenant_id=tenant_id,
        complaint_id=complaint_id,
        work_order_id=work_order_id,
        device_fingerprint=row[0],
        kind=kind,
        body=body,
        state=NotificationState.PENDING.value,
        attempts=[],
        created_at=now or datetime.now(tz=UTC),
    )
    session.add(notification)
    await session.flush()
    return notification


async def deliver(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    notification_id: uuid.UUID,
    channels: tuple[NotificationChannel, ...],
    now: datetime | None = None,
) -> DeliveryResult:
    """Run the chain for one notification, in the policy's order.

    **Returns rather than raises on a chain that delivered nothing**, which
    cannot currently happen — the last hop is the row itself — but is the
    behaviour the requirement asks for and is what the Phase 15 gate exercises
    by configuring a chain with the in-app hop removed. A function that raised
    there would, under a Celery retry policy, turn an undeliverable notification
    into a task that retries forever.

    Idempotent on a delivered row: calling it again returns the recorded
    outcome without re-running the chain, because a Celery task that is
    redelivered must not push a citizen the same question twice.
    """
    notification = (
        await session.execute(
            select(CitizenNotification).where(
                CitizenNotification.tenant_id == tenant_id,
                CitizenNotification.id == notification_id,
            )
        )
    ).scalar_one_or_none()
    if notification is None:
        raise NotificationError(f"no notification {notification_id} in this tenant")
    if notification.state != NotificationState.PENDING.value:
        return DeliveryResult(
            notification_id=notification.id,
            state=notification.state,
            delivered_channel=notification.delivered_channel,
            attempts=tuple(
                (str(entry.get("channel")), str(entry.get("result")))
                for entry in notification.attempts
            ),
        )

    moment = now or datetime.now(tz=UTC)
    # Read off the instance before the UPDATE below expunges it: an expunged
    # instance's attributes are not refreshable, and the log line wants them.
    complaint_id = notification.complaint_id
    kind = notification.kind
    attempts: list[dict[str, object]] = list(notification.attempts)
    delivered: NotificationChannel | None = None
    for channel in channels:
        result = await _attempt(notification, channel)
        attempts.append({"channel": channel.value, "at": moment.isoformat(), "result": result})
        metrics.closure_notification_attempts_total.labels(
            channel=channel.value, result=result
        ).inc()
        if result == RESULT_DELIVERED:
            delivered = channel
            break

    # An explicit, tenant-scoped UPDATE rather than assignments on the instance.
    # Two separate reasons land on the same statement:
    #
    # * the ORM would emit ``UPDATE … WHERE id = :id`` with no tenant predicate,
    #   which ``tenancy.guard`` refuses at execution — see
    #   ``trust.review.decide``, where the same pattern is argued;
    # * ``attempts`` is JSONB, and a list mutated through ``list.append`` is not
    #   seen as dirty by the unit of work at all, so the attempts would be
    #   computed, logged and silently not persisted. Passing the whole list to
    #   ``values()`` removes that trap rather than relying on remembering it.
    state = (
        NotificationState.DELIVERED.value
        if delivered is not None
        else NotificationState.EXHAUSTED.value
    )
    await session.execute(
        update(CitizenNotification)
        .where(
            CitizenNotification.tenant_id == tenant_id,
            CitizenNotification.id == notification_id,
        )
        .values(
            attempts=attempts,
            state=state,
            delivered_channel=delivered.value if delivered else None,
            delivered_at=moment if delivered else None,
        )
    )
    session.expunge(notification)
    await session.flush()

    log.info(
        "closure_notification_delivered" if delivered else "closure_notification_exhausted",
        notification_id=str(notification_id),
        complaint_id=str(complaint_id),
        kind=kind,
        channel=delivered.value if delivered else None,
        hops=len(attempts),
    )
    return DeliveryResult(
        notification_id=notification_id,
        state=state,
        delivered_channel=delivered.value if delivered else None,
        attempts=tuple((str(entry["channel"]), str(entry["result"])) for entry in attempts),
    )


async def _attempt(notification: CitizenNotification, channel: NotificationChannel) -> str:
    """One hop. Never raises — a transport failure is a recorded result.

    The blanket ``except Exception`` is deliberate and is the module's whole
    promise: a provider is third-party code reaching a third-party network, and
    the one thing it must not be able to do is propagate out of here into a
    transaction that is closing a work order.
    """
    provider = _PROVIDERS.get(channel)
    if provider is None:
        if channel is NotificationChannel.IN_APP:
            # Not a no-op pretending to be a delivery: the row this function was
            # handed is itself the in-app message, written before any hop ran.
            # See the module docstring.
            return RESULT_DELIVERED
        return RESULT_UNAVAILABLE
    try:
        await provider(notification)
    except Exception as exc:
        log.info(
            "closure_notification_hop_failed",
            notification_id=str(notification.id),
            channel=channel.value,
            error_type=type(exc).__name__,
            note="the chain continues to the next hop; a closure is never blocked by this",
        )
        return RESULT_FAILED
    return RESULT_DELIVERED


async def mark_read(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    notification_id: uuid.UUID,
    device_fingerprint: str,
    now: datetime | None = None,
) -> bool:
    """Record that the citizen's device has seen it. ``False`` if it could not.

    **Scoped by fingerprint in the statement**, so a caller cannot mark another
    device's notification read by id. Returns a boolean rather than raising
    ``ConfirmationNotFoundError``: unlike a confirmation, marking a message read
    is not an action with a consequence, and a 404 here would be an enumeration
    oracle for no benefit.
    """
    notification = (
        await session.execute(
            select(CitizenNotification).where(
                CitizenNotification.tenant_id == tenant_id,
                CitizenNotification.id == notification_id,
                CitizenNotification.device_fingerprint == device_fingerprint,
            )
        )
    ).scalar_one_or_none()
    if notification is None:
        return False
    if notification.read_at is None:
        await session.execute(
            update(CitizenNotification)
            .where(
                CitizenNotification.tenant_id == tenant_id,
                CitizenNotification.id == notification_id,
            )
            .values(read_at=now or datetime.now(tz=UTC))
        )
        session.expunge(notification)
        await session.flush()
    return True


__all__ = [
    "KIND_CLOSURE_AUTO_CONFIRMED",
    "KIND_CLOSURE_CONFIRMED",
    "KIND_CLOSURE_DISPUTED",
    "KIND_CLOSURE_VERIFIED",
    "RESULT_DELIVERED",
    "RESULT_FAILED",
    "RESULT_UNAVAILABLE",
    "DeliveryResult",
    "Provider",
    "deliver",
    "enqueue",
    "mark_read",
    "register_provider",
    "reset_providers",
]
