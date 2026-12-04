"""The contractor distribution report — **Phase 14 gate clause 2, part two**.

*"Contractor assignment distribution is visible and auditable, so silent
favouritism is detectable."*

``test_workflow_assignment.py`` proves the rank in the event is the server's.
This file proves the rank is then *readable* in a form that makes a pattern
visible rather than merely recorded. Three properties carry that:

**The report reads the log, not the projection.** ``work_orders.assigned_to_id``
holds only the firm that currently has the job, so a report built on it would
count a reassignment once and lose the first decision entirely — which is
precisely how a favoured firm could be handed work, have it taken back, and
appear in the audit as having received nothing.

**"Passed over" is counted, not inferred.** The question §17 asks is not "who
got the most work" — a firm that is genuinely the best candidate every week
should get the most work. It is "how often was the top-ranked candidate not
chosen", and that is a count of events where the chosen firm's rank was worse
than first.

**Concentration is a number with a threshold from policy.** The Herfindahl index
over shares, compared against ``AssignmentPolicy.concentration_warning_index``,
so "too concentrated" is a tenant's configured judgement rather than this
module's opinion — a city with forty firms and a campus with four cannot share
a threshold.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.domain.lifecycle import AssigneeType
from nemesis.policy.documents import AssignmentPolicy
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import assignment, distribution
from nemesis.workflow.errors import WorkflowValidationError
from tests.conftest import postgres_required
from tests.workflow_fixtures import Org, build_org, instant, make_work_order

pytestmark = [postgres_required, pytest.mark.integration]

#: The report is taken here, and every assignment below is placed relative to
#: it. Nothing reads a wall clock: a window that depended on when the suite ran
#: could not be asserted at all.
NOW = instant(240)

#: A policy with no workload cap problems and no certification requirement, so
#: these tests are about the *report* and not about who was eligible.
OPEN_POLICY = AssignmentPolicy(require_valid_certification=False, max_open_work_orders=500)


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    yield
    from nemesis.flags import close_flags

    await close_flags()


# ---------------------------------------------------------------------------
# Shares
# ---------------------------------------------------------------------------


async def test_an_even_split_reports_even_shares_and_no_warning(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The baseline the interesting cases are measured against.

    Two firms, two jobs each. Shares of 0.5, a Herfindahl index of 0.5 — which
    is above the shipped threshold, and that is the honest answer for a tenant
    with only two contractors: a market of two *is* concentrated, and the report
    says so rather than grading on a curve.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for label in ("bharat", "deshmukh"):
                for _ in range(2):
                    await _assign(session, tenant_id=tenant_id, org=org, label=label)

            report = await distribution.report(
                session,
                tenant_id=tenant_id,
                window_days=30,
                concentration_threshold=0.6,
                now=NOW,
            )

    assert report.total_assignments == 4
    assert report.contractor_assignments == 4
    assert report.staff_assignments == 0
    assert {share.share for share in report.shares} == {0.5}
    assert report.concentration_index == pytest.approx(0.5)
    assert report.concentration_warning is False


async def test_one_firm_taking_most_of_the_work_raises_the_concentration_warning(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**The pattern the gate clause is about.**

    Nine jobs to one firm and one to another. No single assignment is improper
    — each was to an eligible, ranked contractor — and that is the point: the
    defect is only visible in aggregate, which is why an aggregate surface has
    to exist.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for _ in range(9):
                await _assign(session, tenant_id=tenant_id, org=org, label="bharat")
            await _assign(session, tenant_id=tenant_id, org=org, label="deshmukh")

            report = await distribution.report(
                session,
                tenant_id=tenant_id,
                window_days=30,
                concentration_threshold=OPEN_POLICY.concentration_warning_index,
                now=NOW,
            )

    assert [share.assignments for share in report.shares] == [9, 1]
    assert report.shares[0].contractor_id == org.contractors["bharat"]
    assert report.shares[0].name == "Bharat"
    assert report.shares[0].share == pytest.approx(0.9)
    assert report.concentration_index == pytest.approx(0.82)
    assert report.concentration_warning is True


async def test_shares_are_ordered_by_volume_so_the_pattern_is_at_the_top(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A report an auditor has to sort themselves is a report nobody reads."""
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for label, count in (("deshmukh", 1), ("lapsed", 3), ("bharat", 2)):
                for _ in range(count):
                    await _assign(session, tenant_id=tenant_id, org=org, label=label)

            report = await distribution.report(
                session, tenant_id=tenant_id, window_days=30, concentration_threshold=0.9, now=NOW
            )

    assert [share.assignments for share in report.shares] == [3, 2, 1]
    assert report.shares[0].contractor_id == org.contractors["lapsed"]


# ---------------------------------------------------------------------------
# Rank, and being passed over
# ---------------------------------------------------------------------------


async def test_choosing_a_lower_ranked_firm_is_counted_as_passing_over_the_top(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**The favouritism signal itself.**

    The ranking is forced into a known order first (one firm loaded with live
    work, so it ranks last), then the *lower-ranked* firm is chosen every time.
    Each assignment is legal; the report shows every one of them was made over
    the top candidate, which is the pattern a human should be asked about.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            policy = AssignmentPolicy(require_valid_certification=False, max_open_work_orders=2)

            chosen: list[uuid.UUID] = []
            for index in range(3):
                work_order_id, _ = await make_work_order(
                    session, tenant_id=tenant_id, department_id=org.departments["roads"]
                )
                field = await assignment.rank_contractors(
                    session,
                    tenant_id=tenant_id,
                    policy=policy,
                    category="pothole",
                    today=NOW.date(),
                )
                # Deliberately the second-ranked firm, every time.
                target = field[1].contractor_id
                chosen.append(target)
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.CONTRACTOR,
                    assignee_id=target,
                    policy=policy,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=NOW - timedelta(hours=index + 1),
                )

            report = await distribution.report(
                session, tenant_id=tenant_id, window_days=30, concentration_threshold=0.9, now=NOW
            )

    assert report.passed_over_fraction == pytest.approx(1.0)
    assert sum(share.times_ranked_first for share in report.shares) == 0
    assert sum(share.times_passed_over_top_candidate for share in report.shares) == 3
    assert all(
        share.mean_selection_rank is not None and share.mean_selection_rank >= 2.0
        for share in report.shares
    )


async def test_always_taking_the_top_candidate_reports_nothing_to_look_at(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The negative control, which is what makes the positive one meaningful.

    Without it the report could be flagging every tenant and the warning would
    be worth nothing — the same reason a classifier is judged on both arms.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            policy = AssignmentPolicy(require_valid_certification=False, max_open_work_orders=2)
            for index in range(3):
                work_order_id, _ = await make_work_order(
                    session, tenant_id=tenant_id, department_id=org.departments["roads"]
                )
                field = await assignment.rank_contractors(
                    session,
                    tenant_id=tenant_id,
                    policy=policy,
                    category="pothole",
                    today=NOW.date(),
                )
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.CONTRACTOR,
                    assignee_id=field[0].contractor_id,
                    policy=policy,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=NOW - timedelta(hours=index + 1),
                )

            report = await distribution.report(
                session, tenant_id=tenant_id, window_days=30, concentration_threshold=0.9, now=NOW
            )

    assert report.passed_over_fraction == pytest.approx(0.0)
    assert sum(share.times_passed_over_top_candidate for share in report.shares) == 0
    assert all(share.mean_selection_rank == pytest.approx(1.0) for share in report.shares)


async def test_a_reassignment_keeps_both_decisions_in_the_report(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**Why the report reads the log rather than ``assigned_to_id``.**

    One work order, assigned to one firm and then to another. The column holds
    the second; the report must show two decisions, because "given the work and
    then quietly moved off it" is a pattern and a column cannot express it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            for label, hour in (("bharat", 3), ("deshmukh", 2)):
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.CONTRACTOR,
                    assignee_id=org.contractors[label],
                    policy=OPEN_POLICY,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=NOW - timedelta(hours=hour),
                )

            report = await distribution.report(
                session, tenant_id=tenant_id, window_days=30, concentration_threshold=0.9, now=NOW
            )

    assert report.contractor_assignments == 2
    assert {share.contractor_id for share in report.shares} == {
        org.contractors["bharat"],
        org.contractors["deshmukh"],
    }


async def test_staff_assignments_are_counted_apart_and_carry_no_rank(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Dispatching to a crew is not a procurement decision.

    Mixing the two would make the shares read as a fraction of all work rather
    than of contracted work, and a department that does most jobs in house would
    look as if it concentrated its contracting when it barely contracts at all.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            await _assign(session, tenant_id=tenant_id, org=org, label="bharat")
            for _ in range(3):
                work_order_id, _ = await make_work_order(
                    session, tenant_id=tenant_id, department_id=org.departments["roads"]
                )
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.STAFF,
                    assignee_id=org.users["crew"],
                    policy=OPEN_POLICY,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=NOW - timedelta(hours=1),
                )

            report = await distribution.report(
                session, tenant_id=tenant_id, window_days=30, concentration_threshold=0.9, now=NOW
            )

    assert report.staff_assignments == 3
    assert report.contractor_assignments == 1
    assert report.total_assignments == 4
    assert [share.share for share in report.shares] == [1.0]


# ---------------------------------------------------------------------------
# The window, and the empty case
# ---------------------------------------------------------------------------


async def test_the_window_excludes_what_happened_before_it(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A report over "the last 30 days" must not quietly include last year.

    The clock is an argument for exactly this test: the same two assignments are
    read through a narrow window and a wide one, and only the window changes.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            await _assign(
                session, tenant_id=tenant_id, org=org, label="bharat", at=NOW - timedelta(days=200)
            )
            await _assign(
                session, tenant_id=tenant_id, org=org, label="deshmukh", at=NOW - timedelta(days=2)
            )

            narrow = await distribution.report(
                session, tenant_id=tenant_id, window_days=30, concentration_threshold=0.9, now=NOW
            )
            wide = await distribution.report(
                session, tenant_id=tenant_id, window_days=365, concentration_threshold=0.9, now=NOW
            )

    assert narrow.contractor_assignments == 1
    assert narrow.shares[0].contractor_id == org.contractors["deshmukh"]
    assert narrow.since == NOW - timedelta(days=30)
    assert wide.contractor_assignments == 2


async def test_a_tenant_that_has_contracted_nothing_reports_no_index(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``None``, not zero.

    A concentration index of 0 would read as "perfectly distributed", which is a
    claim about a market that does not exist yet. No warning is raised from no
    data — a dashboard that cried foul over an empty table would be switched off
    in a week.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            report = await distribution.report(
                session, tenant_id=tenant_id, window_days=30, concentration_threshold=0.1, now=NOW
            )

    assert report.shares == ()
    assert report.concentration_index is None
    assert report.concentration_warning is False
    assert report.passed_over_fraction is None
    assert report.total_assignments == 0


async def test_another_tenants_assignments_are_not_in_this_tenants_report(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    other_tenant_id: uuid.UUID,
) -> None:
    """The report is tenant-wide, which is as wide as it gets.

    Phase 14 records the tenant-wide read as an open clause — a department head
    reading it sees firms outside their department — and the thing that is *not*
    negotiable is that it stops at the tenant.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(other_tenant_id):
            foreign = await build_org(session, tenant_id=other_tenant_id)
            for _ in range(4):
                await _assign(session, tenant_id=other_tenant_id, org=foreign, label="bharat")
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            report = await distribution.report(
                session, tenant_id=tenant_id, window_days=365, concentration_threshold=0.1, now=NOW
            )
    assert report.total_assignments == 0


@pytest.mark.parametrize("window", [0, -1, distribution.MAX_WINDOW_DAYS + 1])
async def test_an_unreasonable_window_is_refused(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, window: int
) -> None:
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            with pytest.raises(WorkflowValidationError) as raised:
                await distribution.report(
                    session,
                    tenant_id=tenant_id,
                    window_days=window,
                    concentration_threshold=0.5,
                    now=NOW,
                )
    assert "window_days must be between" in str(raised.value)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _assign(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    org: Org,
    label: str,
    at: object | None = None,
) -> uuid.UUID:
    """One work order assigned to one contractor, through the real path.

    Through ``assignment.assign`` rather than by appending an event by hand, so
    the report is reading payloads the service actually writes — a fixture that
    hand-rolled the payload could keep passing after the service stopped
    recording the rank.
    """
    work_order_id, _ = await make_work_order(
        session, tenant_id=tenant_id, department_id=org.departments["roads"]
    )
    await assignment.assign(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        assignee_type=AssigneeType.CONTRACTOR,
        assignee_id=org.contractors[label],
        policy=OPEN_POLICY,
        actor_id=None,
        actor_label="dispatcher",
        now=at or (NOW - timedelta(hours=1)),  # type: ignore[arg-type]
    )
    return work_order_id
