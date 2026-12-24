"""A crew's photograph, from the phone to the job's record — ADR-0083.

Three steps in two processes. ``accept`` runs in the request and writes one row.
``process`` runs in the worker that holds the face detector: it redacts, and only
then attaches the redacted copy through ``milestones.record_evidence``. ``sweep``
finds the rows whose task was lost.

**The quarantine address goes in and never comes out.** ``Accepted`` and
``JobEvidence`` are everything a route may return about an upload, and neither
has a field for an address or a hash.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from geoalchemy2 import Geometry
from sqlalchemy import ColumnElement, Integer, and_, cast, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import ComplaintCluster
from nemesis.db.models.evidence import EvidenceUpload
from nemesis.db.models.trust import SubmissionMedia
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    AssigneeType,
    EvidenceRefusal,
    EvidenceUploadState,
    MilestoneStage,
)
from nemesis.identity.scopes import Principal
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.pipeline.stages import StagePermanentError
from nemesis.policy.resolver import RESOLVER
from nemesis.trust.errors import RedactionFailedError, RedactionUnavailableError
from nemesis.trust.verification import redact_upload
from nemesis.workflow import milestones, queue
from nemesis.workflow.errors import WorkflowConflictError

log = get_logger(__name__)

#: How many jobs a phone is shown. A crew in gloves picks from three; the total
#: beside them says how many more there are.
MAX_JOBS: Final = 3

#: The stages the field screen offers. ``mid`` exists and has no button: the
#: closure compares a before with an after.
FIELD_STAGES: Final = (MilestoneStage.START, MilestoneStage.COMPLETE)

SWEEP_BATCH_SIZE: Final = 200
#: Gaps of 1, 2, 4, 8, 16, 32 and then 60 minutes: about a day in all.
MAX_RESENDS: Final = 29
_MAX_GAP_MINUTES: Final = 60


@dataclass(frozen=True, slots=True)
class Accepted:
    evidence_id: uuid.UUID
    work_order_id: uuid.UUID
    stage: str
    state: str
    #: The key had been seen before, and this is the first upload's answer.
    replayed: bool


@dataclass(frozen=True, slots=True)
class JobEvidence:
    """One stage of one job, as the person who photographs it needs to see it."""

    stage: str
    #: ``None`` when nothing has been sent for this stage yet.
    state: str | None
    refusal: str | None


@dataclass(frozen=True, slots=True)
class Job:
    row: queue.QueueRow
    latitude: float
    longitude: float
    evidence: tuple[JobEvidence, ...]


# ---------------------------------------------------------------------------
# The request's half
# ---------------------------------------------------------------------------


async def find(
    session: AsyncSession, *, tenant_id: uuid.UUID, idempotency_key: str
) -> EvidenceUpload | None:
    return (
        await session.execute(
            select(EvidenceUpload).where(
                EvidenceUpload.tenant_id == tenant_id,
                EvidenceUpload.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()


def require_live(order: WorkOrder) -> None:
    """Refuse now, while the person is still listening, rather than in the worker."""
    if order.status not in milestones.MILESTONE_STATUSES:
        raise WorkflowConflictError(
            f"work order {order.id} is {order.status}; photographs are accepted while the "
            f"job is live ({', '.join(sorted(milestones.MILESTONE_STATUSES))})."
        )


async def accept(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    stage: MilestoneStage,
    idempotency_key: str,
    quarantine_uri: str,
    actor_id: uuid.UUID,
    actor_label: str,
    now: datetime | None = None,
) -> Accepted:
    """Record that a photograph arrived. It is not evidence yet."""
    moment = now or datetime.now(tz=UTC)
    retention = (await RESOLVER.trust_thresholds(session, tenant_id=tenant_id)).body.retention
    inserted = (
        await session.execute(
            pg_insert(EvidenceUpload)
            .values(
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                stage=stage.value,
                idempotency_key=idempotency_key,
                quarantine_uri=quarantine_uri,
                actor_id=actor_id,
                actor_label=actor_label,
                purge_raw_after=moment + timedelta(days=retention.raw_media_days),
            )
            # Two sends of one key at once: the second waits here for the first
            # to commit, inserts nothing, and reads the first one's row.
            .on_conflict_do_nothing(constraint="uq_evidence_uploads_key")
            .returning(EvidenceUpload.id)
        )
    ).scalar_one_or_none()

    row = await find(session, tenant_id=tenant_id, idempotency_key=idempotency_key)
    if row is None:  # pragma: no cover — the insert above wrote it or found it
        raise WorkflowConflictError("the upload could not be recorded; send it again.")
    same = (row.work_order_id, row.stage, row.actor_id, row.quarantine_uri) == (
        work_order_id,
        stage.value,
        actor_id,
        quarantine_uri,
    )
    if not same:
        raise WorkflowConflictError(
            "that Idempotency-Key was already used for a different photograph, job or stage. "
            "A key names one photograph; a new one needs its own."
        )
    return Accepted(
        evidence_id=row.id,
        work_order_id=row.work_order_id,
        stage=row.stage,
        state=row.state,
        replayed=inserted is None,
    )


# ---------------------------------------------------------------------------
# The worker's half
# ---------------------------------------------------------------------------


async def process(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    evidence_id: uuid.UUID,
    correlation_id: str | None = None,
) -> str:
    """Redact one photograph and attach it. Returns the state it ended in.

    The row is locked for the whole of it, so a redelivered task waits, finds the
    row no longer pending, and does nothing.
    """
    row = (
        await session.execute(
            select(EvidenceUpload)
            .where(EvidenceUpload.tenant_id == tenant_id, EvidenceUpload.id == evidence_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        log.warning("evidence_upload_missing", evidence_id=str(evidence_id))
        return "missing"
    if row.state != EvidenceUploadState.PENDING.value:
        return row.state

    try:
        redacted = redact_upload(row.quarantine_uri)
    except RedactionFailedError:
        return await _refuse(session, row, EvidenceRefusal.UNREADABLE)
    except (RedactionUnavailableError, StagePermanentError) as exc:
        # No detector in this process, or no such file on this disk. Both are
        # faults of the deployment and say nothing about the photograph, so it
        # stays pending for the sweep.
        log.error("evidence_not_processed", evidence_id=str(evidence_id), detail=str(exc))
        return row.state
    metrics.media_faces_blurred.observe(redacted.result.faces_blurred)

    retention = (await RESOLVER.trust_thresholds(session, tenant_id=tenant_id)).body.retention
    now = datetime.now(tz=UTC)
    try:
        # A savepoint: when the job has moved on, neither the media row nor the
        # event may stay behind, and the refusal must.
        async with session.begin_nested():
            await session.execute(
                pg_insert(SubmissionMedia)
                .values(
                    tenant_id=tenant_id,
                    work_order_id=row.work_order_id,
                    kind="image",
                    content_type=redacted.result.content_type,
                    quarantine_uri=row.quarantine_uri,
                    quarantine_sha256=redacted.quarantine_sha256,
                    redacted_uri=redacted.result.uri,
                    redacted_sha256=redacted.result.sha256,
                    redacted_at=now,
                    faces_detected=redacted.result.faces_detected,
                    faces_blurred=redacted.result.faces_blurred,
                    detector_id=redacted.result.detector_id,
                    exif_present=redacted.exif_present,
                    exif_captured_at=redacted.captured_at,
                    captured_or_reported_at=redacted.captured_at or row.created_at,
                    purge_raw_after=row.purge_raw_after,
                    purge_exif_after=max(
                        row.purge_raw_after, row.created_at + timedelta(days=retention.exif_days)
                    ),
                )
                # The same picture sent for both stages is one artefact.
                .on_conflict_do_nothing(constraint="uq_submission_media_work_order_source")
            )
            await milestones.record_evidence(
                session,
                tenant_id=tenant_id,
                work_order_id=row.work_order_id,
                stage=MilestoneStage(row.stage),
                media_sha256=redacted.result.sha256,
                note=None,
                actor_id=row.actor_id,
                actor_label=row.actor_label,
                correlation_id=correlation_id,
                now=now,
            )
    except WorkflowConflictError:
        return await _refuse(session, row, EvidenceRefusal.JOB_MOVED_ON)

    recorded = EvidenceUploadState.RECORDED.value
    await _write(session, row, state=recorded)
    metrics.evidence_uploads_total.labels(outcome=recorded).inc()
    return recorded


async def _write(session: AsyncSession, row: EvidenceUpload, **values: Any) -> None:
    """An explicit ``UPDATE`` by tenant and id.

    Assigning to the loaded row would flush one by primary key alone, which the
    tenancy guard refuses.
    """
    await session.execute(
        update(EvidenceUpload)
        .where(EvidenceUpload.tenant_id == row.tenant_id, EvidenceUpload.id == row.id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )


async def _refuse(session: AsyncSession, row: EvidenceUpload, reason: EvidenceRefusal) -> str:
    refused = EvidenceUploadState.REFUSED.value
    await _write(session, row, state=refused, refusal=reason.value)
    metrics.evidence_uploads_total.labels(outcome=reason.value).inc()
    log.info(
        "evidence_upload_refused",
        evidence_id=str(row.id),
        work_order_id=str(row.work_order_id),
        reason=reason.value,
    )
    return refused


async def sweep(
    session: AsyncSession, *, now: datetime, limit: int = SWEEP_BATCH_SIZE
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Claim what has waited too long. Returns ``(tenant, upload)`` to send again.

    ``updated_at`` is the time of the last send, so writing ``resends`` is also
    what starts the next, longer wait.
    """
    gap = func.least(func.power(2, EvidenceUpload.resends), _MAX_GAP_MINUTES)
    rows = (
        (
            await session.execute(
                # tenant-scope-exempt: platform-wide sweep; the task it sends
                # re-enters each row's own tenant.
                select(EvidenceUpload)
                .where(
                    EvidenceUpload.state == EvidenceUploadState.PENDING.value,
                    EvidenceUpload.updated_at
                    < literal(now) - func.make_interval(0, 0, 0, 0, 0, cast(gap, Integer)),
                )
                .order_by(EvidenceUpload.updated_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
                .execution_options(nemesis_tenant_scope_exempt=True)
            )
        )
        .scalars()
        .all()
    )
    again: list[tuple[uuid.UUID, uuid.UUID]] = []
    for row in rows:
        if row.resends >= MAX_RESENDS:
            await _refuse(session, row, EvidenceRefusal.NOT_PROCESSED)
            continue
        await _write(session, row, resends=row.resends + 1, updated_at=now)
        again.append((row.tenant_id, row.id))
    return again


# ---------------------------------------------------------------------------
# The jobs a person is on
# ---------------------------------------------------------------------------


def theirs(principal: Principal) -> ColumnElement[bool]:
    """Assigned to this person, or to the firm their account belongs to.

    Separate from what their grant lets them see. A department head may read
    every job in the department and is sent to none of them.
    """
    mine = and_(
        WorkOrder.assigned_to_type == AssigneeType.STAFF.value,
        WorkOrder.assigned_to_id == principal.user_id,
    )
    if principal.contractor_id is None:
        return mine
    return or_(
        mine,
        and_(
            WorkOrder.assigned_to_type == AssigneeType.CONTRACTOR.value,
            WorkOrder.assigned_to_id == principal.contractor_id,
        ),
    )


async def list_jobs(
    session: AsyncSession,
    *,
    principal: Principal,
    condition: ColumnElement[bool] | None,
    now: datetime,
) -> tuple[tuple[Job, ...], int]:
    """At most ``MAX_JOBS``, most urgent first, and how many there are in all."""
    tenant_id = principal.tenant_id
    wanted = [WorkOrder.status.in_(milestones.MILESTONE_STATUSES), theirs(principal)]
    if condition is not None:
        wanted.append(condition)
    rows, total = await queue.list_queue(
        session, tenant_id=tenant_id, limit=MAX_JOBS, now=now, condition=and_(*wanted)
    )
    if not rows:
        return (), total

    point = cast(ComplaintCluster.centroid, Geometry)
    places = {
        cluster_id: (float(latitude), float(longitude))
        for cluster_id, latitude, longitude in (
            await session.execute(
                select(ComplaintCluster.id, func.ST_Y(point), func.ST_X(point)).where(
                    ComplaintCluster.tenant_id == tenant_id,
                    ComplaintCluster.id.in_([row.cluster_id for row in rows]),
                )
            )
        ).all()
    }
    evidence = await _evidence(
        session, tenant_id=tenant_id, work_order_ids=[row.work_order_id for row in rows]
    )
    return (
        tuple(
            Job(
                row=row,
                latitude=places[row.cluster_id][0],
                longitude=places[row.cluster_id][1],
                evidence=evidence[row.work_order_id],
            )
            for row in rows
        ),
        total,
    )


async def _evidence(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[JobEvidence, ...]]:
    """Each stage's newest upload, or what the job's own record says without one.

    The upload comes first because it is newer news: a job sent back for rework
    has a recorded photograph, and the one just taken is what the crew asks about.
    """
    uploads = {
        (work_order_id, stage): (state, refusal)
        for work_order_id, stage, state, refusal in (
            await session.execute(
                select(
                    EvidenceUpload.work_order_id,
                    EvidenceUpload.stage,
                    EvidenceUpload.state,
                    EvidenceUpload.refusal,
                )
                .distinct(EvidenceUpload.work_order_id, EvidenceUpload.stage)
                .where(
                    EvidenceUpload.tenant_id == tenant_id,
                    EvidenceUpload.work_order_id.in_(work_order_ids),
                )
                .order_by(
                    EvidenceUpload.work_order_id,
                    EvidenceUpload.stage,
                    EvidenceUpload.created_at.desc(),
                )
            )
        ).all()
    }
    recorded = {
        (work_order_id, entry.get("stage"))
        for work_order_id, trail in (
            await session.execute(
                select(WorkOrder.id, WorkOrder.milestones).where(
                    WorkOrder.tenant_id == tenant_id, WorkOrder.id.in_(work_order_ids)
                )
            )
        ).all()
        for entry in trail
        if entry.get("media_sha256")
    }

    def stage_of(work_order_id: uuid.UUID, stage: MilestoneStage) -> JobEvidence:
        key = (work_order_id, stage.value)
        if key in uploads:
            state, refusal = uploads[key]
            return JobEvidence(stage=stage.value, state=state, refusal=refusal)
        state = EvidenceUploadState.RECORDED.value if key in recorded else None
        return JobEvidence(stage=stage.value, state=state, refusal=None)

    return {
        work_order_id: tuple(stage_of(work_order_id, stage) for stage in FIELD_STAGES)
        for work_order_id in work_order_ids
    }


__all__ = [
    "FIELD_STAGES",
    "MAX_JOBS",
    "MAX_RESENDS",
    "Accepted",
    "Job",
    "JobEvidence",
    "accept",
    "find",
    "list_jobs",
    "process",
    "require_live",
    "sweep",
    "theirs",
]
