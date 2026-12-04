"""§15 workflow transitions — **Phase 14 gate clause 3**.

*"Every workflow transition is an event; no status is directly editable."*

That clause has two halves and this file owns the first. The tests here show
that a status change produces an event, that the status column is a replay of
that event rather than a write beside it, and that the state machine refuses
every move it does not declare. The second half — that no module *outside*
``projections.writer`` can write the column at all — is a static check,
``scripts/check_work_order_status.py``, asserted from ``test_phase14_wiring``:
a runtime test cannot prove the absence of a code path, and a convention nobody
checks is a convention that lasts until the next deadline.

**The pure half is tested without a database on purpose.** ``target_status``,
``check`` and ``available`` are the functions a kanban asks "which buttons does
this card show", and a UI that offers a move the API will reject is a UI that
teaches its users to distrust it. Testing them as pure functions is what keeps
them callable from a route that has no session.
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.event import Event
from nemesis.db.models.organisation import User
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    WORK_ORDER_TRANSITIONS,
    AssigneeType,
    WorkOrderAction,
    WorkOrderStatus,
)
from nemesis.policy.documents import AssignmentPolicy
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import assignment, transitions
from nemesis.workflow.errors import (
    IllegalTransitionError,
    WorkflowValidationError,
    WorkOrderNotFoundError,
)
from tests.closure_fixtures import (
    activate_closure_policy,
    record_passing_verification,
    redacted_root,  # noqa: F401 - a fixture, requested by name below
    seed_report_chains,
)
from tests.conftest import postgres_required
from tests.workflow_fixtures import build_org, instant, make_work_order

pytestmark = [postgres_required, pytest.mark.integration]

CREATED = WorkOrderStatus.CREATED.value
ASSIGNED = WorkOrderStatus.ASSIGNED.value
IN_PROGRESS = WorkOrderStatus.IN_PROGRESS.value
PENDING = WorkOrderStatus.PENDING_VERIFICATION.value
CLOSED = WorkOrderStatus.CLOSED.value
DISPUTED = WorkOrderStatus.DISPUTED.value


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    """See ``test_dedup_stage.stage_environment`` for why this is autouse."""
    yield
    from nemesis.flags import close_flags

    await close_flags()


# ---------------------------------------------------------------------------
# The table, as a pure function
# ---------------------------------------------------------------------------


def test_every_declared_action_has_a_legal_origin_and_one_destination() -> None:
    """The table's own shape, asserted so a careless edit to it fails here.

    An action with an empty ``from`` set is an action nobody can ever take, and
    one whose destination is not a declared status is a status the projection
    will write and the enum does not know about.
    """
    statuses = {status.value for status in WorkOrderStatus}
    assert set(WORK_ORDER_TRANSITIONS) == set(WorkOrderAction)
    for action, (legal_from, destination) in WORK_ORDER_TRANSITIONS.items():
        assert legal_from, action
        assert legal_from <= statuses, action
        assert destination in statuses, action


def test_the_state_machine_has_no_path_that_hides_live_work() -> None:
    """There is no ``hold``, and no transition out of ``closed`` except a dispute.

    Both are design decisions worth an assertion rather than a comment. A
    ``hold`` status would take a job off the §27.2 escalation sweep — the sweep
    reads ``status NOT IN (terminal)`` and a parked job is not terminal, so
    "paused" work would breach silently while looking deliberate. And ``reopen``
    is offered only from ``disputed``, because reopening closed work is Phase
    15's closure loop with the citizen's confirmation window in front of it.
    """
    assert "hold" not in {status.value for status in WorkOrderStatus}
    assert WORK_ORDER_TRANSITIONS[WorkOrderAction.REOPEN][0] == frozenset({DISPUTED})
    from_closed = {
        action.value for action, (legal, _) in WORK_ORDER_TRANSITIONS.items() if CLOSED in legal
    }
    assert from_closed == {WorkOrderAction.DISPUTE.value}


@pytest.mark.parametrize(
    ("action", "current", "expected"),
    [
        (WorkOrderAction.ASSIGN, CREATED, ASSIGNED),
        (WorkOrderAction.ASSIGN, ASSIGNED, ASSIGNED),
        (WorkOrderAction.START, ASSIGNED, IN_PROGRESS),
        (WorkOrderAction.SUBMIT_FOR_VERIFICATION, IN_PROGRESS, PENDING),
        (WorkOrderAction.RETURN_FOR_REWORK, PENDING, IN_PROGRESS),
        (WorkOrderAction.CLOSE, PENDING, CLOSED),
        (WorkOrderAction.DISPUTE, CLOSED, DISPUTED),
        (WorkOrderAction.REOPEN, DISPUTED, IN_PROGRESS),
    ],
)
def test_a_legal_move_reports_where_it_lands(
    action: WorkOrderAction, current: str, expected: str
) -> None:
    assert transitions.target_status(action, current_status=current) == expected


@pytest.mark.parametrize(
    ("action", "current"),
    [
        (WorkOrderAction.START, CREATED),
        (WorkOrderAction.START, IN_PROGRESS),
        (WorkOrderAction.CLOSE, IN_PROGRESS),
        (WorkOrderAction.CLOSE, CREATED),
        (WorkOrderAction.SUBMIT_FOR_VERIFICATION, ASSIGNED),
        (WorkOrderAction.REOPEN, CLOSED),
        (WorkOrderAction.ASSIGN, CLOSED),
    ],
)
def test_an_illegal_move_is_refused_with_what_would_have_worked(
    action: WorkOrderAction, current: str
) -> None:
    """The refusal carries the legal origins, so a client can say why.

    "409 Conflict" on its own makes an operator guess. ``IllegalTransitionError``
    carries the set, the API renders it, and the officer reads "close is legal
    from pending_verification" instead of filing a bug.
    """
    with pytest.raises(IllegalTransitionError) as raised:
        transitions.target_status(action, current_status=current)
    assert raised.value.action == action.value
    assert raised.value.current == current
    assert set(raised.value.legal_from) == WORK_ORDER_TRANSITIONS[action][0]


def test_closing_work_that_was_never_started_is_the_case_this_prevents() -> None:
    """The one illegal move worth naming for itself.

    A job closed straight out of ``created`` has no evidence, no assignee and no
    elapsed time; it is how a breached SLA gets tidied away. The state machine
    makes it unreachable rather than discouraged.
    """
    with pytest.raises(IllegalTransitionError):
        transitions.target_status(WorkOrderAction.CLOSE, current_status=CREATED)


def test_assignment_is_refused_here_and_offered_to_a_client() -> None:
    """``check`` refuses ``assign``; ``available`` still reports it.

    Those are two different questions. "May this route do it" is no, because
    assignment has its own event and two writers would mean two payloads
    describing one decision. "What can be done to this job" is yes — an answer
    that omitted assignment to be tidy about code layout would be wrong about
    the domain.
    """
    with pytest.raises(WorkflowValidationError) as raised:
        transitions.check(WorkOrderAction.ASSIGN, current_status=CREATED)
    assert "/assignment" in str(raised.value)
    assert WorkOrderAction.ASSIGN.value in transitions.available(CREATED)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (CREATED, ("assign",)),
        (ASSIGNED, ("assign", "start")),
        (IN_PROGRESS, ("assign", "submit_for_verification")),
        (PENDING, ("close", "dispute", "return_for_rework")),
        (CLOSED, ("dispute",)),
        (DISPUTED, ("reopen",)),
    ],
)
def test_the_available_actions_are_sorted_and_complete(
    status: str, expected: tuple[str, ...]
) -> None:
    """Sorted, because this list renders a row of buttons that should not move."""
    assert transitions.available(status) == expected


def test_a_terminal_status_offers_nothing_a_client_can_mistake_for_progress() -> None:
    assert transitions.available(CLOSED) == (WorkOrderAction.DISPUTE.value,)


# ---------------------------------------------------------------------------
# Gate clause 3 — the transition is an event, and the status is its replay
# ---------------------------------------------------------------------------


async def test_a_transition_appends_an_event_and_the_status_follows_from_it(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**Gate clause 3, the positive case.**

    The assertion that matters is not "the status changed" — it is that the
    status now equals what the *log* says, and that deleting the projection and
    replaying would produce it again. So the test reads the event payload and
    the column and insists they agree, rather than trusting the write it just
    made.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await _walk_to(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                status=ASSIGNED,
            )

            result = await transitions.transition(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                action=WorkOrderAction.START,
                actor_id=org.users["crew"],
                actor_label="crew",
                now=instant(1),
            )

            assert result.from_status == ASSIGNED
            assert result.to_status == IN_PROGRESS
            event = await _latest_transition(session, tenant_id=tenant_id, entity_id=work_order_id)
            assert event["action"] == WorkOrderAction.START.value
            assert event["from_status"] == ASSIGNED
            assert event["to_status"] == IN_PROGRESS
            assert event["actor_label"] == "crew"
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == event["to_status"]
            assert order.last_action == WorkOrderAction.START.value
            assert order.last_action_at == instant(1)


@pytest.mark.usefixtures("redacted_root")
async def test_every_status_a_work_order_reaches_is_backed_by_a_transition_event(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**Gate clause 3, as a whole-life assertion.**

    Walk one job from ``created`` to ``closed`` and back out through a dispute,
    then count: every status after the first has exactly one event that produced
    it, and the chain of ``from_status``/``to_status`` pairs is continuous. A gap
    would mean a status arrived from somewhere other than the log, which is the
    defect the clause is about.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, cluster_id = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await _walk_to(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                status=ASSIGNED,
            )
            # **Phase 15 made this test produce evidence.** `close` is gated on a
            # passing before/after comparison, so a walk to `closed` that only
            # issued transitions stopped being a legal life story the day that
            # clause landed — and the honest repair is to verify a repaired pair
            # the way a city does, not to exempt the test. The comparison itself
            # is `test_closure_verification.py`'s subject; here it is setup, and
            # it has to happen from `pending_verification` like the real thing.
            await activate_closure_policy(session, tenant_id=tenant_id)
            # A passing verification resolves the cluster's reports, and a
            # complaint's status is written from its *own* chain (§9.1) — so the
            # reports need real chains before anything can resolve them.
            await seed_report_chains(session, tenant_id=tenant_id, cluster_id=cluster_id)

            for index, action in enumerate(
                (
                    WorkOrderAction.START,
                    WorkOrderAction.SUBMIT_FOR_VERIFICATION,
                    WorkOrderAction.RETURN_FOR_REWORK,
                    WorkOrderAction.SUBMIT_FOR_VERIFICATION,
                    WorkOrderAction.CLOSE,
                    WorkOrderAction.DISPUTE,
                    WorkOrderAction.REOPEN,
                ),
                start=1,
            ):
                if action is WorkOrderAction.CLOSE:
                    await record_passing_verification(
                        session,
                        tenant_id=tenant_id,
                        work_order_id=work_order_id,
                        cluster_id=cluster_id,
                        org=org,
                        now=instant(index),
                    )
                await transitions.transition(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    action=action,
                    actor_id=org.users["crew"],
                    actor_label="crew",
                    reason="because the evidence was not enough",
                    now=instant(index),
                )

            payloads = await _transitions(session, tenant_id=tenant_id, entity_id=work_order_id)
            assert [entry["action"] for entry in payloads] == [
                "start",
                "submit_for_verification",
                "return_for_rework",
                "submit_for_verification",
                "close",
                "dispute",
                "reopen",
            ]
            for earlier, later in itertools.pairwise(payloads):
                assert earlier["to_status"] == later["from_status"]
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == payloads[-1]["to_status"] == IN_PROGRESS


async def test_the_same_move_twice_is_refused_rather_than_silently_accepted(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A double-clicked button must teach the operator something.

    An idempotency key derived from the action would make the second call
    succeed and append nothing, which reads to the officer as "it worked twice".
    The state machine already rejects it — ``in_progress`` is not in ``start``'s
    origin set — and the refusal is the honest answer.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await _walk_to(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                status=ASSIGNED,
            )
            await transitions.transition(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                action=WorkOrderAction.START,
                actor_id=None,
                actor_label="crew",
                now=instant(1),
            )

            with pytest.raises(IllegalTransitionError):
                await transitions.transition(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    action=WorkOrderAction.START,
                    actor_id=None,
                    actor_label="crew",
                    now=instant(2),
                )

            events = await _transitions(session, tenant_id=tenant_id, entity_id=work_order_id)
            assert len(events) == 1


async def test_a_refused_transition_appends_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The log must not fill with attempts.

    An event per refusal would make the evidence trail unreadable and would
    record a status change that never happened. Refusals belong in the decision
    log (Phase 13) and in the response, not in the entity's own chain.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            before = await _event_count(session, tenant_id=tenant_id, entity_id=work_order_id)

            with pytest.raises(IllegalTransitionError):
                await transitions.transition(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    action=WorkOrderAction.CLOSE,
                    actor_id=None,
                    actor_label="officer",
                    reason="tidying up",
                    now=instant(1),
                )

            assert (
                await _event_count(session, tenant_id=tenant_id, entity_id=work_order_id) == before
            )


# ---------------------------------------------------------------------------
# Reasons, limits and the unhappy paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "action",
    sorted(transitions.ACTIONS_REQUIRING_REASON, key=lambda item: item.value),
)
async def test_the_transitions_somebody_will_ask_about_require_a_reason(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, action: WorkOrderAction
) -> None:
    """Rework, dispute and reopen are the ones a later reader asks *why* about.

    Blank is refused, and whitespace counts as blank — a required field that a
    space satisfies is a field that will be satisfied with a space.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            with pytest.raises(WorkflowValidationError) as raised:
                await transitions.transition(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    action=action,
                    actor_id=None,
                    actor_label="officer",
                    reason="   ",
                    now=instant(1),
                )
    assert "requires a reason" in str(raised.value)


async def test_a_reason_longer_than_the_limit_is_refused_before_the_state_machine(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Validated before the load, so an oversized payload costs one round trip."""
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            with pytest.raises(WorkflowValidationError) as raised:
                await transitions.transition(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    action=WorkOrderAction.DISPUTE,
                    actor_id=None,
                    actor_label="officer",
                    reason="x" * (transitions.MAX_REASON_LENGTH + 1),
                    now=instant(1),
                )
    assert str(transitions.MAX_REASON_LENGTH) in str(raised.value)


async def test_a_reason_is_stored_stripped_and_an_absent_one_as_null(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``""`` and ``None`` must not become two ways to say "no reason given"."""
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            await _walk_to(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                status=ASSIGNED,
            )
            await transitions.transition(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                action=WorkOrderAction.START,
                actor_id=None,
                actor_label="crew",
                reason="  ready to go  ",
                now=instant(1),
            )
            await transitions.transition(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                action=WorkOrderAction.SUBMIT_FOR_VERIFICATION,
                actor_id=None,
                actor_label="crew",
                reason="",
                now=instant(2),
            )

            payloads = await _transitions(session, tenant_id=tenant_id, entity_id=work_order_id)
            assert payloads[0]["reason"] == "ready to go"
            assert payloads[1]["reason"] is None


async def test_a_work_order_in_another_tenant_is_not_found_rather_than_forbidden(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    other_tenant_id: uuid.UUID,
) -> None:
    """A 404 that differs from a 403 tells a caller their guess was right.

    So the tenant predicate is in the statement and the miss is reported the
    same way an unknown id is. This is the one place a test can show that the
    two are indistinguishable from outside.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(other_tenant_id):
            foreign_id, _ = await make_work_order(session, tenant_id=other_tenant_id)
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            with pytest.raises(WorkOrderNotFoundError) as foreign:
                await transitions.load(session, tenant_id=tenant_id, work_order_id=foreign_id)
            with pytest.raises(WorkOrderNotFoundError) as absent:
                await transitions.load(session, tenant_id=tenant_id, work_order_id=uuid.uuid4())
    assert type(foreign.value) is type(absent.value)


async def test_a_transition_enqueues_the_event_for_the_outbox(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """§9.1: the state change, its event and its fan-out commit together.

    A webhook subscriber that learns about a closed job an hour later because
    the enqueue happened in a second transaction is the failure this asserts
    against.
    """
    from nemesis.db.models.outbox import OutboxMessage

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            await _walk_to(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                status=ASSIGNED,
            )
            await transitions.transition(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                action=WorkOrderAction.START,
                actor_id=None,
                actor_label="crew",
                now=instant(1),
            )
            queued = (
                await session.execute(
                    select(func.count())
                    .select_from(OutboxMessage)
                    .where(
                        OutboxMessage.tenant_id == tenant_id,
                        OutboxMessage.event_type == "work_order_transitioned",
                    )
                )
            ).scalar_one()
    assert queued == 1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _walk_to(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID, status: str
) -> None:
    """Get a job to ``assigned`` through the assignment path, not an ``UPDATE``.

    Assignment is the only way into ``assigned``, and ``assigned`` is the only
    status this file needs as a starting point — everything past it is a
    transition the test is actually about. Done through
    ``workflow.assignment.assign`` rather than a column write, because a fixture
    that edited the status would be setting up a state the product cannot reach
    and the gate clause says does not exist.
    """
    assert status == ASSIGNED, "the only status this helper reaches"
    staff_id = (
        await session.execute(
            select(User.id)
            .where(User.tenant_id == tenant_id, User.is_active.is_(True))
            .order_by(User.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    if staff_id is None:
        staff_id = (await build_org(session, tenant_id=tenant_id)).users["crew"]
    await assignment.assign(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        assignee_type=AssigneeType.STAFF,
        assignee_id=staff_id,
        policy=AssignmentPolicy(),
        actor_id=None,
        actor_label="dispatcher",
        now=instant(0.5),
    )


async def _order(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> WorkOrder:
    return (
        await session.execute(
            select(WorkOrder).where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
        )
    ).scalar_one()


async def _transitions(
    session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID
) -> list[dict[str, object]]:
    rows = (
        await session.execute(
            select(Event.payload)
            .where(
                Event.tenant_id == tenant_id,
                Event.entity_id == entity_id,
                Event.event_type == "work_order_transitioned",
            )
            .order_by(Event.sequence)
        )
    ).scalars()
    return [dict(row) for row in rows]


async def _latest_transition(
    session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID
) -> dict[str, object]:
    payloads = await _transitions(session, tenant_id=tenant_id, entity_id=entity_id)
    assert payloads
    return payloads[-1]


async def _event_count(session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID) -> int:
    return (
        await session.execute(
            select(func.count())
            .select_from(Event)
            .where(Event.tenant_id == tenant_id, Event.entity_id == entity_id)
        )
    ).scalar_one()
