"""§21.2's verification step — the Phase 15 gate, executed.

**The gate clause is "a closure cannot reach ``resolved`` without a passing
SSIM delta — enforced in the state machine, not the UI", and this module plus
``domain.lifecycle`` is where that lives.** Three parts make it true, and all
three are needed:

1. ``verify`` is the only thing that appends ``ssim_verification_completed``,
   and it computes the verdict from the photographs rather than accepting one.
   There is no parameter a caller could pass to say "it passed".
2. ``domain.lifecycle.WORK_ORDER_TRANSITIONS`` makes ``close`` legal only from
   ``pending_verification``, and ``closure.verification.require_verified``
   refuses it unless a *passing* verification is on the chain. Both halves
   matter: the first is the state machine's own table, and the second is the
   rule the table cannot express, because "has a passing verification" is a
   fact about the log rather than about the current status.
3. ``scripts/check_closure_verification.py`` walks the AST of every backend
   module and fails the build if anything but this module appends that event
   type, or if any module outside it writes the ``ssim_passed`` projection key.
   Without it, 1 and 2 are a convention.

**Why the complaint's status moves here and not in a projector.** A projector
sees one entity's chain. The report becomes ``resolved`` because *its work
order* was verified, and the work order's cluster may hold forty reports — so
something above the projection layer has to append one
``complaint_closure_recorded`` per complaint in the cluster, in the same
transaction. That is this module, and ``events.catalog`` explains the
chain-per-entity rule it is obeying.

**What a failed verification does, and why it is not an error.** It appends the
event with ``passed: false``; the projector returns the work order to
``in_progress``; the crew's queue shows it again. No complaint status changes,
because nothing was resolved. The §21.2 loop treats "the evidence does not show
a repair" as an ordinary, expected answer — see ``closure.errors`` on why the
only thing that raises is a comparison that could not be *performed*.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.closure.errors import (
    ClosureConflictError,
    ClosureValidationError,
    VerificationFailedError,
)
from nemesis.closure.imaging import Comparison, compare
from nemesis.closure.reports import record_complaint_closure
from nemesis.db.models.trust import SubmissionMedia
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    EntityType,
    WorkOrderStatus,
    closure_verification_passed,
)
from nemesis.events.store import EventStore
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.policy.documents import ClosurePolicy
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.trust import stores
from nemesis.workflow import transitions

log = get_logger(__name__)

#: The only status a verification may be submitted from.
#:
#: ``pending_verification`` and not ``in_progress``: §21.2's sequence is
#: *department marks the work resolved* → *that triggers the request for a
#: before/after pair*, so the crew has already said it is finished and the work
#: order has already moved. Accepting a verification from ``in_progress`` would
#: let a comparison run against a job nobody has claimed to have completed,
#: which produces a passing SSIM on a half-finished repair and a citizen asked
#: to confirm it.
VERIFIABLE_STATUSES: frozenset[str] = frozenset({WorkOrderStatus.PENDING_VERIFICATION.value})


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """The verdict, the measurements behind it, and what it moved."""

    work_order_id: uuid.UUID
    passed: bool
    ssim_score: float
    ssim_frame_mean: float | None
    ssim_threshold: float
    perceptual_hash_matched: bool
    perceptual_hash_distance: int | None
    perceptual_hash_floor: int
    regions: int
    #: The reports whose status this moved to ``resolved``. Empty on a failure,
    #: because nothing was resolved.
    resolved_complaint_ids: tuple[uuid.UUID, ...]
    #: Why it failed, as a stable key — ``no_structural_change`` or
    #: ``photograph_resubmitted``. ``None`` when it passed.
    #:
    #: A key rather than a sentence for §19's reason: the browser owns the
    #: words. It is also the field an operator groups by to answer the only
    #: question this loop raises in week one — are crews submitting the same
    #: photograph twice, or photographing unrepaired roads?
    failure_reason: str | None
    event_sequence: int


async def verify(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    before_sha256: str,
    after_sha256: str,
    policy: ClosurePolicy,
    policy_version: str,
    actor_id: uuid.UUID | None,
    actor_label: str,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> VerificationResult:
    """Compare the pair, record the verdict, and move what it implies.

    **No ``passed`` parameter, and no way to add one without the static check
    failing.** That is the gate clause: the caller supplies two content
    addresses and the server decides.

    Everything in the caller's transaction — the event, the projection, the
    complaint events, the outbox rows — because §9.1 requires a state change
    and its event to commit together, and a work order that reached
    ``pending_verification`` without the verification that admitted it is a
    status somebody edited.
    """
    if before_sha256 == after_sha256:
        # Caught before the comparison rather than by it, because the comparison
        # would report a perfect similarity and a distance of zero and the
        # refusal would then read as "no structural change" — which sends a
        # crew out to re-photograph a road when the actual problem is that the
        # form posted the same address twice.
        raise ClosureValidationError(
            "the before and after photographs are the same artefact. §15's resubmission "
            "guard exists for the harder case where they differ by a re-encode; this one "
            "is the same content address twice, which is a client bug rather than a "
            "closure to judge."
        )

    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    if order.status not in VERIFIABLE_STATUSES:
        raise ClosureConflictError(
            f"work order {work_order_id} is {order.status}; a closure is verified from "
            f"{', '.join(sorted(VERIFIABLE_STATUSES))}. §21.2 runs the comparison after the "
            f"department has submitted the job as finished — use the "
            f"'submit_for_verification' transition first."
        )
    cluster_id = order.complaint_cluster_id
    session.expunge(order)

    before = await _redacted_bytes(
        session, tenant_id=tenant_id, sha256=before_sha256, role="before"
    )
    after = await _redacted_bytes(session, tenant_id=tenant_id, sha256=after_sha256, role="after")

    measured = compare(before, after)
    verdict = judge(measured, policy=policy)
    moment = now or datetime.now(tz=UTC)

    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="ssim_verification_completed",
        payload={
            "ssim_score": verdict.score,
            "threshold": policy.ssim_threshold,
            "passed": verdict.passed,
            "perceptual_hash_matched": verdict.hash_matched,
            "ssim_frame_mean": measured.frame_mean,
            "comparison_regions": measured.regions,
            "perceptual_hash_distance": measured.hamming_distance,
            "perceptual_hash_floor": policy.min_perceptual_distance,
            "before_media_sha256": before_sha256,
            "after_media_sha256": after_sha256,
        },
        tenant_id=tenant_id,
        actor_id=actor_id,
        correlation_id=correlation_id,
        occurred_at=moment,
    )
    await _materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    await outbox.enqueue(session, event)

    resolved: tuple[uuid.UUID, ...] = ()
    if verdict.passed:
        resolved = await record_complaint_closure(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            work_order_id=work_order_id,
            outcome="verified",
            ssim_score=verdict.score,
            actor_id=actor_id,
            correlation_id=correlation_id,
            now=moment,
        )

    metrics.closure_verifications_total.labels(
        result="passed" if verdict.passed else (verdict.failure_reason or "failed")
    ).inc()
    log.info(
        "closure_verification_completed",
        work_order_id=str(work_order_id),
        passed=verdict.passed,
        ssim_score=verdict.score,
        ssim_frame_mean=measured.frame_mean,
        threshold=policy.ssim_threshold,
        hamming_distance=measured.hamming_distance,
        policy_version=policy_version,
        resolved_complaints=len(resolved),
        failure_reason=verdict.failure_reason,
        actor=actor_label,
    )
    return VerificationResult(
        work_order_id=work_order_id,
        passed=verdict.passed,
        ssim_score=verdict.score,
        ssim_frame_mean=measured.frame_mean,
        ssim_threshold=policy.ssim_threshold,
        perceptual_hash_matched=verdict.hash_matched,
        perceptual_hash_distance=measured.hamming_distance,
        perceptual_hash_floor=policy.min_perceptual_distance,
        regions=measured.regions,
        resolved_complaint_ids=resolved,
        failure_reason=verdict.failure_reason,
        event_sequence=event.sequence,
    )


@dataclass(frozen=True, slots=True)
class Verdict:
    """The decision, separated from the measurement so it can be tested alone."""

    passed: bool
    score: float
    hash_matched: bool
    failure_reason: str | None


def judge(measured: Comparison, *, policy: ClosurePolicy) -> Verdict:
    """Apply the policy to a comparison. Pure, and the only inverter.

    **This function is the one place the SSIM comparison is inverted**, and the
    rest of the package returns similarities so there is nothing else to get
    backwards. A repair *reduces* similarity, so the test is ``<=``.

    **Both checks have to pass and the hash check is not a tiebreak.** A
    resubmitted photograph scores a near-perfect similarity, so the two signals
    disagree by construction on exactly the case that matters: the SSIM check
    already refuses an identical pair for the right-sounding wrong reason ("no
    structural change" rather than "you sent the same photograph"), and one
    JPEG re-encode is enough to move the score off 1.0 while leaving the dHash
    distance at zero. Reporting which check refused is what makes the two
    operationally distinguishable.

    **An unavailable hash distance is a refusal, not a waiver.** ``None`` means
    one of the images produced no dHash, so the resubmission guard cannot be
    applied — and a closure admitted with the fraud check skipped is worse than
    a closure refused, because nothing downstream records that it was skipped.
    """
    if measured.region_min is None:
        raise VerificationFailedError(
            "neither photograph had a comparable region: every part of both frames was "
            "featureless. That is not a failed comparison, it is an impossible one — two "
            "pictures of a blank wall, an overexposed frame, or a lens cap. The "
            "verification is refused rather than recorded, because a recorded failure "
            "would send a crew back to a job that may well be finished."
        )
    if measured.hamming_distance is None:
        raise VerificationFailedError(
            "a perceptual hash could not be computed for one of the photographs, so §15's "
            "resubmission guard cannot be applied to this pair. The verification is "
            "refused: a closure admitted with the fraud check silently skipped is worse "
            "than one refused, because nothing downstream would record that it was skipped."
        )

    hash_matched = measured.hamming_distance < policy.min_perceptual_distance
    changed = measured.region_min <= policy.ssim_threshold
    if hash_matched:
        return Verdict(
            passed=False,
            score=measured.region_min,
            hash_matched=True,
            failure_reason="photograph_resubmitted",
        )
    if not changed:
        return Verdict(
            passed=False,
            score=measured.region_min,
            hash_matched=False,
            failure_reason="no_structural_change",
        )
    return Verdict(passed=True, score=measured.region_min, hash_matched=False, failure_reason=None)


async def require_verified(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> None:
    """Refuse unless a passing verification is recorded. The gate's second half.

    **Read from the projected columns rather than by replaying the chain**, and
    the columns are safe to read for exactly one reason: ``ssim_passed`` and
    ``perceptual_hash_matched`` are written only by ``projections.writer``, which
    ``scripts/check_work_order_status.py`` and
    ``scripts/check_closure_verification.py`` both enforce. A replay here would
    be correct and would put a full chain fold on the path of every closure, for
    a fact the projection is already proven to agree with by the Phase 2 gate.

    **Both columns, not just ``ssim_passed``.** A resubmitted photograph is
    recorded with ``passed: false``, so the first column alone would be enough
    today — and it is read together with the hash flag so that the refusal can
    *name* which guard refused, and so a future payload that passed the SSIM
    check while matching the hash could never slip through this gate as well as
    through ``judge``.
    """
    row = (
        await session.execute(
            select(
                WorkOrder.ssim_passed,
                WorkOrder.perceptual_hash_matched,
                WorkOrder.ssim_score,
                WorkOrder.ssim_threshold,
            ).where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
        )
    ).first()
    if row is None:
        raise ClosureConflictError(f"no work order {work_order_id} in this tenant")
    passed, hash_matched, score, threshold = row
    if closure_verification_passed(ssim_passed=passed, perceptual_hash_matched=hash_matched):
        return
    if passed is None:
        raise ClosureConflictError(
            "this job has no recorded before/after verification, so it cannot be closed. "
            "§21.2's rule is that a closure is admitted by a structural comparison rather "
            "than by a department asserting one — submit the photograph pair for "
            "verification first. This is the Phase 15 gate clause and there is no "
            "override: the status column is written from the log by one projector."
        )
    raise ClosureConflictError(
        f"this job's verification did not pass"
        f"{' — the after photograph is the before photograph' if hash_matched else ''}"
        f" (score {score}, threshold {threshold}). A closure needs a passing "
        f"comparison; re-photograph the completed work and verify again."
    )


async def _redacted_bytes(
    session: AsyncSession, *, tenant_id: uuid.UUID, sha256: str, role: str
) -> bytes:
    """The bytes behind a redacted content address, or a refusal.

    Looked up by ``redacted_sha256`` for the reason
    ``workflow.milestones._require_redacted_artefact`` gives: the quarantine
    address is a working handle to an unblurred image and §22.1's fail-closed
    rule keeps it out of every API. The comparison therefore runs on *blurred*
    photographs, which is accepted and has a consequence worth naming — a face
    blur is a local change, so a pedestrian who walked through the "after" shot
    contributes a changed region. That is the same hole ``imaging``'s module
    docstring states about camera movement and it has the same answer: the
    citizen, and the dispute path.
    """
    if len(sha256) != 64 or not all(character in "0123456789abcdef" for character in sha256):
        raise ClosureValidationError(
            f"{role}_sha256 must be a lowercase hex SHA-256 — the content address of a "
            f"redacted artefact, as the review media route serves them"
        )
    row = (
        await session.execute(
            select(SubmissionMedia.redacted_uri, SubmissionMedia.raw_purged_at).where(
                SubmissionMedia.tenant_id == tenant_id,
                SubmissionMedia.redacted_sha256 == sha256,
            )
        )
    ).first()
    if row is None or row[0] is None:
        raise ClosureValidationError(
            f"no redacted artefact with that content address exists in this tenant "
            f"({role} photograph). A closure can only be verified against media the "
            f"redaction stage has processed — an address that resolved to a raw upload "
            f"would put an unblurred photograph of a street behind an API."
        )
    try:
        return stores.redacted_store().resolve(row[0]).read_bytes()
    except Exception as exc:
        # §22.4's retention sweep is the expected cause and the message says so,
        # because the operational answer differs: a purged "before" photograph
        # is a closure that can never be verified by comparison and has to be
        # decided by a human, while a missing file is an incident.
        raise VerificationFailedError(
            f"the {role} photograph's redacted artefact is not readable "
            f"({type(exc).__name__}). The most likely cause is §22.4's retention sweep: a "
            f"raw photograph is purged after the tenant's retention period, and a closure "
            f"verified against a report older than that has nothing left to compare. "
            f"docs/runbooks/closure-verification-unavailable.md has the decision path."
        ) from exc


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
    "VERIFIABLE_STATUSES",
    "Verdict",
    "VerificationResult",
    "judge",
    "require_verified",
    "verify",
]
