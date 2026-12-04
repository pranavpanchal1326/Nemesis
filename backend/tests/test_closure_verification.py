"""§21.2's verification — **Phase 15 gate clauses 1 and 2**.

*"A closure cannot reach ``resolved`` without a passing SSIM delta — enforced
in the state machine, not the UI."*
*"An identical or near-identical after-photo is rejected."*

Three halves, which is one more than the phrase suggests, and all three are
needed for the clause to mean anything:

**The entrance.** ``verification.verify`` computes the verdict. There is no
parameter a caller could use to assert one, and this file asserts the absence by
reading the function's own signature — because "there is no such parameter" is
the kind of claim that stops being true in a hurry and never fails a test that
only exercises the happy path.

**The exit.** ``workflow.transitions.transition`` refuses ``close`` unless the
projected verdict passes. The tests here walk a work order to
``pending_verification`` and try to close it in three states — unverified,
verified-and-failed, verified-and-passed — because the clause is about the two
refusals and only incidentally about the success.

**The absence.** That nothing *else* appends the event or writes the columns is
``scripts/check_closure_verification.py``, asserted from ``test_phase15_wiring``.
A runtime test cannot prove the absence of a code path.

The pure tests of ``judge`` come first and need no database: ``judge`` is the one
place the SSIM comparison is inverted, and a sign error there is the single
defect that would quietly pass every unrepaired road in a city.
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.closure import verification
from nemesis.closure.errors import (
    ClosureConflictError,
    ClosureValidationError,
    VerificationFailedError,
)
from nemesis.closure.imaging import Comparison, compare
from nemesis.db.models.complaint import Complaint
from nemesis.db.models.event import Event
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    ComplaintStatus,
    WorkOrderAction,
    WorkOrderStatus,
    closure_verification_passed,
)
from nemesis.policy.documents import ClosurePolicy
from nemesis.policy.resolver import RESOLVER
from nemesis.tenancy.context import tenant_scope
from nemesis.trust import stores
from nemesis.workflow import transitions
from nemesis.workflow.errors import WorkflowConflictError
from tests.closure_fixtures import (
    HASH_ONLY_CHANGE,
    activate_closure_policy,
    recoded,
    redacted_root,
    seed_report_chains,
    store_redacted,
    street_photograph,
    walk_to_pending_verification,
)
from tests.conftest import postgres_required
from tests.workflow_fixtures import build_org, instant, make_work_order

__all__ = ["redacted_root"]

PENDING = WorkOrderStatus.PENDING_VERIFICATION.value
IN_PROGRESS = WorkOrderStatus.IN_PROGRESS.value
CLOSED = WorkOrderStatus.CLOSED.value

#: **The gate clause says ``resolved`` and it means the *report*, not the job.**
#: There is no ``resolved`` work-order status: a passing verification leaves the
#: work order in ``pending_verification`` — the citizen's window is what comes
#: next — and moves every complaint in the cluster to ``resolved``. That is the
#: state a citizen is told about, and it is the one the clause protects.
RESOLVED_REPORT = ComplaintStatus.RESOLVED.value


def _policy(**overrides: object) -> ClosurePolicy:
    """The baseline body with fields replaced, for the pure ``judge`` tests."""
    defaults: dict[str, object] = {
        "ssim_threshold": 0.90,
        "min_perceptual_distance": 6,
        "confirmation_window_hours": 48,
        "auto_confirm_unconfirmed": True,
        "notification_channels": ("push", "in_app"),
        "dispute_reopens_work_order": True,
        "streak_display_minimum": 2,
    }
    return ClosurePolicy(**{**defaults, **overrides})  # type: ignore[arg-type]


def _measured(
    *, region_min: float | None, distance: int | None, frame_mean: float | None = 0.95
) -> Comparison:
    return Comparison(
        region_min=region_min,
        frame_mean=frame_mean,
        regions=12,
        windows=500,
        hamming_distance=distance,
    )


# ---------------------------------------------------------------------------
# judge — pure, and the only place the comparison is inverted
# ---------------------------------------------------------------------------


def test_a_repair_lowers_the_similarity_and_that_is_what_passes() -> None:
    """The direction of the comparison, asserted on its own.

    A repair *reduces* structural similarity, so the policy's threshold is an
    upper bound and the test is ``<=``. Written as two cases either side of the
    same threshold, because a sign error passes any single-sided test: inverting
    ``judge`` would make this test fail on both rows rather than on neither.
    """
    policy = _policy(ssim_threshold=0.90)

    changed = verification.judge(_measured(region_min=0.42, distance=20), policy=policy)
    unchanged = verification.judge(_measured(region_min=0.98, distance=20), policy=policy)

    assert changed.passed is True
    assert changed.failure_reason is None
    assert unchanged.passed is False
    assert unchanged.failure_reason == "no_structural_change"


def test_the_threshold_is_inclusive() -> None:
    """A score exactly at the threshold passes, because the policy is a bound.

    Stated as a test rather than left to the reader of one ``<=``: the boundary
    is where a tenant who tunes the number lands, and "0.90 means 0.90" is the
    only reading that makes a configured value mean what it says.
    """
    policy = _policy(ssim_threshold=0.90)

    assert verification.judge(_measured(region_min=0.90, distance=20), policy=policy).passed


def test_a_matching_perceptual_hash_refuses_even_a_low_similarity() -> None:
    """**Gate clause 2.** The hash is not a tiebreak; it is a veto.

    The pair here would pass the SSIM check comfortably — and must still be
    refused, because a distance of 2 means it is the same photograph. If the
    guard were only consulted when the SSIM check failed, a crew could pass a
    closure by re-encoding one photograph hard enough to move the structural
    score.
    """
    policy = _policy(ssim_threshold=0.90, min_perceptual_distance=6)

    verdict = verification.judge(_measured(region_min=0.20, distance=2), policy=policy)

    assert verdict.passed is False
    assert verdict.hash_matched is True
    assert verdict.failure_reason == "photograph_resubmitted"


def test_the_hash_floor_is_the_policy_field_and_not_a_constant() -> None:
    """One distance, two tenants, two verdicts. The field is load bearing."""
    measured = _measured(region_min=0.20, distance=5)

    assert not verification.judge(measured, policy=_policy(min_perceptual_distance=6)).passed
    assert verification.judge(measured, policy=_policy(min_perceptual_distance=4)).passed


@pytest.mark.parametrize(
    ("region_min", "distance", "fragment"),
    [
        (None, 20, "comparable region"),
        (0.42, None, "resubmission guard"),
    ],
)
def test_a_comparison_that_could_not_be_made_refuses_rather_than_failing(
    region_min: float | None, distance: int | None, fragment: str
) -> None:
    """Neither missing measurement is treated as a waiver.

    A missing region score is a photograph nobody could read; a missing hash is
    the fraud check skipped. Recording either as ``passed: false`` would send a
    crew back to a job that may be finished, and recording either as a pass
    would admit a closure with nothing checked. ``judge`` raises, which is a
    422 at the API and an incident in the metrics.
    """
    with pytest.raises(VerificationFailedError) as refusal:
        verification.judge(_measured(region_min=region_min, distance=distance), policy=_policy())

    assert fragment in str(refusal.value)


def test_verify_has_no_parameter_that_could_assert_a_verdict() -> None:
    """**Gate clause 1 at the entrance**, asserted against the signature itself.

    "The server decides" is a property of an interface, and the cheapest way to
    break it is a well-meaning ``passed: bool | None = None`` added for a
    backfill. This test is what makes that a build failure rather than a code
    review somebody was busy for.
    """
    parameters = set(inspect.signature(verification.verify).parameters)

    assert not parameters & {"passed", "verdict", "ssim_passed", "result", "override", "force"}
    assert {"before_sha256", "after_sha256", "policy"} <= parameters


def test_the_closure_predicate_refuses_a_passing_score_with_a_matching_hash() -> None:
    """The shared predicate's truth table, including the row nothing produces today.

    ``judge`` cannot currently emit ``passed: true`` alongside a matching hash,
    so this row of ``closure_verification_passed`` is unreachable through the
    live path — which is exactly why it is tested here. The predicate is read by
    both the state machine and ``require_verified``, and a future payload or an
    upcast v1 event that set the two flags independently must not open the gate.
    """
    assert closure_verification_passed(ssim_passed=True, perceptual_hash_matched=False)
    assert not closure_verification_passed(ssim_passed=True, perceptual_hash_matched=True)
    assert not closure_verification_passed(ssim_passed=False, perceptual_hash_matched=False)
    assert not closure_verification_passed(ssim_passed=None, perceptual_hash_matched=None)


# ---------------------------------------------------------------------------
# The database half
# ---------------------------------------------------------------------------

pytestmark_integration = [postgres_required, pytest.mark.integration]


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    """See ``test_dedup_stage.stage_environment`` for why this is autouse."""
    yield
    from nemesis.flags import close_flags

    await close_flags()


async def _verifiable(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    report_count: int = 3,
) -> tuple[uuid.UUID, uuid.UUID, object]:
    """A work order sitting in ``pending_verification``, with its org and cluster."""
    org = await build_org(session, tenant_id=tenant_id)
    work_order_id, cluster_id = await make_work_order(
        session,
        tenant_id=tenant_id,
        department_id=org.departments["roads"],
        report_count=report_count,
    )
    await seed_report_chains(session, tenant_id=tenant_id, cluster_id=cluster_id)
    await walk_to_pending_verification(
        session, tenant_id=tenant_id, work_order_id=work_order_id, org=org
    )
    return work_order_id, cluster_id, org


async def _verify(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    before: str,
    after: str,
    actor_id: uuid.UUID | None = None,
) -> verification.VerificationResult:
    resolved = await RESOLVER.closure_policy(session, tenant_id=tenant_id)
    return await verification.verify(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        before_sha256=before,
        after_sha256=after,
        policy=resolved.body,
        policy_version=resolved.stamp,
        actor_id=actor_id,
        actor_label="supervisor",
        now=instant(6),
    )


async def _status(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> WorkOrder:
    session.expire_all()
    return (
        await session.execute(
            select(WorkOrder).where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
        )
    ).scalar_one()


@postgres_required
@pytest.mark.integration
async def test_a_verified_repair_resolves_every_report_in_the_cluster(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """The pass case, and the chain-per-entity rule it obeys.

    The assertion that matters is not "the work order moved" — it is that each
    of the three reports has its **own** ``complaint_closure_recorded`` event.
    A projector sees one entity's chain, so a report that became ``resolved``
    because of a fact on the work order's chain would be a status no replay of
    the report could reproduce. §3.1's "one repair answers forty reports" is
    worth nothing if the thirty-nine cannot prove it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(session, tenant_id=tenant_id)
            await activate_closure_policy(session, tenant_id=tenant_id)
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
            )
            after = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                data=street_photograph(repaired=True),
            )

            result = await _verify(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                before=before,
                after=after,
            )

            assert result.passed is True
            assert result.failure_reason is None
            assert result.ssim_score <= result.ssim_threshold
            assert result.perceptual_hash_matched is False
            assert len(result.resolved_complaint_ids) == 3

            order = await _status(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == PENDING, "the job waits for the citizen, not for a crew"
            assert order.ssim_passed is True
            assert order.perceptual_hash_matched is False
            assert order.ssim_score == pytest.approx(result.ssim_score)
            assert order.ssim_threshold == pytest.approx(result.ssim_threshold)
            assert order.verified_at is not None

            # One event per report, on the report's own chain.
            for complaint_id in result.resolved_complaint_ids:
                count = (
                    await session.execute(
                        select(Event.sequence).where(
                            Event.tenant_id == tenant_id,
                            Event.entity_id == complaint_id,
                            Event.event_type == "complaint_closure_recorded",
                        )
                    )
                ).all()
                assert len(count) == 1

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
            assert set(statuses) == {RESOLVED_REPORT}


@postgres_required
@pytest.mark.integration
async def test_a_failing_comparison_returns_the_job_and_resolves_nothing(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """A failure is an ordinary outcome: recorded, not raised, and reversible.

    The work order goes back to ``in_progress`` — the crew's queue shows it
    again — and **no complaint status changes**, because nothing was resolved.
    A loop that moved the reports and then moved them back would have told
    forty citizens their pothole was fixed.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(session, tenant_id=tenant_id)
            await activate_closure_policy(session, tenant_id=tenant_id)
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
            )
            after = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                data=street_photograph(extra=HASH_ONLY_CHANGE),
            )

            result = await _verify(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                before=before,
                after=after,
            )

            assert result.passed is False
            assert result.failure_reason == "no_structural_change"
            assert result.resolved_complaint_ids == ()

            order = await _status(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == IN_PROGRESS
            assert order.ssim_passed is False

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
            assert RESOLVED_REPORT not in statuses
            assert not (
                await session.execute(
                    select(Event.id).where(
                        Event.tenant_id == tenant_id,
                        Event.event_type == "complaint_closure_recorded",
                    )
                )
            ).all()


@postgres_required
@pytest.mark.integration
async def test_a_resubmitted_photograph_is_rejected_and_says_which_guard_refused(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """**Gate clause 2, end to end.** Two different artefacts, one photograph.

    The two addresses differ — a re-encode at a lower quality — so the
    identical-address guard does not fire and the comparison actually runs. The
    verdict names the hash, not the structure, which is the operational
    difference: "you sent the same photograph" is a conversation with a
    contractor, and "the road has not changed" is a crew going back out.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(session, tenant_id=tenant_id)
            await activate_closure_policy(session, tenant_id=tenant_id)
            original = street_photograph()
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=original
            )
            after = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=recoded(original)
            )
            assert before != after

            result = await _verify(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                before=before,
                after=after,
            )

            assert result.passed is False
            assert result.failure_reason == "photograph_resubmitted"
            assert result.perceptual_hash_matched is True
            assert result.perceptual_hash_distance == 0

            order = await _status(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.perceptual_hash_matched is True
            assert order.status == IN_PROGRESS


@postgres_required
@pytest.mark.integration
async def test_the_same_content_address_twice_is_a_client_bug_not_a_verdict(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """Refused before the comparison, so the message sends the right person.

    The comparison would report a perfect similarity and a distance of zero,
    and the refusal would read as "no structural change" — which dispatches a
    crew when the actual fault is a form that posted one field twice.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(session, tenant_id=tenant_id)
            await activate_closure_policy(session, tenant_id=tenant_id)
            digest = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
            )

            with pytest.raises(ClosureValidationError) as refusal:
                await _verify(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    before=digest,
                    after=digest,
                )

            assert "same artefact" in str(refusal.value)


@postgres_required
@pytest.mark.integration
async def test_a_verification_is_only_accepted_from_pending_verification(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """A job nobody has claimed to have finished cannot be verified.

    §21.2's sequence is *department submits the work as finished* → *the pair is
    compared*. Accepting a comparison from ``in_progress`` would let a passing
    SSIM be recorded against a half-finished repair and a citizen be asked to
    confirm it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, cluster_id = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await activate_closure_policy(session, tenant_id=tenant_id)
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
            )
            after = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                data=street_photograph(repaired=True),
            )

            with pytest.raises(ClosureConflictError) as refusal:
                await _verify(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    before=before,
                    after=after,
                )

            assert "submit_for_verification" in str(refusal.value)


@postgres_required
@pytest.mark.integration
async def test_an_address_that_resolves_to_nothing_is_refused_as_a_request(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """An unknown content address is the caller's problem, not an incident.

    Separated from the next test deliberately: this one is a 422 the operator
    can act on, and a *purged* artefact is a closure that can never be verified
    by comparison. Collapsing them would make the §22.4 retention sweep look
    like a client bug.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(session, tenant_id=tenant_id)
            await activate_closure_policy(session, tenant_id=tenant_id)
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
            )

            with pytest.raises(ClosureValidationError) as refusal:
                await _verify(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    before=before,
                    after="b" * 64,
                )

            assert "no redacted artefact" in str(refusal.value)


@postgres_required
@pytest.mark.integration
async def test_a_purged_artefact_refuses_the_verification_rather_than_failing_it(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """The row resolves and the file is gone — §22.4's sweep, as an operator sees it.

    This has to be a refusal rather than a recorded failure: the closure cannot
    be decided by comparison at all and needs a human, and a ``passed: false``
    on the chain would instead tell a crew the road is not repaired.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(session, tenant_id=tenant_id)
            await activate_closure_policy(session, tenant_id=tenant_id)
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
            )
            after = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                data=street_photograph(repaired=True),
            )
            stores.redacted_store().path_for(before).unlink()

            with pytest.raises(VerificationFailedError) as refusal:
                await _verify(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    before=before,
                    after=after,
                )

            assert "not readable" in str(refusal.value)


@postgres_required
@pytest.mark.integration
async def test_close_is_refused_without_a_verification_and_after_a_failed_one(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """**Gate clause 1 at the exit, which is the clause itself.**

    Three attempts on one work order, in order, because the clause is about the
    refusals:

    1. ``close`` with nothing recorded → refused, and the message says to verify
       first rather than naming a score that does not exist.
    2. ``close`` after a verification that *failed* → refused. This is the
       attempt a department actually makes.
    3. ``close`` after one that passed → allowed.

    The refusal comes from ``workflow.transitions``, not from a route guard: a
    UI check would be the "enforced in the UI" the clause rules out, and the
    sweep, the Celery task and the gate script all reach the state machine
    without passing through a router.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, org = await _verifiable(
                session, tenant_id=tenant_id, report_count=1
            )
            await activate_closure_policy(session, tenant_id=tenant_id)

            async def close() -> None:
                await transitions.transition(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    action=WorkOrderAction.CLOSE,
                    actor_id=org.users["crew"],  # type: ignore[attr-defined]
                    actor_label="crew",
                    now=instant(9),
                )

            with pytest.raises(WorkflowConflictError) as unverified:
                await close()
            assert "no before/after verification" in str(unverified.value)

            original = street_photograph()
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=original
            )
            failing = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=recoded(original)
            )
            result = await _verify(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                before=before,
                after=failing,
            )
            assert result.passed is False

            # Back in `in_progress`, so walk it forward again and try once more.
            await transitions.transition(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                action=WorkOrderAction.SUBMIT_FOR_VERIFICATION,
                actor_id=org.users["crew"],  # type: ignore[attr-defined]
                actor_label="crew",
                now=instant(10),
            )
            with pytest.raises(WorkflowConflictError) as failed:
                await close()
            assert "did not pass" in str(failed.value)
            assert "no override" in str(failed.value)

            passing = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                data=street_photograph(repaired=True),
            )
            assert (
                await _verify(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    before=before,
                    after=passing,
                )
            ).passed is True

            # No third `submit_for_verification`: a *passing* verification leaves
            # the job in `pending_verification` — it is waiting for the citizen,
            # not for a crew — so `close` is legal from where it already is.
            await close()

            order = await _status(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.status == CLOSED


@postgres_required
@pytest.mark.integration
async def test_require_verified_and_the_state_machine_read_the_same_predicate(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """Two enforcement points, one answer, in both directions.

    They are separate functions in separate modules and they must never
    disagree — above all not in the permissive direction, where one of them
    would be a gate somebody could route around. Asserted by putting one work
    order through both before and after a passing verification.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(
                session, tenant_id=tenant_id, report_count=1
            )
            await activate_closure_policy(session, tenant_id=tenant_id)

            with pytest.raises(ClosureConflictError):
                await verification.require_verified(
                    session, tenant_id=tenant_id, work_order_id=work_order_id
                )
            order = await _status(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert not closure_verification_passed(
                ssim_passed=order.ssim_passed,
                perceptual_hash_matched=order.perceptual_hash_matched,
            )

            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
            )
            after = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                data=street_photograph(repaired=True),
            )
            await _verify(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                before=before,
                after=after,
            )

            await verification.require_verified(
                session, tenant_id=tenant_id, work_order_id=work_order_id
            )
            order = await _status(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert closure_verification_passed(
                ssim_passed=order.ssim_passed,
                perceptual_hash_matched=order.perceptual_hash_matched,
            )


@postgres_required
@pytest.mark.integration
async def test_the_recorded_event_carries_the_threshold_it_was_judged_against(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """A verdict is readable years later only if the bar is on the chain with it.

    The threshold is a tenant policy field and ``imaging`` is not
    scikit-image's number, so a score with no threshold beside it cannot be
    re-judged — and a deployment that re-fits the default would silently
    reinterpret every closure in the log. The event carries both, plus the two
    content addresses, so the comparison can be re-run.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(
                session, tenant_id=tenant_id, report_count=1
            )
            await activate_closure_policy(session, tenant_id=tenant_id, ssim_threshold=0.80)
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
            )
            after = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                data=street_photograph(repaired=True),
            )
            await _verify(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                before=before,
                after=after,
            )

            payload = (
                await session.execute(
                    select(Event.payload).where(
                        Event.tenant_id == tenant_id,
                        Event.entity_id == work_order_id,
                        Event.event_type == "ssim_verification_completed",
                    )
                )
            ).scalar_one()

            assert payload["threshold"] == pytest.approx(0.80)
            assert payload["before_media_sha256"] == before
            assert payload["after_media_sha256"] == after
            assert payload["passed"] is True
            assert payload["perceptual_hash_matched"] is False
            assert payload["comparison_regions"] > 0


@postgres_required
@pytest.mark.integration
async def test_the_measurement_in_the_event_reproduces_from_the_stored_artefacts(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    redacted_root: Path,
) -> None:
    """Re-run the comparison from the two addresses and get the recorded score.

    This is what makes the event evidence rather than an assertion: an auditor
    holding the chain can fetch both redacted artefacts and arrive at the same
    number. It is also the test that fails if the comparison ever becomes
    non-deterministic — a sampled window, a timestamp, a thread count.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, cluster_id, _ = await _verifiable(
                session, tenant_id=tenant_id, report_count=1
            )
            await activate_closure_policy(session, tenant_id=tenant_id)
            before_bytes = street_photograph()
            after_bytes = street_photograph(repaired=True)
            before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=before_bytes
            )
            after = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=cluster_id, data=after_bytes
            )

            result = await _verify(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                before=before,
                after=after,
            )

            store = stores.redacted_store()
            again = compare(store.path_for(before).read_bytes(), store.path_for(after).read_bytes())
            assert again.region_min == pytest.approx(result.ssim_score)
            assert again.hamming_distance == result.perceptual_hash_distance
