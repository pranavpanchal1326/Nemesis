"""An incident's severity, recorded on the incident's own chain (ADR-0093).

A report is scored on its own chain; work is opened against the incident. This
module is the step between the two: it copies one report's score onto the
incident's chain as ``cluster_severity_recorded``, and
``projections.handlers`` combines the scores of the incident's members.

``reconcile`` is the repair. The scoring stage and the density sweep both write
the incident's event in the transaction that writes the score, so on a healthy
system it finds nothing. It exists for incidents that were scored before the
event did, and it repairs them by appending, so a rebuild keeps the result.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.event import EventChainHead
from nemesis.domain.lifecycle import EntityType
from nemesis.events.store import EventStore
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope

log = get_logger(__name__)

#: Most scores one tick records. The rest are still due on the next tick, so a
#: large backlog drains over several short transactions rather than one long one.
RECONCILE_BATCH_SIZE: Final = 500


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    considered: int
    recorded: int


def member_severity_payload(
    *, complaint_id: uuid.UUID, score: float, policy_version: str
) -> dict[str, Any]:
    return {
        "complaint_id": str(complaint_id),
        "score": score,
        "policy_version": policy_version,
    }


async def record_on_incident(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    cluster_id: uuid.UUID,
    complaint_id: uuid.UUID,
    score: float,
    policy_version: str,
    occurred_at: datetime,
    idempotency_key: str,
) -> bool:
    """Append one report's score to its incident and project it.

    Returns ``False`` when the key had already been used and nothing was written.
    """
    event = await EventStore(session).append(
        entity_id=cluster_id,
        event_type="cluster_severity_recorded",
        payload=member_severity_payload(
            complaint_id=complaint_id, score=score, policy_version=policy_version
        ),
        tenant_id=tenant_id,
        occurred_at=occurred_at,
        idempotency_key=idempotency_key,
    )
    if event.was_redelivery:
        return False
    projection = await replay_entity(
        session,
        tenant_id=tenant_id,
        entity_type=EntityType.COMPLAINT_CLUSTER.value,
        entity_id=cluster_id,
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)
    await outbox.enqueue(session, event)
    return True


async def reconcile(
    session: AsyncSession, *, now: datetime, limit: int = RECONCILE_BATCH_SIZE
) -> ReconcileResult:
    """Record every score its incident should reflect and does not.

    The test is the rule itself: an incident is never less severe than one of
    its reports. An incident that breaks it is missing that report's score.
    """
    # tenant-scope-exempt: platform-wide; each append below is scoped to its row's tenant.
    statement = (
        select(
            Complaint.tenant_id,
            Complaint.id,
            Complaint.cluster_id,
            Complaint.severity_score,
            Complaint.severity_policy_version,
        )
        .join(
            ComplaintCluster,
            (ComplaintCluster.id == Complaint.cluster_id)
            & (ComplaintCluster.tenant_id == Complaint.tenant_id),
        )
        # Sandbox tenants hold incidents that were written as rows and have no
        # chain. There is no history to append to, and appending would start one
        # that never says where the incident is.
        .join(
            EventChainHead,
            (EventChainHead.entity_id == ComplaintCluster.id)
            & (EventChainHead.tenant_id == Complaint.tenant_id)
            & (EventChainHead.entity_type == EntityType.COMPLAINT_CLUSTER.value)
            & (EventChainHead.sequence > 0),
        )
        .where(
            Complaint.severity_score.is_not(None),
            Complaint.severity_policy_version.is_not(None),
            or_(
                ComplaintCluster.current_severity.is_(None),
                ComplaintCluster.current_severity < Complaint.severity_score,
            ),
        )
        # Worst first, so when the cap binds the jobs that matter most are the
        # ones that stop reading as unscored.
        .order_by(Complaint.severity_score.desc(), Complaint.id)
        .limit(limit)
        .execution_options(nemesis_tenant_scope_exempt=True)
    )
    rows = (await session.execute(statement)).all()

    recorded = 0
    for tenant_id, complaint_id, cluster_id, score, policy_version in rows:
        with tenant_scope(tenant_id):
            if await record_on_incident(
                session,
                tenant_id=tenant_id,
                cluster_id=cluster_id,
                complaint_id=complaint_id,
                score=score,
                policy_version=policy_version,
                occurred_at=now,
                # Bounded by construction: one append per report, incident and
                # score, even if a row and its chain disagree about membership.
                idempotency_key=f"severity:incident:{cluster_id}:{complaint_id}:{score!r}",
            ):
                recorded += 1

    if rows:
        log.info(
            "incident_severity_reconciled",
            considered=len(rows),
            recorded=recorded,
            # Above zero on every tick means an incident's chain does not list a
            # report whose row points at it.
            already_recorded=len(rows) - recorded,
        )
    return ReconcileResult(considered=len(rows), recorded=recorded)


__all__ = [
    "RECONCILE_BATCH_SIZE",
    "ReconcileResult",
    "member_severity_payload",
    "reconcile",
    "record_on_incident",
]
