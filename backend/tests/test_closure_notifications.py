"""§21.1's notification fallback chain — "a notification failure never blocks".

That requirement is the whole design, so the tests are about what *cannot*
happen rather than about what does:

* ``enqueue`` makes no network call and cannot raise for a transport reason, so
  a closure that commits has its notification recorded and a closure that rolls
  back has nobody notified. Asserted by registering a provider that always
  raises and showing that the closure path does not notice it exists.
* ``deliver`` runs the hops in the policy's order, records every attempt, and
  stops at the first that accepts. A hop that raises is a recorded ``failed``,
  not an exception.
* A deployment with no transport records ``unavailable``, not ``failed``. The
  distinction is load bearing: a metric that collapsed them would show a
  permanent 100% push failure rate and teach a city to ignore the alert.
* Delivery is idempotent on a delivered row, because a redelivered Celery task
  must not push a citizen the same question twice.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.closure import confirmation, notifications
from nemesis.closure.errors import NotificationError
from nemesis.db.models.closure import CitizenNotification
from nemesis.db.models.complaint import Complaint
from nemesis.domain.lifecycle import NotificationChannel, NotificationState
from nemesis.policy.resolver import RESOLVER
from nemesis.tenancy.context import tenant_scope
from tests.closure_fixtures import device_fingerprint, redacted_root, verified_work_order
from tests.conftest import postgres_required
from tests.workflow_fixtures import instant

__all__ = ["redacted_root"]

pytestmark = [postgres_required, pytest.mark.integration]

PUSH = NotificationChannel.PUSH
SMS = NotificationChannel.SMS
IN_APP = NotificationChannel.IN_APP


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    """See ``test_dedup_stage.stage_environment`` for why this is autouse."""
    yield
    from nemesis.flags import close_flags

    await close_flags()


@pytest.fixture(autouse=True)
def no_providers() -> Iterator[None]:
    """Start and end every test with an empty provider registry.

    Autouse because a provider left registered by one test is a transport the
    next test did not ask for, and the failure it produces ("push succeeded?")
    is the kind that is debugged in the wrong file.
    """
    notifications.reset_providers()
    yield
    notifications.reset_providers()


async def _rows(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> list[CitizenNotification]:
    session.expire_all()
    return list(
        (
            await session.execute(
                select(CitizenNotification)
                .where(
                    CitizenNotification.tenant_id == tenant_id,
                    CitizenNotification.work_order_id == work_order_id,
                )
                .order_by(CitizenNotification.created_at, CitizenNotification.id)
            )
        )
        .scalars()
        .all()
    )


async def _enqueue_one(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_id: uuid.UUID
) -> CitizenNotification:
    complaint_id = (
        await session.execute(
            select(Complaint.id)
            .where(Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id)
            .order_by(Complaint.reported_at)
            .limit(1)
        )
    ).scalar_one()
    return await notifications.enqueue(
        session,
        tenant_id=tenant_id,
        complaint_id=complaint_id,
        work_order_id=None,
        kind=notifications.KIND_CLOSURE_VERIFIED,
        body={"work_order_id": None},
        now=instant(7),
    )


async def test_enqueue_records_a_pending_row_and_touches_no_transport(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """**The decoupling, as the only test that proves it.**

    A provider that raises on every call is registered for every channel, and
    then the closure path opens a confirmation window. If ``enqueue`` touched a
    transport, this test would fail with that provider's exception — and in
    production a push outage would roll back a verified repair.

    The rows come out ``pending``, with no attempts, because nothing has tried
    yet. The Beat sweep is what tries.
    """

    async def explode(_notification: CitizenNotification) -> None:
        raise RuntimeError("the push gateway is down, which must not matter here")

    for channel in NotificationChannel:
        notifications.register_provider(channel, explode)

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            await confirmation.request(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                policy=(await RESOLVER.closure_policy(session, tenant_id=tenant_id)).body,
                now=instant(7),
            )

            rows = await _rows(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert len(rows) == 2
            assert {row.state for row in rows} == {NotificationState.PENDING.value}
            assert all(row.attempts == [] for row in rows)
            assert all(row.delivered_channel is None for row in rows)


async def test_the_device_is_read_from_the_report_and_not_from_the_caller(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """There is no parameter that could redirect a citizen's notification.

    ``enqueue`` takes a complaint id and reads the fingerprint off the row, so
    no code path — and no caller with a bug — can address a message about one
    citizen's report to another citizen's device. Asserted against the signature
    as well as the behaviour, because the absence is the guarantee.
    """
    import inspect

    assert "device_fingerprint" not in inspect.signature(notifications.enqueue).parameters

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            _, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )

            row = await _enqueue_one(session, tenant_id=tenant_id, cluster_id=cluster_id)

            assert row.device_fingerprint == device_fingerprint(0)


async def test_enqueueing_about_a_report_that_is_not_there_is_a_programming_error(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``NotificationError``, and the message says which kind of failure it is.

    This cannot happen from a request — the complaint id comes from the
    cluster — so it is a caller bug rather than a delivery problem, and
    ``closure.errors`` explains why the two must stay distinguishable: "are
    crews submitting bad evidence or is our pipeline down" is otherwise
    unanswerable.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            with pytest.raises(NotificationError) as refusal:
                await notifications.enqueue(
                    session,
                    tenant_id=tenant_id,
                    complaint_id=uuid.uuid4(),
                    work_order_id=None,
                    kind=notifications.KIND_CLOSURE_VERIFIED,
                    body={},
                    now=instant(7),
                )

            assert "programming error" in str(refusal.value)


async def test_a_failing_hop_is_recorded_and_the_chain_continues(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """A transport that refuses is a ``failed`` attempt, not an exception.

    The blanket ``except Exception`` in ``_attempt`` is the module's whole
    promise: a provider is third-party code reaching a third-party network, and
    the one thing it must not be able to do is propagate into a transaction
    closing a work order. The in-app hop then ends the chain, which is why the
    row is ``delivered`` despite the push failing.
    """

    async def refuse(_notification: CitizenNotification) -> None:
        raise ConnectionError("no route to the push endpoint")

    notifications.register_provider(PUSH, refuse)

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            _, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            row = await _enqueue_one(session, tenant_id=tenant_id, cluster_id=cluster_id)

            result = await notifications.deliver(
                session,
                tenant_id=tenant_id,
                notification_id=row.id,
                channels=(PUSH, IN_APP),
                now=instant(8),
            )

            assert result.state == NotificationState.DELIVERED.value
            assert result.delivered_channel == IN_APP.value
            assert result.attempts == (
                (PUSH.value, notifications.RESULT_FAILED),
                (IN_APP.value, notifications.RESULT_DELIVERED),
            )


async def test_a_channel_with_no_provider_is_unavailable_and_not_failed(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """The distinction a dashboard lives or dies by.

    ``failed`` means a transport was tried and refused, which is an incident.
    ``unavailable`` means this deployment has no such transport, which is a
    roadmap item — SMS is marked ROADMAP in §21.1 and this product collects no
    phone numbers at all, so there is nowhere to send one. Collapsing them
    would put a permanent 100% failure rate on a graph.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            _, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            row = await _enqueue_one(session, tenant_id=tenant_id, cluster_id=cluster_id)

            result = await notifications.deliver(
                session,
                tenant_id=tenant_id,
                notification_id=row.id,
                channels=(PUSH, SMS, IN_APP),
                now=instant(8),
            )

            assert [outcome for _channel, outcome in result.attempts] == [
                notifications.RESULT_UNAVAILABLE,
                notifications.RESULT_UNAVAILABLE,
                notifications.RESULT_DELIVERED,
            ]
            assert result.delivered_channel == IN_APP.value


async def test_the_first_hop_that_accepts_ends_the_chain(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """A working push means no second message, in the policy's order.

    The order comes from the policy and not from this module, which is why the
    chain is passed in rather than read here — a tenant that removed a dead hop
    this morning should not have it attempted by a task enqueued last night.
    """
    seen: list[uuid.UUID] = []

    async def accept(notification: CitizenNotification) -> None:
        seen.append(notification.id)

    notifications.register_provider(PUSH, accept)

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            _, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            row = await _enqueue_one(session, tenant_id=tenant_id, cluster_id=cluster_id)

            result = await notifications.deliver(
                session,
                tenant_id=tenant_id,
                notification_id=row.id,
                channels=(PUSH, SMS, IN_APP),
                now=instant(8),
            )

            assert seen == [row.id]
            assert result.delivered_channel == PUSH.value
            assert len(result.attempts) == 1


async def test_a_chain_that_delivers_nothing_returns_exhausted_rather_than_raising(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """The shape the requirement asks for, exercised by removing the last hop.

    It cannot happen with a policy the validator accepts — the chain must end at
    ``in_app`` — so this test configures the impossible case on purpose. A
    function that raised here would, under any Celery retry policy, turn an
    undeliverable notification into a task that retries forever.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            _, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            row = await _enqueue_one(session, tenant_id=tenant_id, cluster_id=cluster_id)

            result = await notifications.deliver(
                session,
                tenant_id=tenant_id,
                notification_id=row.id,
                channels=(PUSH, SMS),
                now=instant(8),
            )

            assert result.state == NotificationState.EXHAUSTED.value
            assert result.delivered_channel is None
            assert len(result.attempts) == 2


async def test_delivery_is_idempotent_on_a_delivered_row(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """A redelivered Celery task must not ask a citizen the same question twice.

    The second call returns the recorded outcome without re-running the chain —
    asserted by counting the provider's calls, because a version that re-ran it
    and happened to produce the same row would pass a test that only compared
    results.
    """
    calls: list[uuid.UUID] = []

    async def accept(notification: CitizenNotification) -> None:
        calls.append(notification.id)

    notifications.register_provider(PUSH, accept)

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            _, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            row = await _enqueue_one(session, tenant_id=tenant_id, cluster_id=cluster_id)

            first = await notifications.deliver(
                session,
                tenant_id=tenant_id,
                notification_id=row.id,
                channels=(PUSH, IN_APP),
                now=instant(8),
            )
            second = await notifications.deliver(
                session,
                tenant_id=tenant_id,
                notification_id=row.id,
                channels=(PUSH, IN_APP),
                now=instant(9),
            )

            assert len(calls) == 1
            assert second.state == first.state
            assert second.delivered_channel == first.delivered_channel
            assert second.attempts == first.attempts


async def test_marking_read_is_scoped_to_the_device_and_returns_a_boolean(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """Another device cannot mark this one's message read, and gets no 404 either.

    Scoped in the statement, so possession of an id is not enough. A boolean
    rather than a raise because marking a message read has no consequence, and a
    404 here would be an enumeration oracle for nothing in return — the same
    argument ``respond``'s uniform refusal makes from the other direction.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            _, cluster_id, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            row = await _enqueue_one(session, tenant_id=tenant_id, cluster_id=cluster_id)

            assert (
                await notifications.mark_read(
                    session,
                    tenant_id=tenant_id,
                    notification_id=row.id,
                    device_fingerprint="device-99-" + "0" * 20,
                    now=instant(8),
                )
                is False
            )
            assert (
                await notifications.mark_read(
                    session,
                    tenant_id=tenant_id,
                    notification_id=row.id,
                    device_fingerprint=device_fingerprint(0),
                    now=instant(8),
                )
                is True
            )
            assert (
                await notifications.mark_read(
                    session,
                    tenant_id=tenant_id,
                    notification_id=uuid.uuid4(),
                    device_fingerprint=device_fingerprint(0),
                    now=instant(8),
                )
                is False
            )

            read_at = (
                await session.execute(
                    select(CitizenNotification.read_at).where(
                        CitizenNotification.tenant_id == tenant_id,
                        CitizenNotification.id == row.id,
                    )
                )
            ).scalar_one()
            assert read_at == instant(8)


async def test_the_body_carries_keys_and_not_sentences(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """§19's rule, asserted where it would be easiest to break.

    This row outlives the request that made it, so an English sentence
    persisted here stays English after the citizen switches locale. The backend
    sends a ``kind`` the browser renders; the four kinds are module constants so
    a typo is an import error rather than a message nobody can translate.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=1
            )
            await confirmation.request(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                policy=(await RESOLVER.closure_policy(session, tenant_id=tenant_id)).body,
                now=instant(7),
            )

            rows = await _rows(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert [row.kind for row in rows] == [notifications.KIND_CLOSURE_VERIFIED]
            assert all("." in row.kind for row in rows), "a dotted key, not a sentence"
            assert set(rows[0].body) == {
                "work_order_id",
                "confirmation_id",
                "expires_at",
                "window_hours",
            }
            # Identifiers and numbers, and nothing a translator would have to
            # own: no value in the body is prose.
            assert not [
                value for value in rows[0].body.values() if isinstance(value, str) and " " in value
            ]
