"""Milestone evidence, and the fund release that is **SIMULATED** (§15.5, §44).

**The honesty label is in the event type's name, not only in a field.** There is
no event in this system that records a disbursement, and there is no code path
that could write one: the type is ``fund_release_simulated``. A boolean
``simulated: true`` on an event called ``funds_released`` would be one careless
projector away from a log that claims a city paid somebody. §44 requires the
distinction to survive into the API, the UI and the data model, and the strongest
place to put it is the vocabulary itself.

**Evidence is referenced by content address, never uploaded here.** A milestone
points at an artefact already in the tenant's media store, by its *redacted*
SHA-256 — the same handle ``api.v1.review`` serves images under. Two
consequences, both deliberate:

* no code path in this module can name an unblurred image, which is what
  ``scripts/check_media_redaction.py`` asserts about the repository as a whole;
* uploading new evidence from a phone is ``workflow.evidence``, which calls this
  module only once the photograph has been redacted (ADR-0083). Verifying that
  the "after" photo shows a repaired road is Phase 15's closure loop. Phase 14
  owns the *workflow*: which stages a job has, what is attached to each, and
  what that lets a department do next.

**Why the milestone set is not configurable yet, stated rather than hidden.**
``MilestoneStage`` is three fixed stages (start, mid, complete). The §44 register
and ``DEFERRED_EVENT_TYPES`` both said the milestone set is "tenant workflow
data", and it should become a control-plane list — a bridge inspection has five
stages and a pothole has two. Making it data needs a stage-definition table, a
policy document and a migration, and Phase 14's gate does not turn on it, so the
enum stays and ``docs/BACKLOG.md`` carries the register row. What this module
does *not* do is pretend otherwise by accepting arbitrary stage strings.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.trust import SubmissionMedia
from nemesis.domain.lifecycle import EntityType, MilestoneStage, WorkOrderStatus
from nemesis.events.store import EventStore
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.workflow import transitions
from nemesis.workflow.errors import WorkflowConflictError, WorkflowValidationError

log = get_logger(__name__)

MAX_NOTE_LENGTH = 2000

#: The stage a fund-release decision requires evidence at. A release recorded
#: against ``start`` would be an advance payment, which is a contractual
#: arrangement this product has no vocabulary for and must not imply it has.
RELEASE_REQUIRES_STAGE: MilestoneStage = MilestoneStage.COMPLETE

#: Statuses a milestone may be recorded at. ``assigned`` is included because a
#: crew photographing the site before starting is the ``start`` milestone, and
#: refusing it would push that evidence outside the system.
MILESTONE_STATUSES: frozenset[str] = frozenset(
    {
        WorkOrderStatus.ASSIGNED.value,
        WorkOrderStatus.IN_PROGRESS.value,
        WorkOrderStatus.PENDING_VERIFICATION.value,
    }
)


@dataclass(frozen=True, slots=True)
class MilestoneResult:
    work_order_id: uuid.UUID
    stage: str
    media_sha256: str | None
    event_sequence: int


@dataclass(frozen=True, slots=True)
class FundReleaseResult:
    """The result of a decision that moves no money. See the module docstring."""

    work_order_id: uuid.UUID
    #: Always ``True`` in this type's lifetime, and named rather than implied:
    #: a reader of a log, an API response or a test should not have to know that
    #: there is no other kind.
    simulated: bool
    amount: str | None
    event_sequence: int


async def record_evidence(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    stage: MilestoneStage,
    media_sha256: str | None,
    note: str | None,
    actor_id: uuid.UUID | None,
    actor_label: str,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> MilestoneResult:
    """Attach evidence to a milestone.

    Either a media reference or a note is required, and that is the floor rather
    than a formality: a milestone with neither records that somebody pressed a
    button, which is exactly the "prove, don't log" failure §6.1 is about.
    """
    cleaned = (note or "").strip()
    if not cleaned and media_sha256 is None:
        raise WorkflowValidationError(
            "a milestone needs evidence: a redacted media reference, a note, or both. "
            "A stage recorded with neither proves only that the form was submitted."
        )
    if len(cleaned) > MAX_NOTE_LENGTH:
        raise WorkflowValidationError(
            f"note is {len(cleaned)} characters; the limit is {MAX_NOTE_LENGTH}"
        )

    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    if order.status not in MILESTONE_STATUSES:
        raise WorkflowConflictError(
            f"work order {work_order_id} is {order.status}; milestones are recorded while the "
            f"job is live ({', '.join(sorted(MILESTONE_STATUSES))}). Evidence about finished "
            f"work belongs to Phase 15's closure loop, which has the citizen's confirmation "
            f"window in front of it."
        )
    session.expunge(order)

    if media_sha256 is not None:
        await _require_redacted_artefact(session, tenant_id=tenant_id, sha256=media_sha256)

    moment = now or datetime.now(tz=UTC)
    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="milestone_evidence_uploaded",
        payload={
            "stage": stage.value,
            "media_sha256": media_sha256,
            "note": cleaned or None,
            "actor_id": str(actor_id) if actor_id else None,
            "actor_label": actor_label,
        },
        tenant_id=tenant_id,
        actor_id=actor_id,
        correlation_id=correlation_id,
        occurred_at=moment,
    )
    await _materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    await outbox.enqueue(session, event)

    metrics.milestone_evidence_total.labels(stage=stage.value).inc()
    log.info(
        "milestone_evidence_uploaded",
        work_order_id=str(work_order_id),
        stage=stage.value,
        has_media=media_sha256 is not None,
        actor=actor_label,
    )
    return MilestoneResult(
        work_order_id=work_order_id,
        stage=stage.value,
        media_sha256=media_sha256,
        event_sequence=event.sequence,
    )


async def release_funds(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    justification: str,
    actor_id: uuid.UUID | None,
    actor_label: str,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> FundReleaseResult:
    """Record a **simulated** release against the job's completion evidence.

    The gate is read from the replayed log rather than from a column, because
    the question is "has evidence been recorded at the completion stage", and a
    single ``milestone_stage`` column only remembers the most recent one.
    """
    cleaned = justification.strip()
    if not cleaned:
        raise WorkflowValidationError(
            "a fund release decision requires a justification. It is simulated, and it is "
            "still the record an auditor reads — admin_action.justification makes the same "
            "demand everywhere else in this system."
        )

    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    if order.fund_released:
        raise WorkflowConflictError(
            f"work order {work_order_id} already carries a release decision. A second one "
            f"would be a second record of one payment with no way to choose between them."
        )
    amount = order.actual_cost if order.actual_cost is not None else order.budgeted_cost
    session.expunge(order)

    projection = await replay_entity(
        session,
        tenant_id=tenant_id,
        entity_type=EntityType.WORK_ORDER.value,
        entity_id=work_order_id,
    )
    recorded = {
        str(entry.get("stage"))
        for entry in projection.state.get("milestones", [])
        if isinstance(entry, dict)
    }
    if RELEASE_REQUIRES_STAGE.value not in recorded:
        raise WorkflowConflictError(
            f"no evidence is recorded at the {RELEASE_REQUIRES_STAGE.value!r} milestone "
            f"(recorded: {', '.join(sorted(recorded)) or 'none'}). A release against work "
            f"nobody has evidenced is the §15.5 failure this gate exists for — and a "
            f"release at an earlier stage would be an advance payment, which this product "
            f"has no vocabulary for."
        )

    moment = now or datetime.now(tz=UTC)
    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="fund_release_simulated",
        payload={
            "amount": str(amount) if amount is not None else None,
            "justification": cleaned,
            "actor_id": str(actor_id) if actor_id else None,
            "actor_label": actor_label,
        },
        tenant_id=tenant_id,
        actor_id=actor_id,
        correlation_id=correlation_id,
        occurred_at=moment,
    )
    await _materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    await outbox.enqueue(session, event)

    metrics.fund_releases_simulated_total.inc()
    log.info(
        "fund_release_simulated",
        work_order_id=str(work_order_id),
        amount=str(amount) if amount is not None else None,
        actor=actor_label,
        note="SIMULATED — no disbursement path exists in this system (§44)",
    )
    return FundReleaseResult(
        work_order_id=work_order_id,
        simulated=True,
        amount=str(amount) if amount is not None else None,
        event_sequence=event.sequence,
    )


async def _require_redacted_artefact(
    session: AsyncSession, *, tenant_id: uuid.UUID, sha256: str
) -> None:
    """The reference must resolve to a *redacted* artefact in this tenant.

    Looked up by ``redacted_sha256``, so a caller holding a quarantine hash
    cannot attach it: the quarantine address is a working handle to an unblurred
    image, and §22.1's fail-closed rule means it must not travel through an API
    at all.
    """
    if len(sha256) != 64 or not all(char in "0123456789abcdef" for char in sha256):
        raise WorkflowValidationError(
            "media_sha256 must be a lowercase hex SHA-256 — the content address of a "
            "redacted artefact, as the review media route serves them"
        )
    found = (
        await session.execute(
            select(SubmissionMedia.id).where(
                SubmissionMedia.tenant_id == tenant_id,
                SubmissionMedia.redacted_sha256 == sha256,
            )
        )
    ).first()
    if found is None:
        raise WorkflowValidationError(
            "no redacted artefact with that content address exists in this tenant. A "
            "milestone can only reference media the redaction stage has already processed "
            "— an address that resolved to a raw upload would be an unblurred image behind "
            "an API."
        )


async def _materialise(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> None:
    projection = await replay_entity(
        session,
        tenant_id=tenant_id,
        entity_type=EntityType.WORK_ORDER.value,
        entity_id=work_order_id,
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)


__all__ = [
    "MAX_NOTE_LENGTH",
    "MILESTONE_STATUSES",
    "RELEASE_REQUIRES_STAGE",
    "FundReleaseResult",
    "MilestoneResult",
    "record_evidence",
    "release_funds",
]
