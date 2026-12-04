"""§15.5 milestone evidence and the **simulated** fund release.

Two claims are worth a file of their own.

**Evidence means evidence.** A milestone recorded with neither a note nor a
media reference proves that a form was submitted, which is §6.1's *prove, don't
log* failure in one row. And a media reference must resolve to a *redacted*
artefact: the quarantine address is a working handle to an unblurred photograph,
so §22.1's fail-closed rule means it must not travel through an API at all. The
test for that passes a quarantine hash and insists it is refused — the version
of the lookup that searches both columns passes every other test here.

**Nothing moves money, and the names say so.** The event is
``fund_release_simulated``, the column is ``fund_released``, the response field
is ``simulated: true``, and §44 is why. The tests assert the label, not just the
behaviour: a release that worked correctly and was described as a payment would
be the single most misleading thing in this product.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.event import Event
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    AssigneeType,
    MilestoneStage,
    WorkOrderAction,
    WorkOrderStatus,
)
from nemesis.policy.documents import AssignmentPolicy
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import assignment, budget, milestones, transitions
from nemesis.workflow.errors import WorkflowConflictError, WorkflowValidationError
from tests.conftest import postgres_required
from tests.workflow_fixtures import (
    UNKNOWN_SHA,
    Org,
    build_org,
    force_status,
    instant,
    make_redacted_media,
    make_work_order,
    rate_card,
)

pytestmark = [postgres_required, pytest.mark.integration]

REDACTED_SHA = "b" * 64
QUARANTINE_SHA = "a" * 64


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    yield
    from nemesis.flags import close_flags

    await close_flags()


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------


async def test_a_milestone_needs_either_media_or_a_note(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Neither is refused; either alone is enough.

    A note alone is deliberately acceptable — a crew without signal writes "pit
    excavated, photographs to follow" and that is a real record. What is not
    acceptable is nothing.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)

            with pytest.raises(WorkflowValidationError) as raised:
                await milestones.record_evidence(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    stage=MilestoneStage.START,
                    media_sha256=None,
                    note="   ",
                    actor_id=None,
                    actor_label="crew",
                    now=instant(3),
                )
            assert "needs evidence" in str(raised.value)

            result = await milestones.record_evidence(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                stage=MilestoneStage.START,
                media_sha256=None,
                note="  pit excavated, photographs to follow  ",
                actor_id=None,
                actor_label="crew",
                now=instant(3),
            )
            assert result.stage == MilestoneStage.START.value
            payload = await _payload(
                session,
                tenant_id=tenant_id,
                entity_id=work_order_id,
                kind="milestone_evidence_uploaded",
            )
            assert payload["note"] == "pit excavated, photographs to follow"
            assert payload["media_sha256"] is None


async def test_a_quarantine_address_cannot_be_attached_as_evidence(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**§22.1 fail-closed, at the one place a hash arrives from outside.**

    The row has both addresses. Only the redacted one resolves — the quarantine
    hash is a working handle to an unblurred image, and a lookup that searched
    both columns would put one behind an API that promises redaction.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, cluster_id = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await make_redacted_media(
                session, tenant_id=tenant_id, cluster_id=cluster_id, digest=REDACTED_SHA
            )
            await _start(session, tenant_id=tenant_id, work_order_id=work_order_id, org=org)

            accepted = await milestones.record_evidence(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                stage=MilestoneStage.MID,
                media_sha256=REDACTED_SHA,
                note=None,
                actor_id=None,
                actor_label="crew",
                now=instant(3),
            )
            assert accepted.media_sha256 == REDACTED_SHA

            with pytest.raises(WorkflowValidationError) as raised:
                await milestones.record_evidence(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    stage=MilestoneStage.MID,
                    media_sha256=QUARANTINE_SHA,
                    note=None,
                    actor_id=None,
                    actor_label="crew",
                    now=instant(4),
                )
    assert "redaction stage" in str(raised.value)


@pytest.mark.parametrize("digest", ["not-a-hash", "AB" * 32, "b" * 63, "b" * 65, UNKNOWN_SHA])
async def test_a_media_reference_must_be_a_lowercase_hex_address_that_resolves(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, digest: str
) -> None:
    """Shape and existence, both. Uppercase hex is refused rather than normalised.

    Normalising would mean two spellings of one address, and the content-address
    equality the §11.1 duplicate search depends on would stop being equality.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            with pytest.raises(WorkflowValidationError):
                await milestones.record_evidence(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    stage=MilestoneStage.MID,
                    media_sha256=digest,
                    note=None,
                    actor_id=None,
                    actor_label="crew",
                    now=instant(3),
                )


async def test_media_from_another_tenant_does_not_resolve(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    other_tenant_id: uuid.UUID,
) -> None:
    """A content address is not an authorisation. The lookup is tenant-scoped."""
    async with sessions() as session, session.begin():
        with tenant_scope(other_tenant_id):
            await build_org(session, tenant_id=other_tenant_id)
            _, foreign_cluster = await make_work_order(session, tenant_id=other_tenant_id)
            await make_redacted_media(
                session,
                tenant_id=other_tenant_id,
                cluster_id=foreign_cluster,
                digest=REDACTED_SHA,
            )
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            with pytest.raises(WorkflowValidationError):
                await milestones.record_evidence(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    stage=MilestoneStage.MID,
                    media_sha256=REDACTED_SHA,
                    note=None,
                    actor_id=None,
                    actor_label="crew",
                    now=instant(3),
                )


async def test_evidence_accumulates_and_the_latest_stage_is_projected(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Every stage is kept; the column holds the most recent.

    The list is what the release gate reads — a single ``milestone_stage``
    column only remembers the last one, and "has completion evidence" is a
    question about the whole history.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            for index, stage in enumerate(
                (MilestoneStage.START, MilestoneStage.MID, MilestoneStage.COMPLETE), start=3
            ):
                await milestones.record_evidence(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    stage=stage,
                    media_sha256=None,
                    note=f"stage {stage.value}",
                    actor_id=None,
                    actor_label="crew",
                    now=instant(index),
                )

            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert [entry["stage"] for entry in order.milestones] == ["start", "mid", "complete"]
            assert order.milestone_stage == MilestoneStage.COMPLETE.value


async def test_evidence_about_finished_work_belongs_to_the_closure_loop(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Milestones are recorded while the job is live.

    Attaching "after" photographs to closed work is Phase 15's closure loop,
    which has the citizen's confirmation window in front of it — so the refusal
    names it rather than pretending this route is the place.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await force_status(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                status=WorkOrderStatus.CLOSED,
            )
            with pytest.raises(WorkflowConflictError) as raised:
                await milestones.record_evidence(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    stage=MilestoneStage.COMPLETE,
                    media_sha256=None,
                    note="after photographs",
                    actor_id=None,
                    actor_label="crew",
                    now=instant(3),
                )
    assert "closure loop" in str(raised.value)


async def test_an_unassigned_work_order_has_no_milestones_to_record(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Evidence of progress on work nobody is doing is not evidence of anything."""
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            with pytest.raises(WorkflowConflictError):
                await milestones.record_evidence(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    stage=MilestoneStage.START,
                    media_sha256=None,
                    note="started",
                    actor_id=None,
                    actor_label="crew",
                    now=instant(3),
                )


async def test_a_note_longer_than_the_limit_is_refused(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            with pytest.raises(WorkflowValidationError) as raised:
                await milestones.record_evidence(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    stage=MilestoneStage.START,
                    media_sha256=None,
                    note="x" * (milestones.MAX_NOTE_LENGTH + 1),
                    actor_id=None,
                    actor_label="crew",
                    now=instant(3),
                )
    assert str(milestones.MAX_NOTE_LENGTH) in str(raised.value)


# ---------------------------------------------------------------------------
# The simulated release
# ---------------------------------------------------------------------------


async def test_a_release_is_labelled_simulated_everywhere_it_is_recorded(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**§44's honesty requirement, asserted on the names rather than the behaviour.**

    The event type, the result flag and the projected column each have to say
    that nothing was paid. A correct release described as a payment would be the
    most misleading artefact in the product, and the label is the only thing
    standing between the two.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            await budget.allocate(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("10"))],
                funding_source=None,
                fiscal_year=None,
                actor_id=None,
                actor_label="officer",
                now=instant(3),
            )
            await milestones.record_evidence(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                stage=MilestoneStage.COMPLETE,
                media_sha256=None,
                note="work complete",
                actor_id=None,
                actor_label="crew",
                now=instant(4),
            )

            result = await milestones.release_funds(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                justification="verified against the completion photographs",
                actor_id=None,
                actor_label="officer",
                now=instant(5),
            )

            assert result.simulated is True
            assert result.amount == "9000.00"
            payload = await _payload(
                session,
                tenant_id=tenant_id,
                entity_id=work_order_id,
                kind="fund_release_simulated",
            )
            assert payload["amount"] == "9000.00"
            assert payload["justification"] == "verified against the completion photographs"
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.fund_released is True
            assert order.fund_release_amount == Decimal("9000.00")
            assert order.fund_released_at == instant(5)


async def test_a_release_without_completion_evidence_is_refused(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**The §15.5 gate.** Evidence at an earlier stage is not completion.

    A release against work nobody has evidenced is the failure the gate exists
    for, and a release at the ``mid`` stage would be an advance payment — which
    this product has no vocabulary for, so it is refused rather than approximated.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)

            with pytest.raises(WorkflowConflictError) as bare:
                await milestones.release_funds(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    justification="trust me",
                    actor_id=None,
                    actor_label="officer",
                    now=instant(4),
                )
            assert "recorded: none" in str(bare.value)

            await milestones.record_evidence(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                stage=MilestoneStage.MID,
                media_sha256=None,
                note="halfway",
                actor_id=None,
                actor_label="crew",
                now=instant(5),
            )
            with pytest.raises(WorkflowConflictError) as midway:
                await milestones.release_funds(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    justification="halfway is enough",
                    actor_id=None,
                    actor_label="officer",
                    now=instant(6),
                )
    assert "advance payment" in str(midway.value)


async def test_a_release_requires_a_justification(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """It is simulated, and it is still the record an auditor reads."""
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            with pytest.raises(WorkflowValidationError) as raised:
                await milestones.release_funds(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    justification="  ",
                    actor_id=None,
                    actor_label="officer",
                    now=instant(4),
                )
    assert "justification" in str(raised.value)


async def test_a_second_release_is_refused(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Two records of one payment, with no way to choose between them.

    Checked against the projected flag rather than by counting events, because
    that is the field a reader would trust — and it is the field that would be
    wrong if the second release were allowed.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            await milestones.record_evidence(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                stage=MilestoneStage.COMPLETE,
                media_sha256=None,
                note="done",
                actor_id=None,
                actor_label="crew",
                now=instant(4),
            )
            await milestones.release_funds(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                justification="first and only",
                actor_id=None,
                actor_label="officer",
                now=instant(5),
            )

            with pytest.raises(WorkflowConflictError) as raised:
                await milestones.release_funds(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    justification="again",
                    actor_id=None,
                    actor_label="officer",
                    now=instant(6),
                )
            assert "already carries a release decision" in str(raised.value)
            assert (
                len(
                    await _payloads(
                        session,
                        tenant_id=tenant_id,
                        entity_id=work_order_id,
                        kind="fund_release_simulated",
                    )
                )
                == 1
            )


async def test_a_release_with_no_money_recorded_states_no_amount(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """An uncosted job releases ``None``, not zero.

    Zero would read as "a payment of nothing was approved", which is a
    statement; the absence of a budget is not.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            await milestones.record_evidence(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                stage=MilestoneStage.COMPLETE,
                media_sha256=None,
                note="done",
                actor_id=None,
                actor_label="crew",
                now=instant(4),
            )
            result = await milestones.release_funds(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                justification="no costing was entered for this job",
                actor_id=None,
                actor_label="officer",
                now=instant(5),
            )
    assert result.amount is None


async def test_the_released_amount_prefers_what_was_spent_over_what_was_budgeted(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Because a release is against an invoice, not against an estimate."""
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id = await _live_work_order(session, tenant_id=tenant_id, org=org)
            await budget.allocate(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("10"))],
                funding_source=None,
                fiscal_year=None,
                actor_id=None,
                actor_label="officer",
                now=instant(3),
            )
            await budget.record_spend(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("9"))],
                invoice_ref="INV-9",
                actor_id=None,
                actor_label="officer",
                now=instant(4),
            )
            await milestones.record_evidence(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                stage=MilestoneStage.COMPLETE,
                media_sha256=None,
                note="done",
                actor_id=None,
                actor_label="crew",
                now=instant(5),
            )
            result = await milestones.release_funds(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                justification="invoice INV-9 verified",
                actor_id=None,
                actor_label="officer",
                now=instant(6),
            )
    assert result.amount == "8100.00"


def test_this_system_has_no_disbursement_path() -> None:
    """The claim the simulated label makes, checked against the package.

    An absence, so it is checked statically: every name ``nemesis.workflow``
    imports or calls is collected from the AST and none of them belongs to a
    payment rail. Prose is excluded deliberately — the modules *discuss*
    disbursement at length, and a grep over the text would either fail on the
    docstrings that explain the simulation or have to be weakened until it
    proved nothing.

    This is the property a reader of the fund-release screen is being asked to
    believe, which is why it is asserted rather than asserted-in-a-comment.
    """
    import ast
    from pathlib import Path

    forbidden = ("razorpay", "stripe", "payout", "disburse", "netbanking", "paytm", "payment")
    names: set[str] = set()
    package = Path(milestones.__file__).parent
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.add(node.name)

    offenders = sorted(name for name in names if any(word in name.lower() for word in forbidden))
    assert offenders == [], offenders
    # And the one event about money leaving says what it is.
    assert "fund_release_simulated" in names | {
        constant
        for path in package.glob("*.py")
        for constant in _string_constants(path.read_text(encoding="utf-8"))
    }


def _string_constants(source: str) -> set[str]:
    import ast

    return {
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _start(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID, org: Org
) -> None:
    """Assign and start a job, through the event path."""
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
    await transitions.transition(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        action=WorkOrderAction.START,
        actor_id=None,
        actor_label="crew",
        now=instant(2),
    )


async def _live_work_order(session: AsyncSession, *, tenant_id: uuid.UUID, org: Org) -> uuid.UUID:
    work_order_id, _ = await make_work_order(
        session, tenant_id=tenant_id, department_id=org.departments["roads"]
    )
    await _start(session, tenant_id=tenant_id, work_order_id=work_order_id, org=org)
    return work_order_id


async def _order(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> WorkOrder:
    return (
        await session.execute(
            select(WorkOrder).where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
        )
    ).scalar_one()


async def _payloads(
    session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID, kind: str
) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(Event.payload)
            .where(
                Event.tenant_id == tenant_id,
                Event.entity_id == entity_id,
                Event.event_type == kind,
            )
            .order_by(Event.sequence)
        )
    ).scalars()
    return [dict(row) for row in rows]


async def _payload(
    session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID, kind: str
) -> dict[str, Any]:
    payloads = await _payloads(session, tenant_id=tenant_id, entity_id=entity_id, kind=kind)
    assert payloads, f"no {kind} event was appended"
    return payloads[-1]
