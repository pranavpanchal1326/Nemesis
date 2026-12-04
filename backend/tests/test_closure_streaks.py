"""§21.3's resolution streak — the number, and the thing it refuses to be.

The mechanic ships as a visible, device-scoped, computed-never-stored count and
**not** as the priority boost §21.3 also describes. ``closure/streaks.py`` makes
that argument at length; the tests here hold the two halves of it:

* the number is strict — it counts consecutive *citizen-confirmed,
  photo-verified* closures and breaks on anything else, including an
  auto-confirmed one and a report still open;
* the refusal is asserted, not trusted. ``scripts/check_closure_verification.py``
  is what proves no prioritising module imports this one, and
  ``test_phase15_wiring`` runs it. What this file adds is the reason that check
  has to exist: the streak is keyed on a resettable, self-asserted string, so a
  test shows that clearing it produces a new citizen with a streak of zero.

**Counting auto-confirmed closures would invert the signal**, which is the most
important assertion in the file. §21.3's claim to a citizen is "the things you
report get fixed". A report that closed because nobody answered the window is
not evidence of that to anybody — so counting it would make the retention
number strongest exactly where the product is performing worst.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.closure import confirmation, streaks
from nemesis.policy.documents import ClosurePolicy
from nemesis.policy.resolver import RESOLVER
from nemesis.tenancy.context import tenant_scope
from tests.closure_fixtures import device_fingerprint, redacted_root, verified_work_order
from tests.conftest import postgres_required
from tests.workflow_fixtures import Org, instant

__all__ = ["redacted_root"]

pytestmark = [postgres_required, pytest.mark.integration]

#: The device every test in this file follows. ``verified_work_order`` numbers a
#: cluster's reporters from zero, so report 0 of every cluster belongs to this
#: citizen — which is how one device accumulates a history across several jobs.
CITIZEN = device_fingerprint(0)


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


async def _report(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    org: Org | None,
    ending: str,
    hour: int,
) -> Org:
    """One report by ``CITIZEN``, taken to one of three endings.

    ``confirmed`` — verified and confirmed by the citizen; ``auto`` — verified,
    nobody answered, swept; ``open`` — verified and still waiting. Returns the
    org so the caller can reuse it: ``build_org`` is not idempotent per tenant.
    """
    work_order_id, _cluster_id, org = await verified_work_order(
        session,
        tenant_id=tenant_id,
        report_count=1,
        org=org,
        # Distinct report instants, in the order the calls are made: the streak
        # is "consecutive most-recent reports", and reports that shared a
        # timestamp would have no order for it to read.
        reported_at=instant(hour),
    )
    policy = await _policy(session, tenant_id=tenant_id)
    asked = await confirmation.request(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        policy=policy,
        now=instant(hour),
    )
    if ending == "confirmed":
        await confirmation.respond(
            session,
            tenant_id=tenant_id,
            confirmation_id=asked.confirmation_ids[0],
            device_fingerprint=CITIZEN,
            confirmed=True,
            policy=policy,
            now=instant(hour) + timedelta(minutes=1),
        )
    elif ending == "auto":

        async def policy_for(_tenant: uuid.UUID) -> ClosurePolicy:
            return policy

        await confirmation.sweep(
            session,
            now=asked.expires_at + timedelta(minutes=1),
            policy_for=policy_for,
        )
    return org


async def _streak(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    fingerprint: str = CITIZEN,
    display_minimum: int = 2,
) -> streaks.Streak:
    return await streaks.streak_for_device(
        session,
        tenant_id=tenant_id,
        device_fingerprint=fingerprint,
        display_minimum=display_minimum,
    )


async def test_a_citizen_with_no_reports_has_a_streak_of_zero_and_that_is_not_a_failure(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Zero is the common case, so it has to be an ordinary answer.

    A function that raised or returned ``None`` for an unknown device would put
    a special case into the one read that every citizen's first visit makes.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            streak = await _streak(session, tenant_id=tenant_id, fingerprint="nobody")

            assert streak.length == 0
            assert streak.considered == 0
            assert streak.verified_closures == 0
            assert streak.auto_confirmed_closures == 0
            assert streak.displayable is False
            assert streak.truncated is False
            assert streak.last_confirmed_at is None


async def test_consecutive_confirmed_closures_build_the_streak(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """Three reports, three confirmed repairs, a streak of three.

    ``last_confirmed_at`` is the most recent one, because "last fixed on ..." is
    the sentence a client renders next to the number — and the most recent is
    the one a citizen can check against their own memory.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org: Org | None = None
            for index in range(3):
                org = await _report(
                    session,
                    tenant_id=tenant_id,
                    org=org,
                    ending="confirmed",
                    hour=7 + index,
                )

            streak = await _streak(session, tenant_id=tenant_id)

            assert streak.length == 3
            assert streak.considered == 3
            assert streak.verified_closures == 3
            assert streak.auto_confirmed_closures == 0
            assert streak.displayable is True
            assert streak.last_confirmed_at == instant(9) + timedelta(minutes=1)


async def test_an_auto_confirmed_closure_breaks_the_streak_and_is_counted_separately(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """**The assertion that keeps the retention signal honest.**

    Newest first: confirmed, auto-confirmed, confirmed. The streak is 1, not 3
    and not 2 — the run stops at the report nobody answered, because that report
    is not evidence to this citizen that anything changed. The auto-confirmed
    closure is still *counted*, in its own field, so a client can say "1 of your
    last 3 reports was closed without a reply" instead of hiding it.

    This is the §44 distinction appearing for the fourth time in Phase 15, and
    this is the place where collapsing it would be most tempting and most
    damaging: it is the number shown to the citizen.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org: Org | None = None
            for hour, ending in ((7, "confirmed"), (8, "auto"), (9, "confirmed")):
                org = await _report(session, tenant_id=tenant_id, org=org, ending=ending, hour=hour)

            streak = await _streak(session, tenant_id=tenant_id)

            assert streak.length == 1
            assert streak.considered == 3
            assert streak.verified_closures == 2
            assert streak.auto_confirmed_closures == 1


async def test_a_report_still_open_breaks_the_streak(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """The strict reading, and it is the right one.

    A run interrupted by a report that went nowhere is a run the citizen can see
    was interrupted. A streak that skipped open reports would be a number the
    product computed for its own benefit — and it would keep rising while a
    city's queue grew.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org: Org | None = None
            for hour, ending in ((7, "confirmed"), (8, "open")):
                org = await _report(session, tenant_id=tenant_id, org=org, ending=ending, hour=hour)

            streak = await _streak(session, tenant_id=tenant_id)

            assert streak.length == 0, "the newest report is still open"
            assert streak.considered == 2
            assert streak.verified_closures == 1


async def test_the_display_minimum_is_the_policys_and_has_one_reader(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """``displayable`` is computed here so the handler cannot re-derive it.

    One streak, two tenants' worth of taste: at a minimum of 2 a single
    confirmed repair is not worth showing, at 1 it is. Keeping the comparison in
    this function means the policy field has exactly one reader, which is the
    rule the whole ``policy`` package is built on.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await _report(session, tenant_id=tenant_id, org=None, ending="confirmed", hour=7)

            assert (await _streak(session, tenant_id=tenant_id, display_minimum=2)).length == 1
            assert not (await _streak(session, tenant_id=tenant_id, display_minimum=2)).displayable
            assert (await _streak(session, tenant_id=tenant_id, display_minimum=1)).displayable


async def test_a_new_fingerprint_is_a_new_citizen_with_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """**Why the streak must never touch the queue**, demonstrated.

    The same person, after clearing their browser storage, is a different device
    and has a streak of zero. That is harmless for a number shown back to the
    device that holds it — they lose a count — and it is exactly why the same
    number must not move a report up a queue: the identity behind it is
    self-asserted, resettable at will, and forgeable, so a priority lever built
    on it would be §11.3's fraud surface shipped as an accountability feature.

    ``scripts/check_closure_verification.py`` is what keeps that from happening
    by accident. This test is the reason that script exists.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await _report(session, tenant_id=tenant_id, org=None, ending="confirmed", hour=7)

            assert (await _streak(session, tenant_id=tenant_id)).length == 1
            after_reset = await _streak(
                session, tenant_id=tenant_id, fingerprint="device-00-cleared-storage"
            )
            assert after_reset.length == 0
            assert after_reset.considered == 0


async def test_one_citizens_streak_does_not_include_another_citizens_reports(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, redacted_root: Path
) -> None:
    """Scoped by fingerprint in the statement, like every other citizen read.

    The cluster here has two reporters and one confirmed repair, so both see a
    closure — but each sees only their own report in ``considered``. A streak
    that counted a cluster's reports rather than a device's would give the
    thirty-nine other people on a pothole somebody else's history.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _, _ = await verified_work_order(
                session, tenant_id=tenant_id, report_count=2
            )
            policy = await _policy(session, tenant_id=tenant_id)
            asked = await confirmation.request(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                policy=policy,
                now=instant(7),
            )
            await confirmation.respond(
                session,
                tenant_id=tenant_id,
                confirmation_id=asked.confirmation_ids[0],
                device_fingerprint=CITIZEN,
                confirmed=True,
                policy=policy,
                now=instant(8),
            )

            first = await _streak(session, tenant_id=tenant_id)
            second = await _streak(session, tenant_id=tenant_id, fingerprint=device_fingerprint(1))

            assert first.considered == 1
            assert second.considered == 1
            assert first.length == second.length == 1, "one repair, confirmed, for both"


async def test_the_streak_is_computed_and_there_is_nothing_to_store_it_in(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """No streak column and no streak table, asserted against the schema.

    Keeping it computed means there is no row to erase under Phase 26's
    minimisation obligation and no counter to drift from the log — and it is
    also why a streak cannot be *granted*, which is the other half of the fraud
    argument: there is nothing to write to.
    """
    from sqlalchemy import inspect as sqla_inspect

    from nemesis.db.base import Base

    tables = set(Base.metadata.tables)
    assert not [name for name in tables if "streak" in name]
    columns = {
        f"{table}.{column.name}"
        for table, definition in Base.metadata.tables.items()
        for column in definition.columns
    }
    assert not [name for name in columns if "streak" in name]
    assert sqla_inspect(streaks.Streak, raiseerr=False) is None, (
        "Streak is a plain dataclass, not a mapped row"
    )
