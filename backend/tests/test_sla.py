"""§27.2 SLA computation and escalation — Phase 12's remaining two gate clauses.

- *SLA escalation fires within one sweep interval of the deadline,
  clock-controlled.*
- *Holiday and monsoon windows measurably shift deadlines as configured.*

**"Clock-controlled" is the load-bearing phrase and it shapes this whole file.**
``sweep`` takes ``now`` as an argument, so every test here stands at an instant it
chose. Nothing sleeps. A test that waited for a real deadline would either be
slow or pass on a fast machine and fail on a loaded one, which for an escalation
sweep is the worst kind of flake: it goes green exactly when the system is idle
and red exactly when it is busy.

**"Measurably shift" is the other one.** It is not enough that a holiday changes
the result — the test has to show the *same* budget producing a *different*
deadline because of a configured window, and show the event recording which
window did it. §6.1: prove, don't log.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.control_plane.calendars import (
    DayException,
    WorkingWeek,
    resolve_deadline,
)
from nemesis.db.models.event import Event
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import EntityType, WorkOrderStatus
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.sla.sweep import APPROACHING, BREACHED, SWEEP_BATCH_SIZE, sweep
from nemesis.tenancy.context import tenant_scope
from tests.conftest import postgres_required
from tests.dedup_fixtures import BASE, make_cluster

pytestmark = [postgres_required, pytest.mark.integration]

#: A Monday 09:00 UTC, so weekday arithmetic below is readable.
MONDAY = datetime(2026, 5, 4, 9, 0, tzinfo=UTC)

#: Nine-to-five, Monday to Friday. Weekday numbering is ISO (Monday = 1).
OFFICE_HOURS = {day: ((time(9, 0), time(17, 0)),) for day in range(1, 6)}


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    yield
    from nemesis.flags import close_flags

    await close_flags()


# ---------------------------------------------------------------------------
# Gate clause 4 — holiday and monsoon windows measurably shift deadlines
# ---------------------------------------------------------------------------


def _office(exceptions: tuple[DayException, ...] = ()) -> WorkingWeek:
    return WorkingWeek(timezone="UTC", windows=OFFICE_HOURS, exceptions=exceptions)


def test_a_continuous_calendar_spends_the_budget_as_wall_clock() -> None:
    """The baseline the other cases are measured against.

    §27.2's table states plain durations, and a tenant that has configured no
    working hours gets exactly what the table says.
    """
    week = WorkingWeek(timezone="UTC", is_continuous=True)

    deadline = resolve_deadline(week=week, start=MONDAY, budget=timedelta(hours=8))

    assert deadline.due_at == MONDAY + timedelta(hours=8)
    assert deadline.adjustments == ()


def test_working_hours_push_a_deadline_past_the_weekend() -> None:
    """**Gate clause 4, the working-week half.**

    Sixteen working hours from Monday 09:00 is Tuesday 17:00 on a nine-to-five
    week, not Monday 25:00. This is the case a department disputing a deadline is
    usually actually disputing.
    """
    deadline = resolve_deadline(week=_office(), start=MONDAY, budget=timedelta(hours=16))

    assert deadline.due_at == datetime(2026, 5, 5, 17, 0, tzinfo=UTC)


def test_a_declared_holiday_moves_the_deadline_and_nothing_else_does() -> None:
    """**Gate clause 4, the holiday half.**

    The same budget, the same week, the same start — one `CalendarException`
    marked non-working. The deadline must move by exactly the working time that
    day would have supplied.
    """
    without = resolve_deadline(week=_office(), start=MONDAY, budget=timedelta(hours=16))
    holiday = DayException(
        starts_on=date(2026, 5, 5),
        ends_on=date(2026, 5, 5),
        is_working=False,
        sla_multiplier=None,
        label="Labour Day",
    )

    with_holiday = resolve_deadline(
        week=_office((holiday,)), start=MONDAY, budget=timedelta(hours=16)
    )

    assert without.due_at == datetime(2026, 5, 5, 17, 0, tzinfo=UTC)
    # Tuesday is gone, so the second eight hours are spent on Wednesday.
    assert with_holiday.due_at == datetime(2026, 5, 6, 17, 0, tzinfo=UTC)
    assert with_holiday.due_at > without.due_at


def test_a_monsoon_multiplier_stretches_the_budget_and_names_itself() -> None:
    """**Gate clause 4, the seasonal half — and §6.1's *prove, don't log*.**

    A multiplier makes each working minute count for less, so the same budget
    takes longer in wall time. The adjustment has to come back *labelled*: a
    department told "this was due Thursday" can ask why, and "a 1.5x monsoon
    window applied" is an answer, while a bare instant is not.
    """
    monsoon = DayException(
        starts_on=date(2026, 5, 4),
        ends_on=date(2026, 5, 8),
        is_working=True,
        sla_multiplier=Decimal("1.500"),
        label="Monsoon",
    )

    plain = resolve_deadline(week=_office(), start=MONDAY, budget=timedelta(hours=8))
    stretched = resolve_deadline(week=_office((monsoon,)), start=MONDAY, budget=timedelta(hours=8))

    assert stretched.due_at > plain.due_at
    assert dict(stretched.adjustments) == {"Monsoon": Decimal("1.500")}
    # Eight hours of budget at 1.5x is twelve working hours, which on a
    # nine-to-five week is Monday's eight plus four of Tuesday's.
    assert stretched.due_at == datetime(2026, 5, 5, 13, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Gate clause 3 — escalation within one sweep interval, clock-controlled
# ---------------------------------------------------------------------------

#: The Beat interval the schedule actually uses. The gate clause is a claim
#: about this number, so it is named rather than written as 60 in an assertion.
SWEEP_INTERVAL = timedelta(seconds=60)


async def _work_order(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    deadline: datetime | None,
    escalate_at: datetime | None,
    status: str = WorkOrderStatus.CREATED.value,
    started_at: datetime | None = None,
) -> uuid.UUID:
    """A work order with its SLA already assigned, through the event path.

    Through ``sla_assigned`` rather than an inline column write, so the sweep is
    reading what the routing stage would actually have produced — including the
    projection the projector derives.
    """
    cluster_id = await make_cluster(session, tenant_id=tenant_id)
    work_order_id = uuid.uuid4()
    from nemesis.events.store import EventStore

    store = EventStore(session)
    with tenant_scope(tenant_id):
        await store.append(
            entity_id=work_order_id,
            event_type="work_order_created",
            payload={
                "cluster_id": str(cluster_id),
                "department_id": None,
                "routing_rule_id": "test_rule",
                "policy_version": "routing_rules@1",
            },
            tenant_id=tenant_id,
            occurred_at=BASE,
        )
        if deadline is not None and escalate_at is not None:
            start = started_at or (deadline - timedelta(hours=48))
            await store.append(
                entity_id=work_order_id,
                event_type="sla_assigned",
                payload={
                    "response_deadline": (start + timedelta(hours=8)).isoformat(),
                    "resolution_deadline": deadline.isoformat(),
                    "escalate_at": escalate_at.isoformat(),
                    "started_at": start.isoformat(),
                    "response_hours": 8.0,
                    "resolution_hours": 48.0,
                    "escalate_at_fraction": 0.75,
                    "policy_version": "sla_matrix@1",
                    "calendar_code": None,
                    "severity_tier": "urgent",
                    "adjustments": {},
                    "reason": "initial",
                },
                tenant_id=tenant_id,
                occurred_at=BASE,
            )
        projection = await replay_entity(
            session, tenant_id=tenant_id, entity_type="work_order", entity_id=work_order_id
        )
        await write_projection(session, tenant_id=tenant_id, result=projection)
    if status != WorkOrderStatus.CREATED.value:
        await session.execute(
            update(WorkOrder)
            .where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
            .values(status=status)
        )
    await session.flush()
    return work_order_id


async def _escalations(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> list[str]:
    async with sessions() as session:
        rows = await session.execute(
            select(Event.event_type)
            .where(
                Event.tenant_id == tenant_id,
                Event.entity_id == work_order_id,
                Event.entity_type == EntityType.WORK_ORDER.value,
                Event.event_type == "sla_escalated",
            )
            .order_by(Event.sequence)
        )
        return [str(row[0]) for row in rows.all()]


async def test_a_breach_escalates_within_one_sweep_interval(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**Phase 12 gate clause 3.**

    The deadline passes; the next sweep — one interval later — escalates it, and
    reports a lateness inside that interval. No sleeping: the sweep is handed the
    instant it stands at.
    """
    deadline = MONDAY + timedelta(hours=48)
    async with sessions() as session:
        work_order_id = await _work_order(
            session,
            tenant_id=tenant_id,
            deadline=deadline,
            escalate_at=deadline - timedelta(hours=12),
        )
        await session.commit()

    # One sweep interval after the deadline, which is the worst case for a
    # schedule that ticks every `SWEEP_INTERVAL`.
    now = deadline + SWEEP_INTERVAL
    async with sessions() as session:
        result = await sweep(session, now=now)
        await session.commit()

    assert result.breached == 1
    assert result.approaching == 0
    escalated = result.escalated[0]
    assert escalated.work_order_id == work_order_id
    assert escalated.kind == BREACHED
    assert escalated.lateness_seconds <= SWEEP_INTERVAL.total_seconds()
    assert await _escalations(sessions, tenant_id, work_order_id) == ["sla_escalated"]


async def test_nothing_escalates_before_its_warning_instant(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The other half of a clock-controlled claim.

    A sweep standing one second before the warning must do nothing — otherwise
    the test above would pass against a sweep that escalates everything.
    """
    deadline = MONDAY + timedelta(hours=48)
    warning = deadline - timedelta(hours=12)
    async with sessions() as session:
        work_order_id = await _work_order(
            session, tenant_id=tenant_id, deadline=deadline, escalate_at=warning
        )
        await session.commit()

    async with sessions() as session:
        result = await sweep(session, now=warning - timedelta(seconds=1))
        await session.commit()

    assert result.escalated == ()
    assert await _escalations(sessions, tenant_id, work_order_id) == []


async def test_the_warning_fires_before_the_deadline_as_its_own_kind(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """§27.2's early warning: there is still time, which is a different thing to
    be woken by than a breach."""
    deadline = MONDAY + timedelta(hours=48)
    warning = deadline - timedelta(hours=12)
    async with sessions() as session:
        work_order_id = await _work_order(
            session, tenant_id=tenant_id, deadline=deadline, escalate_at=warning
        )
        await session.commit()

    async with sessions() as session:
        result = await sweep(session, now=warning + SWEEP_INTERVAL)
        await session.commit()

    assert result.approaching == 1
    assert result.breached == 0
    assert result.escalated[0].kind == APPROACHING
    assert await _escalations(sessions, tenant_id, work_order_id) == ["sla_escalated"]


async def test_a_breach_wins_over_a_warning_when_both_are_due(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """By the time a sweep sees a passed deadline, saying "approaching" would be
    worse than saying nothing."""
    deadline = MONDAY + timedelta(hours=48)
    async with sessions() as session:
        await _work_order(
            session,
            tenant_id=tenant_id,
            deadline=deadline,
            escalate_at=deadline - timedelta(hours=12),
        )
        await session.commit()

    async with sessions() as session:
        result = await sweep(session, now=deadline + timedelta(hours=5))
        await session.commit()

    assert result.escalated[0].kind == BREACHED


async def test_a_second_sweep_does_not_re_escalate(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Otherwise one breach becomes an hourly alert stream until somebody closes
    the job — which is how an escalation stops being read."""
    deadline = MONDAY + timedelta(hours=48)
    async with sessions() as session:
        work_order_id = await _work_order(
            session,
            tenant_id=tenant_id,
            deadline=deadline,
            escalate_at=deadline - timedelta(hours=12),
        )
        await session.commit()

    async with sessions() as session:
        await sweep(session, now=deadline + SWEEP_INTERVAL)
        await session.commit()
    async with sessions() as session:
        again = await sweep(session, now=deadline + timedelta(hours=3))
        await session.commit()

    assert again.escalated == ()
    assert await _escalations(sessions, tenant_id, work_order_id) == ["sla_escalated"]


async def test_a_closed_work_order_never_escalates(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A finished job that happened to finish late is history, not an alert."""
    deadline = MONDAY + timedelta(hours=48)
    async with sessions() as session:
        work_order_id = await _work_order(
            session,
            tenant_id=tenant_id,
            deadline=deadline,
            escalate_at=deadline - timedelta(hours=12),
            status=WorkOrderStatus.CLOSED.value,
        )
        await session.commit()

    async with sessions() as session:
        result = await sweep(session, now=deadline + timedelta(days=7))
        await session.commit()

    assert result.escalated == ()
    assert await _escalations(sessions, tenant_id, work_order_id) == []


async def test_a_work_order_with_no_sla_is_not_swept(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A job routed before an SLA matrix existed has no deadline to breach.

    It must not be escalated and must not crash the sweep — the predicate is on
    the instants being set, not on the work order existing.
    """
    async with sessions() as session:
        await _work_order(session, tenant_id=tenant_id, deadline=None, escalate_at=None)
        await session.commit()

    async with sessions() as session:
        result = await sweep(session, now=MONDAY + timedelta(days=30))
        await session.commit()

    assert result.scanned == 0


async def test_a_naive_clock_is_refused(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A naive instant compared against timestamptz would escalate everything or
    nothing depending on the container's zone."""
    async with sessions() as session:
        with pytest.raises(ValueError, match="timezone-aware"):
            await sweep(session, now=datetime(2026, 5, 4, 9, 0))  # noqa: DTZ001


async def test_the_batch_cap_takes_the_most_overdue_first(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """When the cap binds, a sweep that escalated an arbitrary page would leave
    the oldest breach un-alerted for as long as the backlog lasted."""
    async with sessions() as session:
        oldest = await _work_order(
            session,
            tenant_id=tenant_id,
            deadline=MONDAY,
            escalate_at=MONDAY - timedelta(hours=1),
        )
        await _work_order(
            session,
            tenant_id=tenant_id,
            deadline=MONDAY + timedelta(days=1),
            escalate_at=MONDAY,
        )
        await session.commit()

    async with sessions() as session:
        result = await sweep(session, now=MONDAY + timedelta(days=5), limit=1)
        await session.commit()

    assert result.scanned == 1
    assert result.escalated[0].work_order_id == oldest


def test_the_sweep_batch_size_is_declared() -> None:
    """A cap, not an unbounded scan: the first sweep after a day of downtime
    would otherwise append tens of thousands of events in one transaction."""
    assert SWEEP_BATCH_SIZE > 0
