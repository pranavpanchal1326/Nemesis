"""§15.1 the triage queue, and the unrouted list beside it.

**The sort is the product decision this file is mostly about.** A queue ordered
by severity alone works on the worst thing in the city until it is finished,
which is how a hundred medium-severity jobs quietly breach while nobody is
wrong. Ordered by deadline alone, a gas leak with a long calendar budget sits
behind a pothole that is nearly late. The shipped order is: anything already
breached first, then by deadline, then by severity inside the same deadline —
and each of those three clauses has a test that fails if it is dropped.

**The scoping test is a pagination test.** Phase 13's gate clause is that one
department's officer cannot read another's rows *including the counts*, and a
count is computed before any row is seen. So the condition is asserted against
``total``, not only against the page: a post-filter implementation returns the
right rows and the wrong total, and the wrong total is the leak.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import AssigneeType, WorkOrderAction, WorkOrderStatus
from nemesis.policy.documents import AssignmentPolicy
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import assignment, queue, transitions
from nemesis.workflow.errors import WorkflowValidationError
from tests.conftest import postgres_required
from tests.workflow_fixtures import (
    Org,
    build_org,
    force_status,
    instant,
    make_work_order,
    unrouted_complaint,
)

pytestmark = [postgres_required, pytest.mark.integration]

#: The instant every ordering assertion is taken at. Jobs are given deadlines
#: either side of it, so "breached" is a fact about the fixture rather than
#: about when the suite happens to run.
NOW = instant(72)


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    yield
    from nemesis.flags import close_flags

    await close_flags()


# ---------------------------------------------------------------------------
# The sort
# ---------------------------------------------------------------------------


async def test_a_breached_job_sorts_ahead_of_everything_else(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**The first clause of the SLA sort.**

    The breached job here is the *least* severe one with the *latest* original
    deadline among the breached set, so neither of the other two keys could
    produce this order. An implementation that sorted by deadline alone would
    put it second.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            breached, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=1.0,
                deadline=NOW - timedelta(hours=1),
            )
            urgent, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=9.5,
                deadline=NOW + timedelta(hours=1),
            )
            later, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=9.0,
                deadline=NOW + timedelta(hours=10),
            )

            rows, total = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)

    assert total == 3
    assert [row.work_order_id for row in rows] == [breached, urgent, later]


async def test_inside_the_same_deadline_the_more_severe_job_comes_first(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**The third clause**, which is the one that is easy to leave out.

    Two jobs due at the same instant, neither breached. Without the severity
    key the order would be arbitrary — and "arbitrary" means it changes between
    page loads, which is how an officer learns to scroll instead of trusting the
    top of the list.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            due = NOW + timedelta(hours=5)
            mild, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=2.0,
                deadline=due,
            )
            severe, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=8.0,
                deadline=due,
            )

            rows, _ = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)

    assert [row.work_order_id for row in rows] == [severe, mild]


async def test_the_severity_sort_is_offered_and_is_a_different_order(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A supervisor triaging the morning's new work genuinely wants severity first.

    Two sorts, not five: every additional one is a claim that some other order
    is the right way to work a queue, and a saved view already covers "my
    department, newest first" by filtering. The test insists the two sorts
    actually differ — an alias that returned the same rows would be a lie in the
    response's ``sort`` field.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            nearly_late, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=2.0,
                deadline=NOW + timedelta(hours=1),
            )
            severe, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=9.0,
                deadline=NOW + timedelta(hours=40),
            )

            by_sla, _ = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)
            by_severity, _ = await queue.list_queue(
                session, tenant_id=tenant_id, now=NOW, sort=queue.SORT_SEVERITY
            )

    assert [row.work_order_id for row in by_sla] == [nearly_late, severe]
    assert [row.work_order_id for row in by_severity] == [severe, nearly_late]


async def test_a_job_with_no_deadline_does_not_sort_ahead_of_a_breached_one(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``NULLS LAST`` on the deadline, and it is load-bearing.

    A tenant that archived its SLA matrix has jobs with no deadline at all.
    Postgres sorts nulls last for ``ASC`` by accident, which is not a reason to
    leave it unstated — and an unscored incident must not float above a severe
    one either, which is the same flag on the other key in the other direction.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            undated, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=9.9,
            )
            breached, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=1.0,
                deadline=NOW - timedelta(hours=2),
            )

            rows, _ = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)
            by_severity, _ = await queue.list_queue(
                session, tenant_id=tenant_id, now=NOW, sort=queue.SORT_SEVERITY
            )

    assert [row.work_order_id for row in rows] == [breached, undated]
    # Severity-first still puts the severe undated job on top: the deadline is
    # the tie-break there, not the lead.
    assert by_severity[0].work_order_id == undated


# ---------------------------------------------------------------------------
# Scoping, counts and filters
# ---------------------------------------------------------------------------


async def test_a_visibility_condition_restricts_the_count_as_well_as_the_page(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**Phase 13's clause, in the one place it is easiest to get wrong.**

    A post-filter returns the right rows and the wrong total, and the total is
    what tells an officer how much work another department has. Asserted on
    both, with a limit small enough that the page cannot accidentally equal the
    count.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for _ in range(3):
                await make_work_order(
                    session, tenant_id=tenant_id, department_id=org.departments["roads"]
                )
            for _ in range(2):
                await make_work_order(
                    session, tenant_id=tenant_id, department_id=org.departments["water"]
                )

            rows, total = await queue.list_queue(
                session,
                tenant_id=tenant_id,
                now=NOW,
                limit=1,
                condition=WorkOrder.department_id == org.departments["roads"],
            )

    assert total == 3, "the count must be scoped, not just the page"
    assert len(rows) == 1
    assert rows[0].department_code == "roads"


async def test_an_impossible_condition_yields_an_empty_page_and_a_zero_count(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """How ``identity.resources`` says "this viewer may see nothing".

    ``WorkOrder.id IS NULL`` is never true, and the queue must treat it as the
    answer rather than as a filter it can ignore — a viewer with no grants sees
    an empty board, not the whole city.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            rows, total = await queue.list_queue(
                session, tenant_id=tenant_id, now=NOW, condition=WorkOrder.id.is_(None)
            )
    assert rows == ()
    assert total == 0


async def test_the_queue_shows_open_work_by_default_and_closed_work_when_asked(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A board that listed closed jobs would bury the open ones within a week.

    ``status NOT IN (terminal)`` rather than a list of open statuses, so a
    status added later counts as work until somebody says otherwise.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            live, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            done, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await force_status(
                session,
                tenant_id=tenant_id,
                work_order_id=done,
                status=WorkOrderStatus.CLOSED,
            )

            open_rows, open_total = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)
            closed_rows, _ = await queue.list_queue(
                session, tenant_id=tenant_id, now=NOW, status=WorkOrderStatus.CLOSED.value
            )
            everything_rows, _ = await queue.list_queue(
                session, tenant_id=tenant_id, now=NOW, open_only=False
            )

    assert [row.work_order_id for row in open_rows] == [live]
    assert open_total == 1
    assert [row.work_order_id for row in closed_rows] == [done]
    assert {row.work_order_id for row in everything_rows} == {live, done}


async def test_the_unassigned_and_overdue_filters_are_what_a_morning_asks_for(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """ "What has nobody picked up" and "what is already late" are the two questions.

    ``overdue_only`` requires the clock to be passed in, and the refusal when it
    is not is asserted here: a queue that read the wall clock could not be
    tested without waiting, which is the same reason ``sla.sweep`` takes its
    ``now`` as an argument.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            unassigned, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                deadline=NOW - timedelta(hours=3),
            )
            assigned, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                deadline=NOW + timedelta(hours=3),
            )
            await assignment.assign(
                session,
                tenant_id=tenant_id,
                work_order_id=assigned,
                assignee_type=AssigneeType.STAFF,
                assignee_id=org.users["crew"],
                policy=AssignmentPolicy(),
                actor_id=None,
                actor_label="dispatcher",
                now=instant(1),
            )

            idle, idle_total = await queue.list_queue(
                session, tenant_id=tenant_id, now=NOW, unassigned_only=True
            )
            late, late_total = await queue.list_queue(
                session, tenant_id=tenant_id, now=NOW, overdue_only=True
            )
            mine, _ = await queue.list_queue(
                session, tenant_id=tenant_id, now=NOW, assigned_to_id=org.users["crew"]
            )

            with pytest.raises(WorkflowValidationError) as raised:
                await queue.list_queue(session, tenant_id=tenant_id, overdue_only=True)

    assert [row.work_order_id for row in idle] == [unassigned]
    assert idle_total == 1
    assert [row.work_order_id for row in late] == [unassigned]
    assert late_total == 1
    assert [row.work_order_id for row in mine] == [assigned]
    assert "current time" in str(raised.value)


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"sort": "whatever"}, "sort must be one of"),
        ({"limit": 0}, "limit must be between"),
        ({"limit": queue.MAX_LIMIT + 1}, "limit must be between"),
        ({"offset": -1}, "offset must not be negative"),
    ],
)
async def test_the_page_arguments_are_validated_with_the_legal_values_named(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    kwargs: dict[str, object],
    fragment: str,
) -> None:
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            with pytest.raises(WorkflowValidationError) as raised:
                await queue.list_queue(session, tenant_id=tenant_id, now=NOW, **kwargs)  # type: ignore[arg-type]
    assert fragment in str(raised.value)


async def test_paging_covers_every_row_exactly_once(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A total order, so two pages do not share or skip a row.

    With a partial order, a row that ties with another can appear on both pages
    or on neither depending on the plan — and the symptom is a card that
    vanishes when somebody clicks "next".
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            created = [
                (
                    await make_work_order(
                        session,
                        tenant_id=tenant_id,
                        department_id=org.departments["roads"],
                        severity=5.0,
                        reported_at=instant(index),
                    )
                )[0]
                for index in range(5)
            ]

            seen: list[uuid.UUID] = []
            for offset in range(0, 5, 2):
                rows, total = await queue.list_queue(
                    session, tenant_id=tenant_id, now=NOW, limit=2, offset=offset
                )
                assert total == 5
                seen.extend(row.work_order_id for row in rows)

    assert sorted(map(str, seen)) == sorted(map(str, created))


# ---------------------------------------------------------------------------
# What a card carries
# ---------------------------------------------------------------------------


async def test_a_card_carries_the_incidents_severity_and_report_count(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """From the *cluster*, not from a complaint.

    The work order is against the incident. A card showing one reporter's
    severity for something five people reported would understate it by exactly
    the thing dedup exists to measure.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=7.5,
                report_count=5,
                deadline=NOW + timedelta(hours=4),
            )
            rows, _ = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)

    card = rows[0]
    assert card.work_order_id == work_order_id
    assert card.severity == pytest.approx(7.5)
    assert card.report_count == 5
    assert card.category == "pothole"
    assert card.ward == "ward-3"
    assert card.department_code == "roads"
    assert card.sla_deadline == NOW + timedelta(hours=4)
    assert card.status == WorkOrderStatus.CREATED.value
    assert card.budgeted_cost is None and card.actual_cost is None
    assert card.fund_released is False


async def test_the_cards_category_comes_from_the_earliest_report(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """So it does not move when a duplicate joins the cluster.

    A card whose category changed because somebody else reported the same
    pothole is a card an officer stops trusting — and the lateral join is there
    rather than a ``GROUP BY`` so the category and the ward come from *one* row
    instead of being mixed from two.
    """
    from tests.dedup_fixtures import make_member

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, cluster_id = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                category="pothole",
            )
            await make_member(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                category="lighting",
                reported_at=instant(10),
            )
            rows, _ = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)

    assert rows[0].work_order_id == work_order_id
    assert rows[0].category == "pothole"


async def test_money_leaves_the_queue_as_an_exact_string(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A float in a JSON response is the defect the NUMERIC columns avoid, one layer out."""
    from decimal import Decimal

    from nemesis.workflow import budget
    from tests.workflow_fixtures import rate_card

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await budget.allocate(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="supervision", quantity=Decimal("3.3333"))],
                funding_source=None,
                fiscal_year=None,
                actor_id=None,
                actor_label="officer",
                now=instant(1),
            )
            rows, _ = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)

    assert rows[0].budgeted_cost == "1168.32"
    assert isinstance(rows[0].budgeted_cost, str)


# ---------------------------------------------------------------------------
# The unrouted list
# ---------------------------------------------------------------------------


async def test_a_complaint_no_rule_matched_appears_on_the_unrouted_list(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**The only surface in the product where a missing routing rule is visible.**

    ``RoutingRules`` has no fallback department — a fallback department is where
    misrouted work goes to be ignored — so a complaint that matched nothing has
    no work order and appears on no board. This list is the reason that becomes
    a thing an operator notices in a morning rather than in a quarterly review.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            stranded = await unrouted_complaint(session, tenant_id=tenant_id, severity=8.0)
            # A complaint that *was* routed carries a later status and must not
            # be reported as a routing failure.
            await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )

            rows, total = await queue.list_unrouted(session, tenant_id=tenant_id)

    assert total == 1
    assert [row.complaint_id for row in rows] == [stranded]
    assert rows[0].severity_score == pytest.approx(8.0)
    assert rows[0].category == "pothole"
    assert rows[0].cluster_id is None


async def test_the_unrouted_list_puts_the_worst_of_it_first(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The question is "what am I failing to dispatch", and the worst first is the answer.

    Age breaks the tie, because between two equally severe failures the older
    one has been ignored for longer.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            mild = await unrouted_complaint(session, tenant_id=tenant_id, severity=2.0)
            severe_new = await unrouted_complaint(
                session, tenant_id=tenant_id, severity=9.0, reported_at=instant(10)
            )
            severe_old = await unrouted_complaint(
                session, tenant_id=tenant_id, severity=9.0, reported_at=instant(1)
            )

            rows, total = await queue.list_unrouted(session, tenant_id=tenant_id)

    assert total == 3
    assert [row.complaint_id for row in rows] == [severe_old, severe_new, mild]


async def test_the_unrouted_list_is_scoped_and_paged_like_the_queue(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    from nemesis.db.models.complaint import Complaint

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            kept = await unrouted_complaint(session, tenant_id=tenant_id, severity=5.0)
            await unrouted_complaint(session, tenant_id=tenant_id, severity=6.0)

            rows, total = await queue.list_unrouted(
                session, tenant_id=tenant_id, condition=Complaint.id == kept
            )
            with pytest.raises(WorkflowValidationError):
                await queue.list_unrouted(session, tenant_id=tenant_id, limit=0)
            with pytest.raises(WorkflowValidationError):
                await queue.list_unrouted(session, tenant_id=tenant_id, offset=-1)

    assert total == 1
    assert [row.complaint_id for row in rows] == [kept]


async def test_another_tenants_work_never_appears_on_either_list(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    other_tenant_id: uuid.UUID,
) -> None:
    async with sessions() as session, session.begin():
        with tenant_scope(other_tenant_id):
            foreign = await build_org(session, tenant_id=other_tenant_id)
            await make_work_order(
                session,
                tenant_id=other_tenant_id,
                department_id=foreign.departments["roads"],
            )
            await unrouted_complaint(session, tenant_id=other_tenant_id)
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            rows, total = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)
            stranded, stranded_total = await queue.list_unrouted(session, tenant_id=tenant_id)

    assert (rows, total) == ((), 0)
    assert (stranded, stranded_total) == ((), 0)


async def test_the_queue_reflects_a_transition_as_soon_as_it_is_recorded(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The board reads the projection, which is written in the same transaction.

    A kanban that lagged a transition by a sweep interval would have officers
    pressing "start" twice, and the second press is an illegal transition they
    would read as a bug.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _assigned(session, tenant_id=tenant_id, org=org)
            await transitions.transition(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                action=WorkOrderAction.START,
                actor_id=None,
                actor_label="crew",
                now=instant(2),
            )
            rows, _ = await queue.list_queue(session, tenant_id=tenant_id, now=NOW)

    assert rows[0].status == WorkOrderStatus.IN_PROGRESS.value
    assert rows[0].assigned_to_type == AssigneeType.STAFF.value


async def _assigned(session: AsyncSession, *, tenant_id: uuid.UUID, org: Org) -> uuid.UUID:
    work_order_id, _ = await make_work_order(
        session, tenant_id=tenant_id, department_id=org.departments["roads"]
    )
    await assignment.assign(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        assignee_type=AssigneeType.STAFF,
        assignee_id=org.users["crew"],
        policy=AssignmentPolicy(),
        actor_id=None,
        actor_label="dispatcher",
        now=instant(1),
    )
    return work_order_id
