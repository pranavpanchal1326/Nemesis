"""§12.5's re-score trigger — the cluster that turns dense after it was scored.

**Why this cannot be a second run of the severity stage.** The orchestrator keys
idempotency on ``pipeline:{stage}:{complaint_id}``, deliberately: the unit of
idempotency is the *stage*, not the event, because a provider that emitted two
events on its first run and three on a redelivery would otherwise half-run twice.
That rule makes a second severity scoring of one complaint unappendable by
construction — which is correct for retries and wrong for §12.5, where a report
scored on Monday genuinely needs re-scoring when four more arrive on Tuesday.

So the re-score is a sweep with a key of its own, and the key is the whole
correctness argument: ``severity:rescore:density:{complaint_id}``. **One density
re-score per complaint, ever.** That is not a simplification — ``ClusterDensityRule``
applies a single multiplier once a threshold is crossed, so crossing it again at
six reports, or at sixty, changes nothing about the score. A key that included the
report count would re-score on every arrival and append a stream of identical
events.

**The key is the guard; the filtering is an optimisation.** Everything this module
does before appending — resolving the rubric, checking the window, reading the
recorded ``density_multiplier`` — exists to avoid attempting writes that would be
no-ops. If every one of those filters were wrong, the idempotency key would still
make a second re-score impossible. That ordering matters because the filters read
a JSONB breakdown and compare a float, and neither is something to stake
correctness on.

**It is off for almost everybody.** ``ClusterDensityRule.enabled`` defaults to
false — the rule changes scores already published to citizens, so a tenant opts
in rather than discovering it — and this sweep resolves that flag per tenant
before it looks at a single complaint.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.config import get_settings
from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.domain.lifecycle import ComplaintStatus
from nemesis.events.store import EventStore
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.policy.resolver import RESOLVER, category_lineage
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.severity.incident import record_on_incident
from nemesis.severity.measure import measure
from nemesis.severity.score import score_complaint
from nemesis.tenancy.context import tenant_scope

log = get_logger(__name__)

#: Most complaints one sweep will re-score. A cap for the reason the SLA sweep
#: has one: the first tick after enabling the rule on a busy tenant could
#: otherwise re-score every complaint in every dense cluster in one transaction,
#: and the ones that do not fit are still due on the next tick.
RESCORE_BATCH_SIZE: int = 200

#: The cap on reports counted by the ``cluster_count`` component, matching
#: ``severity.stage``. Both read the model default rather than live settings, so
#: a re-score and an initial score of the same complaint cannot disagree because
#: of an env var.
_CLUSTER_COUNT_CAP = 10

#: The smallest ``report_count_threshold`` the policy model permits. A tenant
#: whose clusters are all below this could not fire the rule under *any* approved
#: document, so the sweep can exclude it before resolving its policy at all.
#:
#: Written down rather than introspected off the Pydantic field: reaching into
#: ``model_fields[...].metadata`` to recover a `gt` constraint is clever, breaks
#: silently when the annotation is restructured, and reads as magic. A test
#: asserts the two agree, which is the cheap half of the same guarantee.
MIN_DENSITY_THRESHOLD: int = 2

#: Complaint statuses worth re-scoring. A report that never got a score has
#: nothing to re-score, and one the §11.2 fail-safe pulled out of the pipeline
#: must not be quietly pulled back in by a background job.
_RESCORABLE = (ComplaintStatus.SCORED.value,)


@dataclass(frozen=True, slots=True)
class Rescored:
    complaint_id: uuid.UUID
    tenant_id: uuid.UUID
    cluster_id: uuid.UUID
    before: float
    after: float
    report_count: int


@dataclass(frozen=True, slots=True)
class RescoreResult:
    considered: int = 0
    rescored: tuple[Rescored, ...] = field(default_factory=tuple)
    #: Tenants whose rubric has the rule switched off, which is the default and
    #: therefore the overwhelmingly common case. Counted so a sweep that does
    #: nothing can be told apart from a sweep that found nothing.
    tenants_skipped: int = 0


async def _tenants_with_dense_clusters(session: AsyncSession, *, floor: int) -> list[uuid.UUID]:
    """Tenants holding at least one cluster big enough for any threshold to fire.

    ``floor`` is the smallest threshold the document model permits, so a tenant
    excluded here could not fire the rule under any policy. Narrowing by tenant
    first is what keeps the per-tenant policy resolution — which is the expensive
    part — proportional to tenants that could possibly be affected rather than to
    tenants that exist.
    """
    # A platform sweep across every tenant, the same shape the §27.2 SLA sweep
    # and the chain sweep have: this one query finds *which* tenants to look at,
    # and every read and write after it happens inside the tenant scope of the
    # row it belongs to. The `execution_options` is what the runtime guard in
    # `tenancy.guard` requires — the comment alone satisfies only the static
    # check, which is how this was first written and why it raised at execution.
    rows = await session.execute(
        # tenant-scope-exempt: platform-wide; per-tenant work is scoped below.
        select(ComplaintCluster.tenant_id)
        .where(ComplaintCluster.report_count >= floor)
        .group_by(ComplaintCluster.tenant_id)
        .execution_options(nemesis_tenant_scope_exempt=True)
    )
    return [row[0] for row in rows.all()]


async def _candidates(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    threshold: int,
    limit: int,
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """``(complaint_id, cluster_id)`` for scored complaints in dense clusters.

    Ordered by the cluster's report count descending, so when the cap binds the
    most-reported incidents — the ones §12.5 exists to escalate — are re-scored
    first rather than an arbitrary page.
    """
    rows = await session.execute(
        select(Complaint.id, Complaint.cluster_id)
        .join(ComplaintCluster, ComplaintCluster.id == Complaint.cluster_id)
        .where(
            Complaint.tenant_id == tenant_id,
            ComplaintCluster.tenant_id == tenant_id,
            Complaint.status.in_(_RESCORABLE),
            ComplaintCluster.report_count >= threshold,
        )
        .order_by(ComplaintCluster.report_count.desc(), Complaint.id)
        .limit(limit)
    )
    return [(row[0], row[1]) for row in rows.all() if row[1] is not None]


async def _already_escalated(
    session: AsyncSession, *, tenant_id: uuid.UUID, complaint_id: uuid.UUID
) -> bool:
    """Whether this complaint's recorded breakdown already carries the multiplier.

    An optimisation, not the guard — see the module docstring. Reads the
    projected breakdown rather than replaying, because the question is only "is
    an append worth attempting".
    """
    breakdown = (
        await session.execute(
            select(Complaint.severity_breakdown).where(
                Complaint.tenant_id == tenant_id, Complaint.id == complaint_id
            )
        )
    ).scalar_one_or_none()
    if not isinstance(breakdown, dict):
        return False
    recorded = breakdown.get("density_multiplier", 1.0)
    if not isinstance(recorded, (int, float, str)):
        return False
    try:
        return float(recorded) > 1.0
    except (TypeError, ValueError):
        # A breakdown this build cannot read is not evidence that the escalation
        # happened. Attempting the append is safe; the key decides.
        return False


async def sweep(
    session: AsyncSession, *, now: datetime, limit: int = RESCORE_BATCH_SIZE
) -> RescoreResult:
    """Re-score complaints whose cluster turned dense after they were scored.

    ``now`` is taken rather than read for the reason ``sla.sweep`` states: a
    background job whose clock is internal can only be tested by waiting.
    """
    if now.tzinfo is None:
        raise ValueError(
            "rescore sweep needs a timezone-aware `now`; a naive instant would be "
            "compared against timestamptz columns in the worker's locale"
        )

    tenants = await _tenants_with_dense_clusters(session, floor=MIN_DENSITY_THRESHOLD)

    rescored: list[Rescored] = []
    considered = 0
    skipped = 0
    remaining = limit

    for tenant_id in tenants:
        if remaining <= 0:
            break
        with tenant_scope(tenant_id):
            resolved = await RESOLVER.severity_rubric(session, tenant_id=tenant_id)
            rubric = resolved.body
            if not rubric.cluster_density.enabled:
                skipped += 1
                continue

            candidates = await _candidates(
                session,
                tenant_id=tenant_id,
                threshold=rubric.cluster_density.report_count_threshold,
                limit=remaining,
            )
            for complaint_id, cluster_id in candidates:
                considered += 1
                if await _already_escalated(
                    session, tenant_id=tenant_id, complaint_id=complaint_id
                ):
                    continue

                state = (
                    await replay_entity(
                        session,
                        tenant_id=tenant_id,
                        entity_type="complaint",
                        entity_id=complaint_id,
                    )
                ).state
                before = float(state.get("severity_score") or 0.0)

                category = state.get("category")
                lineage = (
                    tuple(await category_lineage(session, tenant_id=tenant_id, category=category))
                    if isinstance(category, str)
                    else ()
                )
                measurements = await measure(
                    session,
                    tenant_id=tenant_id,
                    state=state,
                    cluster_report_count_cap=_CLUSTER_COUNT_CAP,
                    # The sweep's own clock, not a fresh read. A re-score is one
                    # unit of work and every staleness decision inside it must
                    # be made against the same instant, or a tile could be fresh
                    # for one complaint in the batch and stale for the next.
                    osm_settings=get_settings().osm,
                    now=now,
                )
                scored = score_complaint(
                    rubric,
                    measurements=measurements,
                    lineage=lineage,
                    reason="cluster_density",
                )
                if scored.density_multiplier == 1.0:
                    # The count crossed the threshold but the *window* did not:
                    # a slow trickle is not density. Nothing to record.
                    continue

                event = await EventStore(session).append(
                    entity_id=complaint_id,
                    event_type="severity_scored",
                    payload=scored.payload(policy_version=resolved.stamp),
                    tenant_id=tenant_id,
                    occurred_at=now,
                    # One density re-score per complaint, ever. See the module
                    # docstring: the multiplier is a step, not a function of the
                    # count, so a key carrying the count would append a stream of
                    # identical events as the cluster grew.
                    idempotency_key=f"severity:rescore:density:{complaint_id}",
                )
                if event.was_redelivery:
                    continue

                projection = await replay_entity(
                    session,
                    tenant_id=tenant_id,
                    entity_type="complaint",
                    entity_id=complaint_id,
                )
                await write_projection(session, tenant_id=tenant_id, result=projection)
                await outbox.enqueue(session, event)
                await record_on_incident(
                    session,
                    tenant_id=tenant_id,
                    cluster_id=cluster_id,
                    complaint_id=complaint_id,
                    score=scored.score,
                    policy_version=resolved.stamp,
                    occurred_at=now,
                    # Once per complaint, like the re-score it follows.
                    idempotency_key=f"severity:incident:density:{complaint_id}",
                )

                metrics.severity_scores.labels(reason=scored.reason).observe(scored.score)
                metrics.severity_density_rescores_total.inc()
                remaining -= 1
                rescored.append(
                    Rescored(
                        complaint_id=complaint_id,
                        tenant_id=tenant_id,
                        cluster_id=cluster_id,
                        before=before,
                        after=scored.score,
                        report_count=measurements.report_count,
                    )
                )
                log.info(
                    "severity_density_rescored",
                    complaint_id=str(complaint_id),
                    tenant_id=str(tenant_id),
                    cluster_id=str(cluster_id),
                    before=round(before, 4),
                    after=round(scored.score, 4),
                    density_multiplier=scored.density_multiplier,
                    report_count=measurements.report_count,
                    policy_version=resolved.stamp,
                    # Said in words on every one, because §12.5 is emphatic that
                    # this step must never be read as the Investigation Agent.
                    mechanism="threshold rule over report count and window",
                )

    return RescoreResult(considered=considered, rescored=tuple(rescored), tenants_skipped=skipped)


__all__ = [
    "MIN_DENSITY_THRESHOLD",
    "RESCORE_BATCH_SIZE",
    "RescoreResult",
    "Rescored",
    "sweep",
]
