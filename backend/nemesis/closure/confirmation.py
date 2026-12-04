"""§21.2's citizen loop — the question, the answer, and what silence means.

This is the module the product exists for. §3.1's trust-collapse mechanism is
five steps and the fourth is *"citizen has no mechanism to dispute the status"*;
everything here is that mechanism.

**The shape, in order.**

``request``
    A passing verification asks every reporter in the cluster to confirm, each
    with their own window row, and enqueues one notification each on §21.1's
    chain. One ``citizen_confirmation_requested`` event on the work order's
    chain, because the *job* was submitted for confirmation once; forty window
    rows, because forty people were asked.
``respond``
    A citizen confirms or disputes. Authorised by the reporting device's
    fingerprint — the only citizen identity this product has, argued and
    limited in ADR-0078.
``sweep``
    §21.2's "no response defaults to auto-confirmed (**unconfirmed**)". A
    platform-wide Beat job, the same shape ``sla.sweep`` has.
A disputed job going back to a crew is ``workflow.transitions``' ``reopen``,
whether the policy's automatic rule or an officer triggers it — one path, and
the complaint-side record rides along with it there.

**The one thing that must not be collapsed.** An auto-confirmed closure is not
a confirmed one. §44 requires the two to stay distinguishable "in the API, the
UI, and the contractor's computed rating", and this module keeps them apart in
four places: a separate ``ClosureOutcome`` member, the mandatory
``auto_confirmed`` field on ``citizen_confirmed``, a separate metric label, and
``WorkOrder.auto_confirmed`` as a three-state column. A deployment whose
closures are 95% auto-confirmed has not fixed §3.1 — it has automated step 2 of
it — and every one of those four exists so that fact cannot be hidden by a
``WHERE outcome = 'confirmed'``.

**What the first report in a cluster does and does not decide.** A cluster's
work order closes on the *first* answer, from whichever reporter answers first,
and the remaining windows are left open for the rest to answer into. That is a
deliberate asymmetry: a confirmation from one citizen is enough to close a job
(the alternative — unanimity — means one unreachable reporter holds forty
people's repair open forever), while a dispute from any citizen reopens it even
if others confirmed. Agreement is cheap and disagreement is the signal; §6.5's
appeal path is how a contractor answers an unfair dispute, and Phase 17 owns it.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.closure import notifications
from nemesis.closure.errors import (
    ClosureConflictError,
    ClosureValidationError,
    ConfirmationNotFoundError,
)
from nemesis.closure.reports import record_complaint_closure
from nemesis.closure.verification import require_verified
from nemesis.db.models.closure import ClosureConfirmation
from nemesis.db.models.complaint import Complaint
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    ClosureOutcome,
    EntityType,
    WorkOrderAction,
    WorkOrderStatus,
)
from nemesis.events.store import EventStore
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.policy.documents import ClosurePolicy
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import transitions

log = get_logger(__name__)

MAX_REASON_LENGTH: Final = 2000

#: Rows the sweep will look at in one tick. The same figure
#: ``sla.sweep.SWEEP_BATCH_SIZE`` uses and for the same reason: a tick with no
#: cap is a tick whose duration is a function of how long the deployment has
#: been running, which is how a Beat job becomes an outage after six months.
SWEEP_BATCH_SIZE: Final = 500


@dataclass(frozen=True, slots=True)
class ConfirmationRequest:
    work_order_id: uuid.UUID
    #: One per reporter in the cluster.
    confirmation_ids: tuple[uuid.UUID, ...]
    expires_at: datetime
    window_hours: int
    channel: str
    event_sequence: int


@dataclass(frozen=True, slots=True)
class ConfirmationResponse:
    confirmation_id: uuid.UUID
    work_order_id: uuid.UUID
    outcome: str
    #: ``True`` when this answer is what closed or reopened the job, ``False``
    #: when another reporter had already answered. Returned rather than hidden
    #: because a client that showed "thank you, this is now closed" to the
    #: second confirmer would be telling them their answer did something it did
    #: not.
    decided_work_order: bool
    work_order_status: str


@dataclass(frozen=True, slots=True)
class SweepResult:
    scanned: int
    auto_confirmed: tuple[uuid.UUID, ...]

    @property
    def closed(self) -> int:
        return len(self.auto_confirmed)


async def request(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    policy: ClosurePolicy,
    actor_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> ConfirmationRequest:
    """Ask every reporter in the cluster to confirm the repair.

    **Refuses unless the job carries a passing verification.** That is the Phase
    15 gate clause reaching one step further than the clause itself requires: a
    confirmation request is the citizen-facing claim that the work is done, and
    asking somebody to confirm a repair that failed its structural comparison
    would be the honour system with an extra screen.

    Supersedes any window still open on this job before opening the new ones —
    see ``ClosureConfirmation``. Everything is in the caller's transaction, the
    notification rows included, so a rolled-back verification leaves nobody
    asked.
    """
    await require_verified(session, tenant_id=tenant_id, work_order_id=work_order_id)
    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    cluster_id = order.complaint_cluster_id
    session.expunge(order)

    moment = now or datetime.now(tz=UTC)
    expires_at = moment + timedelta(hours=policy.confirmation_window_hours)
    # The chain's last hop is the channel recorded on the window, because that
    # is the one §21.1 guarantees: the row exists, so the citizen can read the
    # question on their next visit whatever the transports did. Recording the
    # *attempted* first hop would claim a push that may never have landed.
    channel = policy.notification_channels[-1]

    await _supersede_open_windows(
        session, tenant_id=tenant_id, work_order_id=work_order_id, now=moment
    )

    reporters = (
        await session.execute(
            select(Complaint.id, Complaint.submitter_device_fingerprint)
            .where(Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id)
            .order_by(Complaint.reported_at, Complaint.id)
        )
    ).all()
    if not reporters:
        raise ClosureConflictError(
            f"work order {work_order_id} has no reports in its cluster, so there is "
            f"nobody to ask. A job with no citizen behind it cannot go through §21.2's "
            f"loop and has to be closed by a department decision instead."
        )

    confirmation_ids: list[uuid.UUID] = []
    for complaint_id, fingerprint in reporters:
        confirmation = ClosureConfirmation(
            tenant_id=tenant_id,
            work_order_id=work_order_id,
            complaint_id=complaint_id,
            device_fingerprint=fingerprint,
            requested_at=moment,
            expires_at=expires_at,
            window_hours=policy.confirmation_window_hours,
            channel=channel.value,
            outcome=ClosureOutcome.PENDING.value,
        )
        session.add(confirmation)
        await session.flush()
        confirmation_ids.append(confirmation.id)
        await notifications.enqueue(
            session,
            tenant_id=tenant_id,
            complaint_id=complaint_id,
            work_order_id=work_order_id,
            kind=notifications.KIND_CLOSURE_VERIFIED,
            body={
                "confirmation_id": str(confirmation.id),
                "work_order_id": str(work_order_id),
                "expires_at": expires_at.isoformat(),
                "window_hours": policy.confirmation_window_hours,
            },
            now=moment,
        )

    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="citizen_confirmation_requested",
        payload={"window_hours": policy.confirmation_window_hours, "channel": channel.value},
        tenant_id=tenant_id,
        actor_id=actor_id,
        correlation_id=correlation_id,
        occurred_at=moment,
    )
    await _materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    await outbox.enqueue(session, event)

    log.info(
        "citizen_confirmation_requested",
        work_order_id=str(work_order_id),
        reporters=len(confirmation_ids),
        window_hours=policy.confirmation_window_hours,
        channel=channel.value,
        expires_at=expires_at.isoformat(),
    )
    return ConfirmationRequest(
        work_order_id=work_order_id,
        confirmation_ids=tuple(confirmation_ids),
        expires_at=expires_at,
        window_hours=policy.confirmation_window_hours,
        channel=channel.value,
        event_sequence=event.sequence,
    )


async def pending_for_device(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    device_fingerprint: str,
    now: datetime | None = None,
) -> Sequence[ClosureConfirmation]:
    """The open, unexpired questions this device can answer.

    Expired rows are excluded even though the sweep has not reached them yet,
    so a citizen is never shown a question whose answer the next Beat tick will
    overwrite. The window is the promise; the sweep is only how it is kept.
    """
    moment = now or datetime.now(tz=UTC)
    rows = await session.execute(
        select(ClosureConfirmation)
        .where(
            ClosureConfirmation.tenant_id == tenant_id,
            ClosureConfirmation.device_fingerprint == device_fingerprint,
            ClosureConfirmation.outcome == ClosureOutcome.PENDING.value,
            ClosureConfirmation.expires_at > moment,
        )
        .order_by(ClosureConfirmation.expires_at)
    )
    return list(rows.scalars().all())


async def respond(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    device_fingerprint: str,
    confirmed: bool,
    reason: str | None = None,
    policy: ClosurePolicy,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> ConfirmationResponse:
    """A citizen's answer. The fourth step of §3.1, as an endpoint.

    **The window is loaded scoped by fingerprint, outcome and expiry in one
    statement**, and every miss raises the same ``ConfirmationNotFoundError``.
    This is the one surface an unauthenticated caller can probe with a guessed
    identifier; an error that distinguished "wrong device" from "already
    answered" would turn it into an oracle for which reports have been repaired.
    """
    moment = now or datetime.now(tz=UTC)
    cleaned = (reason or "").strip()
    if not confirmed and not cleaned:
        raise ClosureValidationError(
            "a dispute needs a reason. It reopens the work and it is what a contractor "
            "answers under §6.5's appeal path — a dispute with no stated cause cannot be "
            "acted on by a department or contested by the firm it is about."
        )
    if len(cleaned) > MAX_REASON_LENGTH:
        raise ClosureValidationError(
            f"reason is {len(cleaned)} characters; the limit is {MAX_REASON_LENGTH}"
        )

    confirmation = (
        await session.execute(
            select(ClosureConfirmation).where(
                ClosureConfirmation.tenant_id == tenant_id,
                ClosureConfirmation.id == confirmation_id,
                ClosureConfirmation.device_fingerprint == device_fingerprint,
                ClosureConfirmation.outcome == ClosureOutcome.PENDING.value,
                ClosureConfirmation.expires_at > moment,
            )
        )
    ).scalar_one_or_none()
    if confirmation is None:
        raise ConfirmationNotFoundError(
            "no open confirmation window answerable by this request. It may not exist, "
            "it may belong to another device, it may already have been answered, or its "
            "window may have closed — this message does not say which, deliberately."
        )

    work_order_id = confirmation.work_order_id
    outcome = ClosureOutcome.CONFIRMED.value if confirmed else ClosureOutcome.DISPUTED.value
    # An explicit, tenant-scoped UPDATE rather than ``confirmation.outcome = …``,
    # for the reason ``trust.review.decide`` states at the same pattern: the ORM
    # would emit ``UPDATE … WHERE id = :id`` with no tenant predicate, which
    # ``tenancy.guard`` refuses at execution — correctly, because a primary key
    # is not a tenant boundary. On this surface that matters more than most: the
    # id arrives from an unauthenticated caller.
    await session.execute(
        update(ClosureConfirmation)
        .where(
            ClosureConfirmation.tenant_id == tenant_id,
            ClosureConfirmation.id == confirmation_id,
        )
        .values(outcome=outcome, responded_at=moment, reason=cleaned or None)
    )
    # Stale now, and leaving it in the identity map would hand the next
    # ``pending_for_device`` in this session a window that still says pending.
    session.expunge(confirmation)
    await session.flush()

    status = await _current_status(session, tenant_id=tenant_id, work_order_id=work_order_id)
    decided = False
    if confirmed:
        if status == WorkOrderStatus.PENDING_VERIFICATION.value:
            await _close(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                auto_confirmed=False,
                confirmed_by=None,
                correlation_id=correlation_id,
                now=moment,
            )
            decided = True
        metrics.closure_confirmations_total.labels(outcome=ClosureOutcome.CONFIRMED.value).inc()
    else:
        # A dispute is accepted from ``closed`` as well as from
        # ``pending_verification``: §21.2's window can outlive another
        # reporter's confirmation, and a citizen standing in front of an
        # unrepaired road must not be told the matter is settled because
        # somebody else pressed yes. ``WORK_ORDER_TRANSITIONS`` already makes
        # ``dispute`` legal from both.
        await _dispute(
            session,
            tenant_id=tenant_id,
            work_order_id=work_order_id,
            reason=cleaned,
            policy=policy,
            correlation_id=correlation_id,
            now=moment,
        )
        decided = True
        metrics.closure_confirmations_total.labels(outcome=ClosureOutcome.DISPUTED.value).inc()

    final_status = await _current_status(session, tenant_id=tenant_id, work_order_id=work_order_id)
    log.info(
        "citizen_responded",
        work_order_id=str(work_order_id),
        confirmation_id=str(confirmation_id),
        outcome=outcome,
        decided_work_order=decided,
        work_order_status=final_status,
    )
    return ConfirmationResponse(
        confirmation_id=confirmation_id,
        work_order_id=work_order_id,
        outcome=outcome,
        decided_work_order=decided,
        work_order_status=final_status,
    )


async def due(
    session: AsyncSession, *, now: datetime, limit: int = SWEEP_BATCH_SIZE
) -> list[ClosureConfirmation]:
    """Windows that have expired unanswered, oldest first.

    Deliberately *not* tenant-scoped, the same shape ``sla.sweep.due`` has:
    this is a platform sweep across every tenant, each row carries its own
    ``tenant_id``, and every write below happens inside that row's own tenant
    scope — so the event and the projection stay correctly attributed even
    though the scan that found them is not scoped.
    """
    rows = await session.execute(
        # tenant-scope-exempt: platform-wide sweep; writes are per-row scoped.
        select(ClosureConfirmation)
        .where(
            ClosureConfirmation.outcome == ClosureOutcome.PENDING.value,
            ClosureConfirmation.expires_at <= now,
        )
        .order_by(ClosureConfirmation.expires_at)
        .limit(limit)
        .execution_options(nemesis_tenant_scope_exempt=True)
    )
    return list(rows.scalars().all())


async def sweep(
    session: AsyncSession,
    *,
    now: datetime,
    policy_for: Callable[[uuid.UUID], Awaitable[ClosurePolicy]],
    limit: int = SWEEP_BATCH_SIZE,
) -> SweepResult:
    """§21.2's "no response" branch: auto-confirm, visibly unconfirmed.

    ``policy_for`` is an async callable taking a tenant id and returning that
    tenant's ``ClosurePolicy``. Injected rather than resolved here so the sweep
    can be driven at an arbitrary instant against an arbitrary policy without a
    policy document in the database, which is what makes the window arithmetic
    testable — and so this module does not acquire a dependency on the resolver's
    per-process cache, whose TTL would otherwise decide how quickly a changed
    window took effect.

    **A tenant with ``auto_confirm_unconfirmed`` off is skipped, not closed.**
    Its windows expire and the job stays in ``pending_verification``, visible in
    the queue. That is the honest reading of the setting: a tenant that would
    rather leave a job open than record an unconfirmed closure gets a job left
    open.
    """
    if now.tzinfo is None:
        raise ValueError(
            "sweep needs a timezone-aware `now`; a naive instant here would be compared "
            "against timestamptz columns in the worker's locale and would auto-confirm "
            "everything or nothing depending on the container's zone"
        )

    expired = await due(session, now=now, limit=limit)
    closed: list[uuid.UUID] = []
    for confirmation in expired:
        policy = await policy_for(confirmation.tenant_id)
        if not policy.auto_confirm_unconfirmed:
            continue
        with tenant_scope(confirmation.tenant_id):
            # Scoped explicitly, like ``respond`` above: the scan that found
            # this row is deliberately cross-tenant, so the write that answers
            # it has to carry the predicate the scan did not.
            await session.execute(
                update(ClosureConfirmation)
                .where(
                    ClosureConfirmation.tenant_id == confirmation.tenant_id,
                    ClosureConfirmation.id == confirmation.id,
                )
                .values(outcome=ClosureOutcome.AUTO_CONFIRMED.value, responded_at=now)
            )
            await session.flush()
            status = await _current_status(
                session,
                tenant_id=confirmation.tenant_id,
                work_order_id=confirmation.work_order_id,
            )
            if status != WorkOrderStatus.PENDING_VERIFICATION.value:
                # Another reporter answered, or the job was returned for rework.
                # The window is closed as auto-confirmed either way — the
                # citizen was asked and did not reply, and that is a fact about
                # this report whatever happened to the job.
                continue
            await _close(
                session,
                tenant_id=confirmation.tenant_id,
                work_order_id=confirmation.work_order_id,
                auto_confirmed=True,
                confirmed_by=None,
                correlation_id=None,
                now=now,
            )
            await notifications.enqueue(
                session,
                tenant_id=confirmation.tenant_id,
                complaint_id=confirmation.complaint_id,
                work_order_id=confirmation.work_order_id,
                kind=notifications.KIND_CLOSURE_AUTO_CONFIRMED,
                body={"work_order_id": str(confirmation.work_order_id)},
                now=now,
            )
        closed.append(confirmation.work_order_id)
        metrics.closure_confirmations_total.labels(
            outcome=ClosureOutcome.AUTO_CONFIRMED.value
        ).inc()
        log.info(
            "closure_auto_confirmed",
            work_order_id=str(confirmation.work_order_id),
            tenant_id=str(confirmation.tenant_id),
            confirmation_id=str(confirmation.id),
            window_hours=confirmation.window_hours,
            expired_at=confirmation.expires_at.isoformat(),
            note="unconfirmed: nobody answered. §44 requires this to stay "
            "distinguishable from a citizen confirmation",
            runbook="docs/runbooks/closure-auto-confirmation.md",
        )

    return SweepResult(scanned=len(expired), auto_confirmed=tuple(closed))


async def _close(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    auto_confirmed: bool,
    confirmed_by: uuid.UUID | None,
    correlation_id: str | None,
    now: datetime,
) -> None:
    """Append ``citizen_confirmed`` and record it on every report's chain.

    **Not a ``close`` transition**, and the difference matters. ``citizen_confirmed``
    is its own registered event whose projector sets the status *and* the §44
    distinction; routing this through ``work_order_transitioned`` would produce
    a closure whose log says "an action called close happened" and nothing about
    whether a citizen was behind it. The officer-driven ``close`` action still
    exists for the case where a department closes a job itself, and
    ``closure.verification.require_verified`` gates that one.
    """
    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="citizen_confirmed",
        payload={
            "auto_confirmed": auto_confirmed,
            "confirmed_by": str(confirmed_by) if confirmed_by else None,
        },
        tenant_id=tenant_id,
        actor_id=confirmed_by,
        correlation_id=correlation_id,
        occurred_at=now,
    )
    await _materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    await outbox.enqueue(session, event)

    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    cluster_id = order.complaint_cluster_id
    ssim_score = order.ssim_score
    session.expunge(order)
    await record_complaint_closure(
        session,
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        work_order_id=work_order_id,
        outcome="confirmed",
        ssim_score=ssim_score,
        auto_confirmed=auto_confirmed,
        actor_id=confirmed_by,
        correlation_id=correlation_id,
        now=now,
    )


async def _dispute(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    reason: str,
    policy: ClosurePolicy,
    correlation_id: str | None,
    now: datetime,
) -> None:
    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="citizen_disputed",
        payload={"reason": reason, "disputed_by": None, "evidence_url": None},
        tenant_id=tenant_id,
        correlation_id=correlation_id,
        occurred_at=now,
    )
    await _materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    await outbox.enqueue(session, event)

    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    cluster_id = order.complaint_cluster_id
    session.expunge(order)
    await record_complaint_closure(
        session,
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        work_order_id=work_order_id,
        outcome="disputed",
        correlation_id=correlation_id,
        now=now,
    )
    for complaint_id in await _reporter_ids(session, tenant_id=tenant_id, cluster_id=cluster_id):
        await notifications.enqueue(
            session,
            tenant_id=tenant_id,
            complaint_id=complaint_id,
            work_order_id=work_order_id,
            kind=notifications.KIND_CLOSURE_DISPUTED,
            body={"work_order_id": str(work_order_id)},
            now=now,
        )

    if policy.dispute_reopens_work_order:
        # Through ``workflow.transitions`` like any other reopening, so there is
        # one path from ``disputed`` back to ``in_progress`` and one place that
        # records it on every report's chain. ``reopen`` is legal only from
        # ``disputed``, which is the state the event above has just produced.
        await transitions.transition(
            session,
            tenant_id=tenant_id,
            work_order_id=work_order_id,
            action=WorkOrderAction.REOPEN,
            actor_id=None,
            # Not an officer and not a named citizen — §22.1 collects no citizen
            # accounts, so the actor on the reopening transition is the loop
            # itself acting on a policy the tenant approved. Naming it that way
            # beats attributing a department's action to nobody.
            actor_label="closure loop (§21.2 automatic reopen)",
            # The citizen's own words, truncated nowhere: this is the sentence a
            # crew is sent back on and a contractor answers under §6.5.
            reason=f"citizen dispute: {reason}",
            correlation_id=correlation_id,
            now=now,
        )


async def _supersede_open_windows(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID, now: datetime
) -> None:
    await session.execute(
        update(ClosureConfirmation)
        .where(
            ClosureConfirmation.tenant_id == tenant_id,
            ClosureConfirmation.work_order_id == work_order_id,
            ClosureConfirmation.outcome == ClosureOutcome.PENDING.value,
        )
        .values(outcome=ClosureOutcome.SUPERSEDED.value, responded_at=now)
    )


async def _reporter_ids(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    rows = await session.execute(
        select(Complaint.id)
        .where(Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id)
        .order_by(Complaint.reported_at, Complaint.id)
    )
    return tuple(rows.scalars().all())


async def _current_status(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> str:
    status = (
        await session.execute(
            select(WorkOrder.status).where(
                WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id
            )
        )
    ).scalar_one_or_none()
    if status is None:
        raise ClosureConflictError(f"no work order {work_order_id} in this tenant")
    return str(status)


async def _materialise(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> None:
    projection = await replay_entity(
        session,
        tenant_id=tenant_id,
        entity_type=EntityType.WORK_ORDER.value,
        entity_id=work_order_id,
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)


__all__ = [
    "MAX_REASON_LENGTH",
    "SWEEP_BATCH_SIZE",
    "ConfirmationRequest",
    "ConfirmationResponse",
    "SweepResult",
    "due",
    "pending_for_device",
    "request",
    "respond",
    "sweep",
]
