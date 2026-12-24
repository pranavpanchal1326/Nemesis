"""The worker and Beat bindings for crew evidence — ADR-0083.

``nemesis.workflow.process_evidence`` runs on the ``ml`` queue, because that is
the only image with the face detector. The sweep runs on ``io`` like every other
scheduled scan, and only sends the first task again.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from kombu.exceptions import OperationalError

from nemesis.db.session import session_scope
from nemesis.observability.logging import get_logger, set_correlation_id
from nemesis.tenancy.context import tenant_scope
from nemesis.worker.celery_app import QUEUE_IO, QUEUE_ML, celery_app
from nemesis.worker.loop import run_async
from nemesis.workflow import evidence

logger = get_logger(__name__)


@celery_app.task(name="nemesis.workflow.process_evidence", queue=QUEUE_ML, bind=False)
def process_evidence(
    tenant_id: str, evidence_id: str, correlation_id: str | None = None
) -> dict[str, Any]:
    """Redact one photograph and attach it to its job."""
    set_correlation_id(correlation_id)
    return run_async(_process(uuid.UUID(tenant_id), uuid.UUID(evidence_id), correlation_id))


async def _process(
    tenant_id: uuid.UUID, evidence_id: uuid.UUID, correlation_id: str | None
) -> dict[str, Any]:
    async with session_scope() as session:
        with tenant_scope(tenant_id):
            state = await evidence.process(
                session,
                tenant_id=tenant_id,
                evidence_id=evidence_id,
                correlation_id=correlation_id,
            )
    return {"evidence_id": str(evidence_id), "state": state}


def dispatch_evidence(
    *, tenant_id: uuid.UUID, evidence_id: uuid.UUID, correlation_id: str | None = None
) -> None:
    """Send one upload to the worker. Call it after the row has committed.

    A broker that is down is logged and not raised. The photograph is safe and
    the sweep will send it, so an error would only make the phone upload it twice.
    """
    try:
        process_evidence.apply_async(
            args=[str(tenant_id), str(evidence_id), correlation_id], queue=QUEUE_ML
        )
    except OperationalError as exc:
        logger.error(
            "evidence_dispatch_failed",
            evidence_id=str(evidence_id),
            error_type=type(exc).__name__,
        )


@celery_app.task(name="nemesis.workflow.sweep_evidence", queue=QUEUE_IO, bind=False)
def sweep_evidence(limit: int = evidence.SWEEP_BATCH_SIZE) -> dict[str, Any]:
    """Send again every photograph whose task was lost."""
    return run_async(_sweep(limit))


async def _sweep(limit: int) -> dict[str, Any]:
    async with session_scope() as session:
        again = await evidence.sweep(session, now=datetime.now(tz=UTC), limit=limit)
    # After the commit, so the worker finds the row unlocked.
    for tenant_id, evidence_id in again:
        dispatch_evidence(tenant_id=tenant_id, evidence_id=evidence_id)
    if again:
        logger.warning("evidence_resent", count=len(again))
    return {"resent": len(again)}


__all__ = ["dispatch_evidence", "process_evidence", "sweep_evidence"]
