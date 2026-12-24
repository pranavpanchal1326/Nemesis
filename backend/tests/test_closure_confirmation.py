"""§21.2's citizen window — **Phase 15 gate clause 3**.

*"Auto-confirmed closures are distinguishable from citizen-confirmed in the
API, the UI, and the contractor's computed rating."*

The clause is about a distinction, so almost every test here runs the same work
order through two different endings and insists the log and the projection can
still tell them apart. The failure the clause guards against is not a crash: it
is a dashboard that reports 94% citizen satisfaction, 90 points of which are
silence.

Three decisions get their own tests because each one is asymmetric and the
asymmetry is deliberate:

* **A confirmation closes the job on the first answer; a dispute reopens it from
  any answer.** Agreement is cheap and disagreement is the signal, so a citizen
  standing in front of an unrepaired road is not told the matter is settled
  because somebody else pressed yes.
* **Silence is ``auto_confirmed``, never ``confirmed``.** The outcome, the
  event payload and the projected column all carry the difference.
* **A tenant with ``auto_confirm_unconfirmed`` off gets a job left open**, not a
  job closed quietly. The window expires, nothing moves, and the work sits in a
  queue where somebody can see it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.closure import confirmation
from nemesis.closure.errors import (
    ClosureConflictError,
    ClosureValidationError,
    ConfirmationNotFoundError,
)
from nemesis.db.models.closure import CitizenNotification, ClosureConfirmation
from nemesis.db.models.complaint import Complaint
from nemesis.db.models.event import Event
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    ClosureOutcome,
    ComplaintStatus,
    NotificationChannel,
    WorkOrderStatus,
)
from nemesis.outbox.relay import drain_once
from nemesis.policy.documents import ClosurePolicy
from nemesis.policy.resolver import RESOLVER
from nemesis.realtime.handles import report_handle
from nemesis.tenancy.context import tenant_scope
from tests.closure_fixtures import (
    activate_closure_policy,
    device_fingerprint,
    redacted_root,
    seed_report_chains,
    verified_work_order,
)
from tests.conftest import postgres_required
from tests.workflow_fixtures import build_org, instant, make_work_order

__all__ = ["redacted_root"]

pytestmark = [postgres_required, pytest.mark.integration]

PENDING_VERIFICATION = WorkOrderStatus.PENDING_VERIFICATION.value
IN_PROGRESS = WorkOrderStatus.IN_PROGRESS.value
CLOSED = WorkOrderStatus.CLOSED.value


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    """See ``test_dedup_stage.stage_environment`` for why this is autouse."""
    yield
    from nemesis.flags import close_flags

    await close_flags()


async def _policy(session: AsyncSession, *, tenant_id: uuid.UUID) -> ClosurePolicy:
    return (await RESOLVER.closure_policy(session, tenant_id=tenant_id)).body


async def _ask(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> confirmation.ConfirmationRequest:
    return await confirmation.request(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        policy=await _policy(session, tenant_id=tenant_id),
        now=instant(7),
    )


#: The projected closure columns, read as a row of values rather than as an ORM
#: instance.
#:
#: **Not a stylistic choice.** An ORM instance whose attributes have expired
#: refreshes itself with ``SELECT … WHERE id = :id`` — no tenant predicate — and
#: ``tenancy.guard`` refuses that at execution, correctly. So a test that held
#: two work-order instances and expired the session between reading them would
#: fail inside SQLAlchemy's lazy loader with a cross-tenant error, which reads
#: as a product defect and is not one. A row of scalars cannot go stale.
_CLOSURE_COLUMNS = (
    WorkOrder.status,
    WorkOrder.auto_confirmed,
    WorkOrder.closed_at,
    WorkOrder.confirmation_channel,
    WorkOrder.confirmation_requested_at,
    WorkOrder.confirmation_window_hours,
    WorkOrder.dispute_reason,
    WorkOrder.disputed_at,
)


async def _order(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> Row[Any]:
    session.expire_all()
    return (
        await session.execute(
            select(*_CLOSURE_COLUMNS).where(
                WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id
            )
        )
    ).one()


async def _windows(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> list[ClosureConfirmation]:
    session.expire_all()
    return list(
        (
            await session.execute(
                select(ClosureConfirmation)
                .where(
                    ClosureConfirmation.tenant_id == tenant_id,
                    ClosureConfirmation.work_order_id == work_order_id,
                )
                .order_by(ClosureConfirmation.requested_at, ClosureConfirmation.id)
            )
        )
        .scalars()
        .all()
    )


async def _closure_outcomes(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_id: uuid.UUID
) -> list[dict[str, object]]:
    """Every ``complaint_closure_recorded`` payload in the cluster, in order."""
    complaint_ids = (
        (
            await session.execute(
                select(Complaint.id).where(
                    Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id
                )
            )
        )
        .scalars()
        .all()
    )
    rows = await session.execute(
        select(Event.payload)
        .where(
            Event.tenant_id == tenant_id,
            Event.entity_id.in_(complaint_ids),
            Event.event_type == "complaint_closure_recorded",
        )
        .order_by(Event.occurred_at, Event.sequence)
    )
    return [dict(payload) for payload in rows.scalars().all()]


# ---------------------------------------------------------------------------
# Opening the window
# ---------------------------------------------------------------------------


async def test_every_reporter_in_the_cluster_is_asked_once(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """One window and one notification per report, each scoped to its own device.

    §3.1's claim is that one repair answers many reports, and the §21.2 loop is
    where that claim is tested against the citizens who made them. Asking only
    the first reporter would make the other two people who bothered to file see
    nothing happen — which is the behaviour the product exists to replace.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=3
            )

            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)

            assert len(asked.confirmation_ids) == 3
            assert asked.window_hours == 4
            assert asked.expires_at == instant(7) + timedelta(hours=4)

            windows = await _windows(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert {window.outcome for window in windows} == {ClosureOutcome.PENDING.value}
            assert {window.device_fingerprint for window in windows} == {
                device_fingerprint(index) for index in range(3)
            }
            assert len({window.complaint_id for window in windows}) == 3

            notified = (
                (
                    await session.execute(
                        select(CitizenNotification).where(
                            CitizenNotification.tenant_id == tenant_id,
                            CitizenNotification.work_order_id == work_order_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(notified) == 3
            assert {row.device_fingerprint for row in notified} == {
                window.device_fingerprint for window in windows
            }

            # One event for the request, not one per reporter: the question is a
            # fact about the job, and the per-report facts are the windows.
            requests = (
                (
                    await session.execute(
                        select(Event.payload).where(
                            Event.tenant_id == tenant_id,
                            Event.entity_id == work_order_id,
                            Event.event_type == "citizen_confirmation_requested",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(requests) == 1
            assert requests[0]["window_hours"] == 4


async def test_the_recorded_channel_is_the_hop_that_cannot_fail(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """``channel`` is the chain's last hop, not its first.

    The fixture's chain is push → in-app, and push is not implemented in this
    deployment. Recording ``push`` would claim a notification that may never
    have landed; recording ``in_app`` claims only the row, which exists from the
    moment the window does. §21.1's guarantee is the row.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(session, tenant_id=tenant_id)

            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)

            assert asked.channel == NotificationChannel.IN_APP.value
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.confirmation_channel == NotificationChannel.IN_APP.value
            assert order.confirmation_requested_at == instant(7)
            assert order.confirmation_window_hours == 4


async def test_a_window_cannot_be_opened_on_an_unverified_job(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """The gate clause, one step further out than the clause requires.

    Asking a citizen to confirm a repair is the citizen-facing claim that the
    work is done. Doing that without a passing comparison would be the honour
    system with an extra screen — and the screen would make it worse, because
    the citizen's "yes" would then be cited as the evidence.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, cluster_id = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await seed_report_chains(session, tenant_id=tenant_id, cluster_id=cluster_id)
            await activate_closure_policy(session, tenant_id=tenant_id)

            with pytest.raises(ClosureConflictError) as refusal:
                await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)

            assert "no recorded before/after verification" in str(refusal.value)


async def test_asking_again_supersedes_the_unanswered_windows(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """A job verified twice leaves one live question per reporter, not two.

    Two open windows on one report would mean a citizen could be asked about the
    same job twice and answer differently, and the second answer would arrive at
    a work order the first had already closed. ``superseded`` is its own outcome
    rather than a deletion, because "you were asked and then the job changed" is
    a fact about the loop worth keeping.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)

            await confirmation.request(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                policy=await _policy(session, tenant_id=tenant_id),
                now=instant(8),
            )

            windows = await _windows(session, tenant_id=tenant_id, work_order_id=work_order_id)
            outcomes = [window.outcome for window in windows]
            assert outcomes.count(ClosureOutcome.SUPERSEDED.value) == 2
            assert outcomes.count(ClosureOutcome.PENDING.value) == 2
            live = await confirmation.pending_for_device(
                session,
                tenant_id=tenant_id,
                device_fingerprint=device_fingerprint(0),
                now=instant(8),
            )
            assert len(live) == 1


# ---------------------------------------------------------------------------
# Answering it
# ---------------------------------------------------------------------------


async def test_a_citizen_confirmation_closes_the_job_and_is_not_auto_confirmed(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """**Gate clause 3, the citizen-confirmed half.**

    ``auto_confirmed`` is ``False`` and not ``None``: the column is three-state
    on purpose, and a real confirmation has to be positively recorded as one.
    If it were left null and only the auto path wrote ``True``, every
    department-closed job in the table would read as a citizen confirmation.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)

            answer = await confirmation.respond(
                session,
                tenant_id=tenant_id,
                confirmation_id=asked.confirmation_ids[0],
                device_fingerprint=device_fingerprint(0),
                confirmed=True,
                policy=await _policy(session, tenant_id=tenant_id),
                now=instant(8),
            )

            assert answer.outcome == ClosureOutcome.CONFIRMED.value
            assert answer.decided_work_order is True
            assert answer.work_order_status == CLOSED

            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == CLOSED
            assert order.auto_confirmed is False
            assert order.closed_at == instant(8)

            payload = (
                await session.execute(
                    select(Event.payload).where(
                        Event.tenant_id == tenant_id,
                        Event.entity_id == work_order_id,
                        Event.event_type == "citizen_confirmed",
                    )
                )
            ).scalar_one()
            assert payload["auto_confirmed"] is False

            closures = await _closure_outcomes(session, tenant_id=tenant_id, cluster_id=cluster_id)
            confirmed = [row for row in closures if row["outcome"] == "confirmed"]
            assert len(confirmed) == 2, "one per report in the cluster"
            assert {row["auto_confirmed"] for row in confirmed} == {False}

            statuses = (
                (
                    await session.execute(
                        select(Complaint.status).where(
                            Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert set(statuses) == {ComplaintStatus.CLOSED.value}


async def test_a_second_confirmation_is_recorded_and_does_not_close_the_job_twice(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """The second reporter's answer counts, and it is told the truth about it.

    ``decided_work_order`` is ``False``, so a client cannot show "thank you,
    this is now closed" to somebody whose answer changed nothing. The window is
    still recorded as confirmed — two citizens agreeing is a different fact from
    one — and no second ``citizen_confirmed`` event is appended, because the job
    was closed once.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)
            policy = await _policy(session, tenant_id=tenant_id)
            for index in range(2):
                answer = await confirmation.respond(
                    session,
                    tenant_id=tenant_id,
                    confirmation_id=asked.confirmation_ids[index],
                    device_fingerprint=device_fingerprint(index),
                    confirmed=True,
                    policy=policy,
                    now=instant(8 + index),
                )
                assert answer.decided_work_order is (index == 0)

            windows = await _windows(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert {window.outcome for window in windows} == {ClosureOutcome.CONFIRMED.value}
            events = (
                await session.execute(
                    select(Event.id).where(
                        Event.tenant_id == tenant_id,
                        Event.entity_id == work_order_id,
                        Event.event_type == "citizen_confirmed",
                    )
                )
            ).all()
            assert len(events) == 1


async def test_a_dispute_reopens_the_job_even_after_somebody_else_confirmed(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """**The asymmetry, which is the point of the whole loop.**

    One reporter confirms and the job closes. A second reporter, standing in
    front of the same road, disputes — and the job reopens. Agreement is cheap
    and disagreement is the signal: a loop that treated the first "yes" as
    settling the matter would be a loop a contractor could pass by finding one
    agreeable citizen out of forty.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)
            policy = await _policy(session, tenant_id=tenant_id)
            await confirmation.respond(
                session,
                tenant_id=tenant_id,
                confirmation_id=asked.confirmation_ids[0],
                device_fingerprint=device_fingerprint(0),
                confirmed=True,
                policy=policy,
                now=instant(8),
            )
            assert (
                await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            ).status == CLOSED

            answer = await confirmation.respond(
                session,
                tenant_id=tenant_id,
                confirmation_id=asked.confirmation_ids[1],
                device_fingerprint=device_fingerprint(1),
                confirmed=False,
                reason="the patch washed out in the first rain",
                policy=policy,
                now=instant(9),
            )

            assert answer.outcome == ClosureOutcome.DISPUTED.value
            assert answer.decided_work_order is True
            assert answer.work_order_status == IN_PROGRESS

            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == IN_PROGRESS
            assert order.dispute_reason == "the patch washed out in the first rain"
            assert order.disputed_at == instant(9)

            outcomes = [
                row["outcome"]
                for row in await _closure_outcomes(
                    session, tenant_id=tenant_id, cluster_id=cluster_id
                )
            ]
            assert outcomes.count("confirmed") == 2
            assert outcomes.count("disputed") == 2
            assert outcomes.count("reopened") == 2

            actions = (
                (
                    await session.execute(
                        select(Event.payload).where(
                            Event.tenant_id == tenant_id,
                            Event.entity_id == work_order_id,
                            Event.event_type == "work_order_transitioned",
                        )
                    )
                )
                .scalars()
                .all()
            )
            reopen = [row for row in actions if row["action"] == "reopen"]
            assert len(reopen) == 1
            assert "citizen dispute" in reopen[0]["reason"]


async def test_a_dispute_needs_a_reason_and_a_confirmation_does_not(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """The one place this loop demands words, and why it is this one.

    A dispute sends a crew back out and is what a contractor answers under
    §6.5's appeal path. "No" with no stated cause cannot be acted on by a
    department or contested by the firm it is about. "Yes" needs nothing: the
    photographs are already on the chain.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)
            policy = await _policy(session, tenant_id=tenant_id)

            with pytest.raises(ClosureValidationError) as refusal:
                await confirmation.respond(
                    session,
                    tenant_id=tenant_id,
                    confirmation_id=asked.confirmation_ids[0],
                    device_fingerprint=device_fingerprint(0),
                    confirmed=False,
                    reason="   ",
                    policy=policy,
                    now=instant(8),
                )
            assert "needs a reason" in str(refusal.value)

            # The window is untouched, so the citizen can answer properly.
            windows = await _windows(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert {window.outcome for window in windows} == {ClosureOutcome.PENDING.value}


@pytest.mark.parametrize(
    "case", ["unknown id", "another device", "already answered", "expired window"]
)
async def test_every_unanswerable_window_raises_the_same_error(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
    case: str,
) -> None:
    """Four different reasons, one indistinguishable refusal. Deliberately.

    This is the one surface an unauthenticated caller can probe with a guessed
    identifier. An error that distinguished "wrong device" from "already
    answered" would turn it into an oracle for which addresses in a city have
    had work done — which is a map of who is away from home, assembled from a
    404.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)
            policy = await _policy(session, tenant_id=tenant_id)

            confirmation_id = asked.confirmation_ids[0]
            fingerprint = device_fingerprint(0)
            when = instant(8)
            if case == "unknown id":
                confirmation_id = uuid.uuid4()
            elif case == "another device":
                fingerprint = device_fingerprint(1)
            elif case == "already answered":
                await confirmation.respond(
                    session,
                    tenant_id=tenant_id,
                    confirmation_id=confirmation_id,
                    device_fingerprint=fingerprint,
                    confirmed=True,
                    policy=policy,
                    now=instant(8),
                )
            else:
                when = asked.expires_at + timedelta(seconds=1)

            with pytest.raises(ConfirmationNotFoundError) as refusal:
                await confirmation.respond(
                    session,
                    tenant_id=tenant_id,
                    confirmation_id=confirmation_id,
                    device_fingerprint=fingerprint,
                    confirmed=True,
                    policy=policy,
                    now=when,
                )

            assert "does not say which" in str(refusal.value)


async def test_a_device_sees_only_its_own_unexpired_questions(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """The listing is scoped in the statement, and expiry is honoured ahead of the sweep.

    A citizen shown a question whose answer the next Beat tick will overwrite
    has been lied to by a few minutes of scheduling. The window is the promise;
    the sweep is only how it is kept.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=3
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)

            mine = await confirmation.pending_for_device(
                session,
                tenant_id=tenant_id,
                device_fingerprint=device_fingerprint(1),
                now=instant(8),
            )
            assert [row.id for row in mine] == [asked.confirmation_ids[1]]

            after_expiry = await confirmation.pending_for_device(
                session,
                tenant_id=tenant_id,
                device_fingerprint=device_fingerprint(1),
                now=asked.expires_at + timedelta(seconds=1),
            )
            assert after_expiry == []

            stranger = await confirmation.pending_for_device(
                session,
                tenant_id=tenant_id,
                device_fingerprint="device-99-" + "0" * 20,
                now=instant(8),
            )
            assert stranger == []


# ---------------------------------------------------------------------------
# Not answering it
# ---------------------------------------------------------------------------


async def test_silence_auto_confirms_and_stays_visibly_unconfirmed(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """**Gate clause 3, the auto-confirmed half — and the clause's whole reason.**

    Nobody answers, the window closes, and the job closes with
    ``auto_confirmed`` **true** on the event, on the projection and on every
    report's chain. The outcome on the window is ``auto_confirmed`` and not
    ``confirmed``, so a query counting confirmations cannot accidentally include
    silence. That accident is the one §44 exists to prevent.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)
            policy = await _policy(session, tenant_id=tenant_id)

            result = await confirmation.sweep(
                session,
                now=asked.expires_at + timedelta(minutes=1),
                policy_for=lambda _tenant: _as_awaitable(policy),
            )

            assert result.scanned == 2
            assert result.closed == 1, "one job, closed once, however many windows expired"

            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == CLOSED
            assert order.auto_confirmed is True

            windows = await _windows(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert {window.outcome for window in windows} == {ClosureOutcome.AUTO_CONFIRMED.value}
            assert ClosureOutcome.CONFIRMED.value not in {window.outcome for window in windows}

            payload = (
                await session.execute(
                    select(Event.payload).where(
                        Event.tenant_id == tenant_id,
                        Event.entity_id == work_order_id,
                        Event.event_type == "citizen_confirmed",
                    )
                )
            ).scalar_one()
            assert payload["auto_confirmed"] is True
            assert payload["confirmed_by"] is None

            closures = [
                row
                for row in await _closure_outcomes(
                    session, tenant_id=tenant_id, cluster_id=cluster_id
                )
                if row["outcome"] == "confirmed"
            ]
            assert {row["auto_confirmed"] for row in closures} == {True}


async def test_a_tenant_that_declines_auto_confirmation_gets_a_job_left_open(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """``auto_confirm_unconfirmed = false`` is a real choice, not a no-op.

    The window expires, the sweep skips it, and the job stays in
    ``pending_verification`` — visible in a queue where somebody can act on it,
    rather than quietly counted as a success. The window is left ``pending``
    rather than marked anything, because nothing happened to it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1, auto_confirm_unconfirmed=False
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)
            policy = await _policy(session, tenant_id=tenant_id)
            assert policy.auto_confirm_unconfirmed is False

            result = await confirmation.sweep(
                session,
                now=asked.expires_at + timedelta(minutes=1),
                policy_for=lambda _tenant: _as_awaitable(policy),
            )

            assert result.scanned == 1
            assert result.closed == 0
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == PENDING_VERIFICATION
            assert order.auto_confirmed is None
            windows = await _windows(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert {window.outcome for window in windows} == {ClosureOutcome.PENDING.value}


async def test_the_sweep_leaves_an_unexpired_window_alone(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """The window means what it says: four hours is four hours.

    Worth its own test because the sweep's comparison is ``<=`` against a
    column, and an off-by-one in the other direction would auto-confirm every
    open question on the first Beat tick — which is a silent, irreversible mass
    closure rather than a visible failure.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=work_order_id)
            policy = await _policy(session, tenant_id=tenant_id)

            result = await confirmation.sweep(
                session,
                now=asked.expires_at - timedelta(seconds=1),
                policy_for=lambda _tenant: _as_awaitable(policy),
            )

            assert result.scanned == 0
            assert (
                await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            ).status == PENDING_VERIFICATION


async def test_the_sweep_refuses_a_naive_instant(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A tz-naive ``now`` would auto-confirm everything or nothing by locale.

    Compared against ``timestamptz`` columns in the worker container's zone,
    which is an environment variable away from being hours out. Refused at the
    boundary rather than defended against in the arithmetic, because the right
    value exists and the caller has it.
    """
    from datetime import datetime

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            with pytest.raises(ValueError) as refusal:
                await confirmation.sweep(
                    session,
                    # The point of the test: a naive clock is refused.
                    now=datetime(2026, 12, 4, 12, 0),  # noqa: DTZ001
                    policy_for=lambda _tenant: _as_awaitable(ClosurePolicy()),
                )

            assert "timezone-aware" in str(refusal.value)


async def test_an_auto_confirmed_closure_is_distinguishable_from_a_real_one(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """**Gate clause 3, as the comparison the clause actually asks for.**

    Two jobs, identical in every way except how they ended: one a citizen
    confirmed, one nobody answered. Both are ``closed``. Everything a
    dashboard, an API response or a contractor's rating could read them through
    has to keep them apart — so this test asserts the difference on the
    projected column, the window's outcome, the work-order event and the
    report's own event, which are the four places the fact is stored.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            confirmed_id, confirmed_cluster, org = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            policy = await _policy(session, tenant_id=tenant_id)
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=confirmed_id)
            await confirmation.respond(
                session,
                tenant_id=tenant_id,
                confirmation_id=asked.confirmation_ids[0],
                device_fingerprint=device_fingerprint(0),
                confirmed=True,
                policy=policy,
                now=instant(8),
            )

            silent_id, silent_cluster, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1, org=org
            )
            silent_window = await _ask(session, tenant_id=tenant_id, work_order_id=silent_id)
            await confirmation.sweep(
                session,
                now=silent_window.expires_at + timedelta(minutes=1),
                policy_for=lambda _tenant: _as_awaitable(policy),
            )

            confirmed = await _order(session, tenant_id=tenant_id, work_order_id=confirmed_id)
            silent = await _order(session, tenant_id=tenant_id, work_order_id=silent_id)

            assert confirmed.status == silent.status == CLOSED
            assert confirmed.auto_confirmed is False
            assert silent.auto_confirmed is True

            assert [
                window.outcome
                for window in await _windows(
                    session, tenant_id=tenant_id, work_order_id=confirmed_id
                )
            ] == [ClosureOutcome.CONFIRMED.value]
            assert [
                window.outcome
                for window in await _windows(session, tenant_id=tenant_id, work_order_id=silent_id)
            ] == [ClosureOutcome.AUTO_CONFIRMED.value]

            for cluster_id, expected in ((confirmed_cluster, False), (silent_cluster, True)):
                rows = [
                    row
                    for row in await _closure_outcomes(
                        session, tenant_id=tenant_id, cluster_id=cluster_id
                    )
                    if row["outcome"] == "confirmed"
                ]
                assert {row["auto_confirmed"] for row in rows} == {expected}


# ---------------------------------------------------------------------------
# What the socket is told
# ---------------------------------------------------------------------------


class _Socket:
    """Stands in for the Redis channel and keeps what the relay published.

    The transport is not under test; what reaches a publish is.
    ``test_outbox_relay.RecordingChannel`` makes the same choice for the same
    reason.
    """

    def __init__(self) -> None:
        self.published: list[tuple[uuid.UUID, dict[str, Any]]] = []

    async def publish(self, tenant_id: uuid.UUID, envelope: dict[str, Any]) -> int:
        self.published.append((tenant_id, envelope))
        return 1


async def _relayed(
    sessions: async_sessionmaker[AsyncSession], *, tenant_id: uuid.UUID
) -> list[dict[str, Any]]:
    """Every envelope the relay publishes for this tenant, in cursor order.

    The relay serves the whole deployment, so it also drains whatever earlier
    tests left pending. Only this tenant's envelopes are kept.
    """
    socket = _Socket()
    async with sessions() as session, session.begin():
        while (await drain_once(session, socket)).published:  # type: ignore[arg-type]
            pass
    return [envelope for tenant, envelope in socket.published if tenant == tenant_id]


async def _reports(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_id: uuid.UUID
) -> set[str]:
    rows = await session.execute(
        select(Complaint.id).where(
            Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id
        )
    )
    return {str(complaint_id) for complaint_id in rows.scalars().all()}


async def test_each_report_hears_how_its_own_closure_ended(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """ADR-0081, asserted on what the relay hands the socket.

    A figure that follows one report knows that report's handle, and
    ``citizen_confirmed`` names the work order, so the figure can only hear the
    closure on the report's own chain. Before ADR-0081 that envelope arrived
    empty. Two jobs go through the real writer and the real relay, one answered
    and one left to expire, and every report in each cluster is told which: on
    its own handle, with ``auto_confirmed`` and nothing else, at the same instant as
    the job's ``citizen_confirmed``. That shared timestamp is the pairing the ADR
    says the stream exposed before this field did.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            answered_job, answered_cluster, org = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            policy = await _policy(session, tenant_id=tenant_id)
            asked = await _ask(session, tenant_id=tenant_id, work_order_id=answered_job)
            await confirmation.respond(
                session,
                tenant_id=tenant_id,
                confirmation_id=asked.confirmation_ids[0],
                device_fingerprint=device_fingerprint(0),
                confirmed=True,
                policy=policy,
                now=instant(8),
            )

            silent_job, silent_cluster, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1, org=org
            )
            window = await _ask(session, tenant_id=tenant_id, work_order_id=silent_job)
            await confirmation.sweep(
                session,
                now=window.expires_at + timedelta(minutes=1),
                policy_for=lambda _tenant: _as_awaitable(policy),
            )

            reports = {
                cluster: await _reports(session, tenant_id=tenant_id, cluster_id=cluster)
                for cluster in (answered_cluster, silent_cluster)
            }

    relayed = await _relayed(sessions, tenant_id=tenant_id)
    closed_jobs = {
        envelope["entity_id"]: envelope
        for envelope in relayed
        if envelope["event_type"] == "citizen_confirmed"
    }

    for job, cluster, ending in (
        (answered_job, answered_cluster, False),
        (silent_job, silent_cluster, True),
    ):
        closed = closed_jobs[str(job)]
        assert closed["entity_type"] == "work_order"
        assert closed["payload"] == {"auto_confirmed": ending}

        assert reports[cluster], "the fixture filed no report"
        for report in reports[cluster]:
            told = [
                envelope
                for envelope in relayed
                if envelope["event_type"] == "complaint_closure_recorded"
                and envelope["entity_id"] == report_handle(uuid.UUID(report))
            ]
            assert {envelope["entity_type"] for envelope in told} == {"complaint"}
            # `verified` first, which is no ending, and then the ending itself.
            assert [envelope["payload"] for envelope in told] == [
                {"auto_confirmed": None},
                {"auto_confirmed": ending},
            ], report
            assert told[-1]["timestamp"] == closed["timestamp"]
            assert str(job) not in json.dumps(told)


async def _as_awaitable(policy: ClosurePolicy) -> ClosurePolicy:
    """``sweep``'s ``policy_for`` is async; these tests have the policy in hand."""
    return policy
