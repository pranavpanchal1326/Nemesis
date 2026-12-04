"""Gathering the facts an approved routing rule is allowed to read.

**Why a module rather than a dict literal in the stage.** ``ROUTING_FACTS`` is a
contract with every approved routing document in every tenant, and
``policy.expressions`` gives an absent fact the semantics of a failed comparison.
So a fact this code forgets to supply does not raise — it silently makes every
rule that references it stop matching, and the only symptom is complaints
quietly going unrouted. ``policy.resolver.routing_facts`` already exists to stop
a typo at the call site; this module is what feeds it, and the reason it is worth
its own file is that three of the facts are *queries* rather than state reads.

**``zone_code`` is resolved by geometry, which closes a Phase 4 carry-forward.**
Phase 4 recorded that ``complaints.ward`` was matched to ``zones.code`` by value,
noted that Phase 5 shipped zones as the supersession of the ward label, and named
Phase 12 as where that would be made real. It is made real here: the zone is
found with ``ST_Covers`` against the stored boundary polygon, using the GiST
index ``ix_zones_boundary``. A string comparison against a free-text ward label
would route on a typo, and worse, would keep routing on it after the boundary was
redrawn.

**A zone with no boundary is not a failure.** §9.2's zones may carry a boundary
or not — a tenant that has not uploaded polygons has zones that are names. Those
cannot be resolved geometrically, so ``zone_code`` comes back absent and any rule
keyed on it does not match. That is the honest outcome and it is logged, because
"no rule matched" and "the fact the rule needed was unavailable" are different
problems with different fixes.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import ComplaintCluster
from nemesis.db.models.organisation import Zone
from nemesis.observability.logging import get_logger
from nemesis.policy.documents import SlaMatrix
from nemesis.policy.resolver import resolve_severity_tier, routing_facts

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RoutingInputs:
    """The facts, plus the two values the caller needs for its own records.

    ``severity_tier`` and ``report_count`` are returned alongside the fact
    mapping because the work order and its SLA both need them, and recomputing
    either would be a second place for the two to disagree.
    """

    facts: dict[str, Any]
    severity_tier: str | None
    report_count: int
    zone_code: str | None


async def _zone_code(
    session: AsyncSession, *, tenant_id: uuid.UUID, latitude: float | None, longitude: float | None
) -> str | None:
    """The zone whose boundary covers this point, if any.

    ``ST_Covers`` rather than ``ST_Contains``: a complaint reported exactly on a
    ward boundary is inside one of them, and ``ST_Contains`` is false for a point
    on the border — which would leave reports from the edge of every ward
    unrouted, a failure concentrated precisely where two departments already
    argue about responsibility.

    Ordered by ``depth`` descending so the most specific zone wins when
    boundaries nest, and then by ``code`` so a tie is stable rather than
    dependent on physical row order.
    """
    if latitude is None or longitude is None:
        return None
    point = func.ST_SetSRID(func.ST_MakePoint(longitude, latitude), 4326)
    row = (
        await session.execute(
            select(Zone.code)
            .where(
                Zone.tenant_id == tenant_id,
                Zone.is_active.is_(True),
                Zone.boundary.isnot(None),
                func.ST_Covers(Zone.boundary, point),
            )
            .order_by(Zone.depth.desc(), Zone.code)
            .limit(1)
        )
    ).scalar_one_or_none()
    return None if row is None else str(row)


async def _report_count(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_id: uuid.UUID | None
) -> int:
    """Reports in this complaint's cluster, or one if it has none.

    One rather than zero for an unclustered complaint: the report in hand is a
    report, and a ``report_count > 1`` rule evaluating against zero would behave
    identically to one evaluating against one while meaning something different.
    """
    if cluster_id is None:
        return 1
    row = (
        await session.execute(
            select(ComplaintCluster.report_count).where(
                ComplaintCluster.tenant_id == tenant_id, ComplaintCluster.id == cluster_id
            )
        )
    ).scalar_one_or_none()
    return 1 if row is None else int(row)


async def gather(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    complaint_id: uuid.UUID,
    state: Mapping[str, Any],
    lineage: tuple[str, ...],
    sla: SlaMatrix | None,
) -> RoutingInputs:
    """Build the fact mapping for one complaint.

    ``sla`` supplies the severity *tiers*, which is why an SLA document is read
    for a routing decision: ``severity_tier`` is a routing fact, and the tiers
    that define it are policy rather than an enum. A tenant with no SLA matrix
    has no tiers, so the fact is absent and a rule keyed on it does not match —
    rather than this inventing a band nobody approved.
    """
    cluster_id = state.get("cluster_id")
    report_count = await _report_count(session, tenant_id=tenant_id, cluster_id=cluster_id)
    zone_code = await _zone_code(
        session,
        tenant_id=tenant_id,
        latitude=state.get("latitude"),
        longitude=state.get("longitude"),
    )
    if zone_code is None:
        log.info(
            "routing_zone_unresolved",
            complaint_id=str(complaint_id),
            consequence=(
                "the zone_code fact is absent, so any routing rule keyed on it cannot "
                "match; the tenant may have zones without boundary polygons"
            ),
        )

    severity = state.get("severity_score")
    tier: str | None = None
    if sla is not None and severity is not None:
        tier = resolve_severity_tier(sla, score=float(severity))

    facts = routing_facts(
        category=state.get("category"),
        lineage=lineage,
        severity=None if severity is None else float(severity),
        severity_tier=tier,
        zone_code=zone_code,
        report_count=report_count,
        is_safety_triggered=bool(state.get("is_safety_flagged", False)),
        trust_score=state.get("trust_score"),
        locale=state.get("locale"),
        submitted_via=state.get("submitted_via"),
        tags=tuple(state.get("tags", ()) or ()),
    )
    return RoutingInputs(
        facts=facts, severity_tier=tier, report_count=report_count, zone_code=zone_code
    )


__all__ = ["RoutingInputs", "gather"]
