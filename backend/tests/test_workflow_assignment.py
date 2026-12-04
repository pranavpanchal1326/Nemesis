"""§15.3 assignment and contractor ranking — **Phase 14 gate clause 2, part one**.

*"Contractor assignment distribution is visible and auditable, so silent
favouritism is detectable."*

The audit surface is in ``test_workflow_distribution.py``. What this file proves
is the property that makes the surface worth reading: **the rank in the event is
the server's, not the caller's.** A client that could post
``selection_rank: 1`` beside its favourite firm would make every distribution
report a report of what the client claimed. So the request names a contractor,
the service ranks the field itself, finds where that contractor actually came,
and records that number — and a request for a firm the ranking excluded is
refused with the reason rather than quietly assigned at rank ``None``.

The ranking formula is tested as a pure function with hypothesis, because
"deterministic and reproducible" is a property over all inputs and three
hand-picked cases cannot distinguish a formula that is monotone from one that
happens to be monotone on the examples somebody chose.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.event import Event
from nemesis.db.models.organisation import Contractor, ContractorCertification
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import AssigneeType, WorkOrderAction, WorkOrderStatus
from nemesis.policy.documents import AssignmentPolicy
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import assignment, transitions
from nemesis.workflow.errors import AssignmentError, IllegalTransitionError
from tests.conftest import postgres_required
from tests.workflow_fixtures import build_org, instant, make_work_order

pytestmark = [postgres_required, pytest.mark.integration]

#: The date the fixtures' certifications are measured against. ``deshmukh``
#: expires in 2027 and ``lapsed`` expired in January 2026, so a ranking taken
#: here sees one valid dated certification and one lapse.
TODAY = date(2026, 5, 1)

DEFAULT_POLICY = AssignmentPolicy()


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    yield
    from nemesis.flags import close_flags

    await close_flags()


# ---------------------------------------------------------------------------
# The score, as a pure function
# ---------------------------------------------------------------------------


def test_an_idle_rated_contractor_outscores_a_busy_one_with_the_same_rating() -> None:
    """The workload half of the formula, at its plainest."""
    idle = assignment.score_candidate(policy=DEFAULT_POLICY, open_work_orders=0, rating=0.5)
    busy = assignment.score_candidate(policy=DEFAULT_POLICY, open_work_orders=9, rating=0.5)
    assert idle > busy


def test_being_over_the_cap_scores_the_same_as_being_exactly_at_it() -> None:
    """Degrees of overload are a distinction without a decision.

    A firm holding twice the cap and one holding exactly the cap are both
    *full*. Letting the number keep falling would rank one overloaded firm above
    another, which answers a question nobody asked while hiding the one that
    matters: neither should be taking new work.
    """
    cap = DEFAULT_POLICY.max_open_work_orders
    at_cap = assignment.score_candidate(policy=DEFAULT_POLICY, open_work_orders=cap, rating=0.5)
    over = assignment.score_candidate(policy=DEFAULT_POLICY, open_work_orders=cap * 3, rating=0.5)
    assert at_cap == over == pytest.approx(DEFAULT_POLICY.rating_weight * 0.5)


def test_an_unrated_contractor_is_scored_on_what_is_known_not_on_a_substitute() -> None:
    """The §15.3 honesty case, and the reason it is not a default.

    ``computed_rating`` is written by Phase 17 and is empty for every contractor
    today. Substituting 0 would bury every firm that has not worked yet, which
    is a cartel the system would be enforcing; substituting 1 would float them
    to the top of a list a human is asked to trust. The rating weight is
    redistributed instead, and the candidate reports the absence.
    """
    unrated = assignment.score_candidate(policy=DEFAULT_POLICY, open_work_orders=0, rating=None)
    as_zero = assignment.score_candidate(policy=DEFAULT_POLICY, open_work_orders=0, rating=0.0)
    as_one = assignment.score_candidate(policy=DEFAULT_POLICY, open_work_orders=0, rating=1.0)
    assert unrated == 1.0
    assert as_zero < unrated
    assert as_one == pytest.approx(1.0)
    # And an unrated *busy* firm is not flattered either: with no rating the
    # score is the capacity alone, so a full diary scores zero.
    assert (
        assignment.score_candidate(
            policy=DEFAULT_POLICY,
            open_work_orders=DEFAULT_POLICY.max_open_work_orders,
            rating=None,
        )
        == 0.0
    )


@settings(max_examples=200, deadline=None)
@given(
    workload_weight=st.floats(min_value=0.0, max_value=1.0),
    open_work_orders=st.integers(min_value=0, max_value=500),
    cap=st.integers(min_value=1, max_value=200),
    rating=st.one_of(st.none(), st.floats(min_value=0.0, max_value=1.0)),
)
def test_the_score_is_always_a_probability(
    workload_weight: float, open_work_orders: int, cap: int, rating: float | None
) -> None:
    """**The property the ranking rests on.**

    A score outside [0, 1] would make the ranking incomparable between jobs and
    would make the §17 audit's "mean selection rank" meaningless. The weights
    sum to one by policy validation, workload is clamped, and the rating is
    bounded — so the combination has to stay in range for *every* reachable
    policy, not for the one the baseline ships.
    """
    policy = AssignmentPolicy(
        workload_weight=workload_weight,
        rating_weight=1.0 - workload_weight,
        max_open_work_orders=cap,
    )
    score = assignment.score_candidate(
        policy=policy, open_work_orders=open_work_orders, rating=rating
    )
    assert 0.0 <= score <= 1.0


@settings(max_examples=200, deadline=None)
@given(
    busier=st.integers(min_value=0, max_value=100),
    extra=st.integers(min_value=1, max_value=100),
    rating=st.one_of(st.none(), st.floats(min_value=0.0, max_value=1.0)),
)
def test_more_open_work_never_improves_a_contractors_score(
    busier: int, extra: int, rating: float | None
) -> None:
    """Monotone in workload, which is what "workload-ranked" has to mean.

    If taking on another job could raise a firm's score, the ranking would be
    gameable by accepting work — and the first person to notice would be the
    firm, not the auditor.
    """
    policy = AssignmentPolicy(max_open_work_orders=20)
    less = assignment.score_candidate(policy=policy, open_work_orders=busier, rating=rating)
    more = assignment.score_candidate(policy=policy, open_work_orders=busier + extra, rating=rating)
    assert more <= less


# ---------------------------------------------------------------------------
# Ranking the field
# ---------------------------------------------------------------------------


async def test_a_certification_on_a_parent_category_covers_its_children(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A firm certified for ``roads`` is certified for ``roads/pothole``.

    That is what a tree means, and the alternative — requiring a certification
    per leaf — would make a taxonomy edit silently decertify every contractor
    under the node that moved.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            field = await assignment.rank_contractors(
                session,
                tenant_id=tenant_id,
                policy=DEFAULT_POLICY,
                category="pothole",
                today=TODAY,
            )

    by_id = {entry.contractor_id: entry for entry in field}
    assert org.contractors["bharat"] in by_id, "certified on the parent node"
    assert org.contractors["deshmukh"] in by_id, "certified on the leaf"
    assert org.contractors["lapsed"] not in by_id, "certification expired in January"
    assert by_id[org.contractors["bharat"]].certification_expires_on is None
    assert by_id[org.contractors["deshmukh"]].certification_expires_on == date(2027, 1, 1)


async def test_an_uncategorised_incident_certifies_nobody(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A degraded classifier must not wave every firm through.

    ``category_of`` returns ``None`` when the cluster's complaints were never
    classified (§24.2). The certified-only ranking then produces an empty field
    — which denies the assignment and makes somebody look, rather than offering
    a list that implies a certification nobody proved.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            strict = await assignment.rank_contractors(
                session, tenant_id=tenant_id, policy=DEFAULT_POLICY, category=None, today=TODAY
            )
            permissive = await assignment.rank_contractors(
                session,
                tenant_id=tenant_id,
                policy=AssignmentPolicy(require_valid_certification=False),
                category=None,
                today=TODAY,
            )

    assert strict == ()
    assert len(permissive) == 3
    assert all(not entry.certified for entry in permissive)
    assert all(
        any("no valid certification" in note for note in entry.notes) for entry in permissive
    )


async def test_the_ranking_is_the_same_ranking_twice(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Determinism, including the tie-breaks.

    The §17 audit asks "was the top candidate passed over", and that has no
    answer if the ranking depends on row order in a result set. Two firms are
    given identical inputs here on purpose, so the assertion is about the
    tie-break and not about the score.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            await session.execute(
                update(Contractor)
                .where(Contractor.tenant_id == tenant_id)
                .values(computed_rating={})
            )
            first = await assignment.rank_contractors(
                session, tenant_id=tenant_id, policy=DEFAULT_POLICY, category="pothole", today=TODAY
            )
            second = await assignment.rank_contractors(
                session, tenant_id=tenant_id, policy=DEFAULT_POLICY, category="pothole", today=TODAY
            )

    assert [entry.contractor_id for entry in first] == [entry.contractor_id for entry in second]
    assert [entry.rank for entry in first] == [1, 2]
    # Tied on score and workload, so the name decides: Bharat before Deshmukh.
    assert first[0].contractor_id == org.contractors["bharat"]
    assert first[0].score == first[1].score


async def test_a_busy_contractor_falls_in_the_ranking_and_says_why(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Live work counts; finished work does not.

    The workload subquery reads ``status NOT IN (terminal)``, so a firm with ten
    closed jobs is as available as one with none — and one holding live work is
    ranked below it, with the reason carried as text because "ranked 2nd of 2"
    is not an explanation an officer can defend.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for _ in range(DEFAULT_POLICY.max_open_work_orders):
                order_id, _ = await make_work_order(
                    session, tenant_id=tenant_id, department_id=org.departments["roads"]
                )
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=order_id,
                    assignee_type=AssigneeType.CONTRACTOR,
                    assignee_id=org.contractors["bharat"],
                    policy=AssignmentPolicy(require_valid_certification=True),
                    actor_id=None,
                    actor_label="dispatcher",
                    now=instant(1),
                )

            field = await assignment.rank_contractors(
                session, tenant_id=tenant_id, policy=DEFAULT_POLICY, category="pothole", today=TODAY
            )

    assert [entry.contractor_id for entry in field] == [
        org.contractors["deshmukh"],
        org.contractors["bharat"],
    ]
    loaded = field[1]
    assert loaded.at_workload_cap is True
    assert loaded.open_work_orders == DEFAULT_POLICY.max_open_work_orders
    assert any("at or above the policy cap" in note for note in loaded.notes)


async def test_a_rating_outside_the_declared_range_is_treated_as_no_rating(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``computed_rating`` is JSONB written by a later phase.

    A string ``"4.5"``, a boolean, or a 4.5 on a 0-1 scale must not become a
    ranking input. Each is reported as *absent* rather than clamped, because a
    clamped value is a number somebody will believe.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for label, rating in (
                ("bharat", {"score": "0.9"}),
                ("deshmukh", {"score": 4.5}),
            ):
                await session.execute(
                    update(Contractor)
                    .where(
                        Contractor.tenant_id == tenant_id,
                        Contractor.id == org.contractors[label],
                    )
                    .values(computed_rating=rating)
                )
            field = await assignment.rank_contractors(
                session, tenant_id=tenant_id, policy=DEFAULT_POLICY, category="pothole", today=TODAY
            )

    assert field
    assert all(entry.rating_available is False for entry in field)
    assert all(entry.rating is None for entry in field)


async def test_a_limit_outside_the_bounds_is_refused(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    from nemesis.workflow.errors import WorkflowValidationError

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            for limit in (0, assignment.MAX_CANDIDATE_LIMIT + 1):
                with pytest.raises(WorkflowValidationError):
                    await assignment.rank_contractors(
                        session,
                        tenant_id=tenant_id,
                        policy=DEFAULT_POLICY,
                        category="pothole",
                        limit=limit,
                    )


# ---------------------------------------------------------------------------
# Gate clause 2, part one — the rank is the server's
# ---------------------------------------------------------------------------


async def test_the_recorded_rank_is_computed_here_and_cannot_be_supplied(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**Gate clause 2's load-bearing assertion.**

    ``assign`` takes no rank. It ranks the field, locates the chosen firm, and
    writes *that* number into the event — so choosing the second-ranked firm is
    recorded as rank 2 whether or not anybody wanted it recorded. The signature
    is asserted too: a rank parameter added later would make every report after
    it a report of what the caller claimed.
    """
    import inspect

    assert "selection_rank" not in inspect.signature(assignment.assign).parameters

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )

            field = await assignment.rank_contractors(
                session, tenant_id=tenant_id, policy=DEFAULT_POLICY, category="pothole", today=TODAY
            )
            second = field[1]

            result = await assignment.assign(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                assignee_type=AssigneeType.CONTRACTOR,
                assignee_id=second.contractor_id,
                policy=DEFAULT_POLICY,
                actor_id=None,
                actor_label="dispatcher",
                now=instant(1),
            )

            assert result.selection_rank == 2
            assert result.candidates_considered == len(field)
            payload = await _assignment_payload(
                session, tenant_id=tenant_id, entity_id=work_order_id
            )
            assert payload["selection_rank"] == 2
            assert payload["assignee_id"] == str(second.contractor_id)
            assert payload["assignee_type"] == AssigneeType.CONTRACTOR.value


async def test_a_contractor_the_ranking_excluded_cannot_be_assigned(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The other half of "the rank is real".

    Deriving the rank from the ranking is only meaningful if a firm outside the
    ranking is refused. ``lapsed``'s certification expired, so it is not a
    candidate — and the refusal names the certification rather than saying
    "not found", because the officer needs to know whether to renew it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )

            with pytest.raises(AssignmentError) as raised:
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.CONTRACTOR,
                    assignee_id=org.contractors["lapsed"],
                    policy=DEFAULT_POLICY,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=instant(1),
                )
            assert "certification" in str(raised.value)
            assert (
                await _assignment_payload(session, tenant_id=tenant_id, entity_id=work_order_id)
                is None
            )


async def test_a_contractor_from_another_tenant_is_never_a_candidate(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    other_tenant_id: uuid.UUID,
) -> None:
    """The ranking is tenant-scoped in the statement, not by convention."""
    async with sessions() as session, session.begin():
        with tenant_scope(other_tenant_id):
            foreign = await build_org(session, tenant_id=other_tenant_id)
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            field = await assignment.rank_contractors(
                session, tenant_id=tenant_id, policy=DEFAULT_POLICY, category="pothole", today=TODAY
            )
            assert foreign.contractors["bharat"] not in {entry.contractor_id for entry in field}
            with pytest.raises(AssignmentError):
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.CONTRACTOR,
                    assignee_id=foreign.contractors["bharat"],
                    policy=DEFAULT_POLICY,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=instant(1),
                )


# ---------------------------------------------------------------------------
# Staff assignment, and the state machine
# ---------------------------------------------------------------------------


async def test_staff_assignment_records_no_rank_because_there_was_no_ranking(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``selection_rank`` is ``None`` for a person, and that is not missing data.

    §15.3's ranking is about which *firm* gets public money. Inventing a rank of
    1 for a named crew member would put a number in the favouritism report that
    means nothing, and the report would then have to learn to ignore it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )

            result = await assignment.assign(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                assignee_type=AssigneeType.STAFF,
                assignee_id=org.users["crew"],
                policy=DEFAULT_POLICY,
                actor_id=None,
                actor_label="dispatcher",
                now=instant(1),
            )

            assert result.selection_rank is None
            assert result.candidates_considered == 0
            payload = await _assignment_payload(
                session, tenant_id=tenant_id, entity_id=work_order_id
            )
            assert payload["selection_rank"] is None
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.assigned_to_id == org.users["crew"]
            assert order.status == WorkOrderStatus.ASSIGNED.value


async def test_a_deactivated_account_cannot_hold_live_work(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Nothing would ever surface the job again.

    No permission check on the assignee, deliberately — whether a crew member
    may *read* the job is Phase 13's question, answered by their grants when
    they open it. Refusing to dispatch to somebody whose grants are not yet
    right would stop a department working on the day a new hire starts.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            with pytest.raises(AssignmentError) as raised:
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.STAFF,
                    assignee_id=org.users["retired"],
                    policy=DEFAULT_POLICY,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=instant(1),
                )
    assert "deactivated" in str(raised.value)


async def test_reassignment_is_legal_and_both_decisions_stay_in_the_log(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The §17 report reads the log, so a reassignment must not erase the first.

    ``work_orders.assigned_to_id`` holds only the current firm. A favouritism
    audit that read the column would see one assignment where two were made,
    which is exactly how a firm could be given the work, counted once, and
    handed the next one too.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            for label, hour in (("bharat", 1), ("deshmukh", 2)):
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.CONTRACTOR,
                    assignee_id=org.contractors[label],
                    policy=DEFAULT_POLICY,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=instant(hour),
                )

            payloads = await _assignment_payloads(
                session, tenant_id=tenant_id, entity_id=work_order_id
            )
            assert [entry["assignee_id"] for entry in payloads] == [
                str(org.contractors["bharat"]),
                str(org.contractors["deshmukh"]),
            ]
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.assigned_to_id == org.contractors["deshmukh"]


async def test_finished_work_cannot_be_assigned(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Assignment goes through the same state machine as every other move.

    It is checked with ``target_status`` rather than being exempt: a job in
    ``pending_verification`` is not reassignable, because handing a different
    firm work that is awaiting verification would leave the evidence attached to
    somebody who did not do it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await assignment.assign(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                assignee_type=AssigneeType.STAFF,
                assignee_id=org.users["crew"],
                policy=DEFAULT_POLICY,
                actor_id=None,
                actor_label="dispatcher",
                now=instant(1),
            )
            for action in (WorkOrderAction.START, WorkOrderAction.SUBMIT_FOR_VERIFICATION):
                await transitions.transition(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    action=action,
                    actor_id=None,
                    actor_label="crew",
                    now=instant(2),
                )

            with pytest.raises(IllegalTransitionError):
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    assignee_type=AssigneeType.STAFF,
                    assignee_id=org.users["water_crew"],
                    policy=DEFAULT_POLICY,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=instant(3),
                )


async def test_an_assignment_without_a_deadline_records_a_null_and_clears_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Why ``work_order_assigned`` has a v2 at all.

    v1 declared ``sla_deadline`` required before anything had written one, and a
    tenant with no SLA matrix — or a cluster the scorer never reached — has no
    deadline to carry. v2 makes it optional; the projector must then write a
    deadline through when there is one and **leave the column alone** when there
    is not, because overwriting it with null would exempt the job from the
    §27.2 escalation sweep.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            without, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            withdeadline, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                deadline=instant(48),
            )
            for order_id in (without, withdeadline):
                await assignment.assign(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=order_id,
                    assignee_type=AssigneeType.STAFF,
                    assignee_id=org.users["crew"],
                    policy=DEFAULT_POLICY,
                    actor_id=None,
                    actor_label="dispatcher",
                    now=instant(1),
                )

            bare = await _assignment_payload(session, tenant_id=tenant_id, entity_id=without)
            dated = await _assignment_payload(session, tenant_id=tenant_id, entity_id=withdeadline)
            assert bare["sla_deadline"] is None
            assert dated["sla_deadline"] is not None
            assert (
                await _order(session, tenant_id=tenant_id, work_order_id=withdeadline)
            ).sla_deadline == instant(48)


# ---------------------------------------------------------------------------
# Reading the category off the incident
# ---------------------------------------------------------------------------


async def test_the_category_comes_from_the_earliest_report_in_the_cluster(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """So a later duplicate cannot move it.

    A certification check whose answer depends on arrival order would make the
    same assignment proper one minute and improper the next, and the officer who
    made it would have no way to show which it was.
    """
    from nemesis.db.models.complaint import Complaint

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            work_order_id, cluster_id = await make_work_order(
                session, tenant_id=tenant_id, category="pothole", report_count=2
            )
            # A third report joins later with a different classification.
            from tests.dedup_fixtures import make_member

            await make_member(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                category="lighting",
                reported_at=instant(5),
            )

            assert (
                await assignment.category_of(
                    session, tenant_id=tenant_id, work_order_id=work_order_id
                )
                == "pothole"
            )
            # And an unclassified first report is skipped rather than returned
            # as ``None``: the question is what the incident is about, and a
            # degraded classifier on one report is not an answer.
            await session.execute(
                update(Complaint)
                .where(Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id)
                .values(category=None)
            )
            assert (
                await assignment.category_of(
                    session, tenant_id=tenant_id, work_order_id=work_order_id
                )
                is None
            )


async def test_an_open_ended_certification_outranks_a_dated_one(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Reporting the nearer expiry would warn about a lapse that cannot happen.

    One firm certified on both the parent (no expiry) and the leaf (expiring)
    is certified for longer, and the candidate must say so — the expiry is shown
    to an officer as a reason to renew, so a false one is a false alarm.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            session.add(
                ContractorCertification(
                    tenant_id=tenant_id,
                    contractor_id=org.contractors["deshmukh"],
                    taxonomy_node_id=org.taxonomy["roads"],
                    valid_from=date(2025, 1, 1),
                    valid_until=None,
                )
            )
            await session.flush()
            field = await assignment.rank_contractors(
                session, tenant_id=tenant_id, policy=DEFAULT_POLICY, category="pothole", today=TODAY
            )

    by_id = {entry.contractor_id: entry for entry in field}
    assert by_id[org.contractors["deshmukh"]].certification_expires_on is None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _order(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> WorkOrder:
    return (
        await session.execute(
            select(WorkOrder).where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
        )
    ).scalar_one()


async def _assignment_payloads(
    session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID
) -> list[dict[str, object]]:
    rows = (
        await session.execute(
            select(Event.payload)
            .where(
                Event.tenant_id == tenant_id,
                Event.entity_id == entity_id,
                Event.event_type == "work_order_assigned",
            )
            .order_by(Event.sequence)
        )
    ).scalars()
    return [dict(row) for row in rows]


async def _assignment_payload(
    session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID
) -> dict[str, object] | None:
    payloads = await _assignment_payloads(session, tenant_id=tenant_id, entity_id=entity_id)
    return payloads[-1] if payloads else None
