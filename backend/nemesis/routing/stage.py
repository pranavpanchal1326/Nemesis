"""The routing stage, as the pipeline sees it — §15.2.

Thin, like the dedup and severity stages, and for the same reason: everything
decidable is in ``policy.resolver.evaluate_routing`` (Phase 6's compiled
conditions) and in ``facts``/``work_orders``, which are testable without a
pipeline. This module owns ``StageContext``, metrics, and the question of when
*not* to act.

**Four outcomes, and each is a different sentence.** They are kept distinct in
the log and in a metric label because an operator diagnosing "work is not
arriving" needs to know which one is happening, and three of the four look
identical from the queue:

``no_document``
    The tenant has authored no routing rules. Nothing is misconfigured — it has
    simply not been configured, which is the state every new tenant starts in,
    because ``policy.baselines`` deliberately ships no routing baseline: the
    platform cannot invent a municipality's departments.
``unmatched``
    Rules exist and none matched. The ruleset is incomplete, and the fix is the
    missing rule. ``RoutingRules`` has no fallback department on purpose.
``department_missing``
    A rule matched and named a department that no longer exists or is inactive.
    Only reachable by deactivating a department *after* a rule was approved, and
    it must not route work into a unit that has been stood down.
``already_routed``
    The cluster already has a live work order, so this complaint joined an
    incident that is being handled. The common case for every report after the
    first, and not a problem at all.

**Why the halt on the first three.** ``ROUTING``'s declared degradation is
``HALTED_FOR_REVIEW`` and it is the last stage in the graph. A complaint that
cannot be routed has nowhere to go, and marking it scored-but-unrouted is exactly
what the triage queue exists to show. Returning a plain empty result instead
would leave it looking finished.
"""

from __future__ import annotations

import uuid

from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.pipeline.stages import StageContext, StageResult
from nemesis.policy.resolver import RESOLVER, category_lineage, evaluate_routing
from nemesis.routing import facts as facts_module
from nemesis.routing.work_orders import (
    WorkOrderPlan,
    created_event,
    department_id_for,
    open_work_order_for,
    sla_event,
    started_at_for,
)
from nemesis.sla import compute as sla_compute

log = get_logger(__name__)


async def routing_stage(ctx: StageContext) -> StageResult:
    """Decide which department owns this incident, and open the job."""
    resolved_rules = await RESOLVER.routing_rules(ctx.session, tenant_id=ctx.tenant_id)
    if resolved_rules is None:
        metrics.routing_decisions_total.labels(outcome="no_document").inc()
        log.info(
            "routing_no_document",
            complaint_id=str(ctx.complaint_id),
            consequence=(
                "the tenant has authored no routing rules, so this complaint is "
                "scored but unrouted; the platform ships no routing baseline because "
                "it cannot invent a municipality's departments"
            ),
        )
        return StageResult(halt=True, halt_reason="the tenant has no approved routing rules")

    category = ctx.state.get("category")
    lineage = (
        tuple(await category_lineage(ctx.session, tenant_id=ctx.tenant_id, category=category))
        if isinstance(category, str)
        else ()
    )
    # The SLA matrix is read for its *tiers*: `severity_tier` is a routing fact
    # and the bands that define it are policy, not an enum.
    sla = await RESOLVER.sla_matrix(ctx.session, tenant_id=ctx.tenant_id)
    inputs = await facts_module.gather(
        ctx.session,
        tenant_id=ctx.tenant_id,
        complaint_id=ctx.complaint_id,
        state=ctx.state,
        lineage=lineage,
        sla=sla.body,
    )

    decision = evaluate_routing(resolved_rules.body, inputs.facts)
    if decision.department_code is None:
        metrics.routing_decisions_total.labels(outcome="unmatched").inc()
        log.info(
            "routing_unmatched",
            complaint_id=str(ctx.complaint_id),
            category=category,
            severity_tier=inputs.severity_tier,
            zone_code=inputs.zone_code,
            report_count=inputs.report_count,
            policy_version=resolved_rules.stamp,
            consequence=(
                "no approved rule matched, so the complaint is unrouted; "
                "RoutingRules has no fallback department on purpose"
            ),
        )
        return StageResult(halt=True, halt_reason="no routing rule matched this complaint")

    department_id = await department_id_for(
        ctx.session, tenant_id=ctx.tenant_id, code=decision.department_code
    )
    if department_id is None:
        metrics.routing_decisions_total.labels(outcome="department_missing").inc()
        log.warning(
            "routing_department_missing",
            complaint_id=str(ctx.complaint_id),
            rule_id=decision.rule_id,
            department_code=decision.department_code,
            policy_version=resolved_rules.stamp,
            consequence=(
                "a matched rule names a department that does not exist or is "
                "inactive, so no work order was created; the rule was valid when "
                "approved and the department has been stood down since"
            ),
        )
        return StageResult(
            halt=True,
            halt_reason=f"routing rule {decision.rule_id} names an unavailable department",
        )

    cluster_id = ctx.state.get("cluster_id")
    if cluster_id is None:
        # Dedup runs before routing, so this means dedup degraded. A work order
        # is keyed to a cluster and NOT NULL, so there is nothing to create
        # against — and inventing a cluster here would fabricate an incident.
        metrics.routing_decisions_total.labels(outcome="unclustered").inc()
        log.warning(
            "routing_unclustered",
            complaint_id=str(ctx.complaint_id),
            consequence=(
                "the complaint belongs to no cluster, so there is no incident to "
                "open a work order against; dedup degraded earlier in the pipeline"
            ),
        )
        return StageResult(halt=True, halt_reason="the complaint has no cluster to route")

    existing = await open_work_order_for(
        ctx.session, tenant_id=ctx.tenant_id, cluster_id=cluster_id
    )
    plan = WorkOrderPlan(
        department_id=department_id,
        department_code=decision.department_code,
        rule_id=decision.rule_id,
        existing_id=existing,
    )
    if not plan.creates:
        metrics.routing_decisions_total.labels(outcome="already_routed").inc()
        log.info(
            "routing_already_routed",
            complaint_id=str(ctx.complaint_id),
            cluster_id=str(cluster_id),
            work_order_id=str(existing),
            note="this report joined an incident that already has a live work order",
        )
        return StageResult()

    work_order_id = uuid.uuid4()
    metrics.routing_decisions_total.labels(outcome="routed").inc()
    log.info(
        "routing_decided",
        complaint_id=str(ctx.complaint_id),
        cluster_id=str(cluster_id),
        work_order_id=str(work_order_id),
        department_code=decision.department_code,
        rule_id=decision.rule_id,
        # Every rule that matched, not only the one that won. §15.2's ordered
        # ruleset means an earlier rule can shadow a later one, and "why did
        # this not go to roads" is unanswerable without the full list.
        matched_rule_ids=list(decision.matched_rule_ids),
        severity_tier=inputs.severity_tier,
        zone_code=inputs.zone_code,
        report_count=inputs.report_count,
        policy_version=resolved_rules.stamp,
    )

    # §27.2's clock, started in the same transaction as the job it belongs to.
    # A work order that existed for even one tick without a deadline would be
    # invisible to the escalation sweep, which keys on `sla_escalate_at IS NOT
    # NULL` — so it would never escalate, and the gap would be undetectable
    # because the row looks complete.
    started_at = await started_at_for(ctx.session, tenant_id=ctx.tenant_id, cluster_id=cluster_id)
    sla_plan = await sla_compute.plan(
        ctx.session,
        tenant_id=ctx.tenant_id,
        matrix=sla.body,
        lineage=lineage,
        severity_tier=inputs.severity_tier,
        started_at=started_at,
    )
    log.info(
        "sla_assigned",
        work_order_id=str(work_order_id),
        response_deadline=sla_plan.response_deadline.isoformat(),
        resolution_deadline=sla_plan.resolution_deadline.isoformat(),
        escalate_at=sla_plan.escalate_at.isoformat(),
        started_at=started_at.isoformat(),
        calendar_code=sla_plan.calendar_code,
        severity_tier=sla_plan.severity_tier,
        # §13.4's seasonal spans, by label. The one thing a department disputing
        # a deadline always asks about, and the reason `Deadline` carries them.
        adjustments=sla_plan.adjustments,
        policy_version=sla.stamp,
    )

    return StageResult(
        emitted=(
            created_event(
                work_order_id=work_order_id,
                cluster_id=cluster_id,
                plan=plan,
                policy_version=resolved_rules.stamp,
            ),
            sla_event(
                work_order_id=work_order_id,
                sla_plan=sla_plan,
                policy_version=sla.stamp,
            ),
        )
    )


__all__ = ["routing_stage"]
