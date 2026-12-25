"""The severity-scoring stage, as the pipeline sees it.

Thin, for the reason ``dedup/stage.py`` is thin: everything decidable lives in
``measure`` and ``score``, which are callable without a pipeline, and this module
owns only what cannot be unit-tested without a database — ``StageContext``,
metrics, and the idempotency rule.

**Idempotency, and why it is a guard here rather than only in the orchestrator.**
The orchestrator keys redelivery on the first append, which is enough for a
stage that emits once. This one is *also* the re-scoring path: §12.5 re-runs
scoring on a complaint that already has a score, so "already scored" cannot mean
"do nothing" unconditionally. The rule is therefore narrower and stated: a
redelivered *initial* scoring is a no-op, and a re-score is allowed precisely
when the reason differs from the one already recorded and the rule actually
fires. Without that distinction a retry would either re-emit an identical score
or block a legitimate escalation, and both look like success.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from nemesis.config import get_settings
from nemesis.domain.lifecycle import EntityType
from nemesis.events.catalog import SEVERITY_SCORING_REASONS
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.pipeline.stages import EmittedEvent, StageContext, StageResult
from nemesis.policy.resolver import RESOLVER, category_lineage
from nemesis.severity.incident import member_severity_payload
from nemesis.severity.measure import measure
from nemesis.severity.score import score_complaint

log = get_logger(__name__)

#: Cap on reports counted by the ``cluster_count`` component. From
#: ``SeveritySettings``' model default rather than a live settings read, matching
#: what ``policy.baselines`` does and for the same reason: an env var that
#: shifted this would make the same complaint score differently on two workers,
#: and the policy version stamp would not explain the difference.
_CLUSTER_COUNT_CAP = 10


async def severity_scoring_stage(ctx: StageContext) -> StageResult:
    """Score one complaint against its tenant's approved rubric."""
    already = ctx.state.get("severity_score")
    reason = "initial" if already is None else "cluster_density"

    resolved = await RESOLVER.severity_rubric(ctx.session, tenant_id=ctx.tenant_id)
    rubric = resolved.body

    category = ctx.state.get("category")
    lineage = (
        tuple(await category_lineage(ctx.session, tenant_id=ctx.tenant_id, category=category))
        if isinstance(category, str)
        else ()
    )

    measurements = await measure(
        ctx.session,
        tenant_id=ctx.tenant_id,
        state=ctx.state,
        cluster_report_count_cap=_CLUSTER_COUNT_CAP,
        # Operational configuration only — where the OSM cache is fetched from
        # and how long a square is trusted. Nothing in it changes a score; the
        # scales and radii are constants in `enrichment.scales` precisely so
        # that two workers with different environments cannot score the same
        # complaint differently. That is the same rule `_CLUSTER_COUNT_CAP`
        # above follows, and the reason this is the one settings read in the
        # stage rather than in `measure`.
        osm_settings=get_settings().osm,
        now=datetime.now(tz=UTC),
    )
    scored = score_complaint(
        rubric,
        measurements=measurements,
        lineage=lineage,
        reason=reason,
    )

    if already is not None and scored.density_multiplier == 1.0:
        # Already scored, and §12.5's rule does not fire — so this is a
        # redelivery rather than an escalation. Emitting nothing makes the retry
        # a provable no-op, which is the shape `dedup_stage` uses for the same
        # situation.
        log.info(
            "severity_already_scored",
            complaint_id=str(ctx.complaint_id),
            score=float(already),
            note="redelivered stage and no density escalation; the earlier score stands",
        )
        return StageResult()

    metrics.severity_scores.labels(reason=scored.reason).observe(scored.score)
    for component in scored.missing_components:
        metrics.severity_missing_components_total.labels(component=component).inc()
    if scored.density_multiplier > 1.0:
        metrics.severity_density_rescores_total.inc()

    log.info(
        "severity_scored",
        complaint_id=str(ctx.complaint_id),
        score=scored.score,
        reason=scored.reason,
        components=scored.components,
        multiplier_applied=scored.multiplier_applied,
        floor_applied=scored.floor_applied,
        density_multiplier=scored.density_multiplier,
        # Said in words on every score, because a defaulted component and a
        # measured one are the same float in `components` and this is the only
        # place the difference is visible.
        missing_components=scored.missing_components,
        report_count=measurements.report_count,
        # §13.1 owes a citizen an explanation of their score, and the two
        # geography components are the ones a department will query: "a primary
        # road, with a school 40 m away" is an answer where "8.0 and 8.0" is not.
        road_class=None if measurements.geography is None else measurements.geography.road_class,
        nearest_amenity=(
            None if measurements.geography is None else measurements.geography.nearest_amenity
        ),
        poi_distance_m=(
            None if measurements.geography is None else measurements.geography.poi_distance_m
        ),
        policy_version=resolved.stamp,
        is_baseline=resolved.is_baseline,
    )

    emitted = [
        EmittedEvent(
            entity_type=EntityType.COMPLAINT,
            entity_id=ctx.complaint_id,
            event_type="severity_scored",
            payload=scored.payload(policy_version=resolved.stamp),
        )
    ]
    # Second, never first: the orchestrator detects a redelivery on the first
    # append. Absent only when dedup degraded and the report has no incident.
    cluster_id = ctx.state.get("cluster_id")
    if cluster_id is not None:
        emitted.append(
            EmittedEvent(
                entity_type=EntityType.COMPLAINT_CLUSTER,
                entity_id=uuid.UUID(str(cluster_id)),
                event_type="cluster_severity_recorded",
                payload=member_severity_payload(
                    complaint_id=ctx.complaint_id,
                    score=scored.score,
                    policy_version=resolved.stamp,
                ),
            )
        )
    return StageResult(emitted=tuple(emitted))


__all__ = ["SEVERITY_SCORING_REASONS", "severity_scoring_stage"]
