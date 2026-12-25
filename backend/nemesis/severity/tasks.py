"""The Beat bindings for §12.5's cluster-density re-score and ADR-0093's reconcile.

A clock and a session, like ``sla.tasks``. The sweep takes ``now`` as an argument
so it can be tested at an arbitrary instant, and this is the one place the real
clock is read.

**Scheduled far less often than the SLA sweep, and the difference is the point.**
An SLA breach is time-critical — the gate clause is about firing within one sweep
interval. A density re-score is not: it raises a severity that was already
recorded, the rule is off for almost every tenant, and re-scoring a complaint
three minutes later than theoretically possible costs nothing. Five minutes keeps
the policy resolution it performs per tenant proportionate to the value.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from nemesis.db.session import session_scope
from nemesis.observability.logging import get_logger
from nemesis.severity.incident import RECONCILE_BATCH_SIZE, reconcile
from nemesis.severity.rescore import RESCORE_BATCH_SIZE, sweep
from nemesis.worker.celery_app import QUEUE_IO, celery_app
from nemesis.worker.loop import run_async

logger = get_logger(__name__)


@celery_app.task(name="nemesis.severity.sweep_density_rescores", queue=QUEUE_IO, bind=False)
def sweep_density_rescores(limit: int = RESCORE_BATCH_SIZE) -> dict[str, Any]:
    """Re-score complaints whose cluster turned dense after they were scored."""
    return run_async(_sweep(limit))


async def _sweep(limit: int) -> dict[str, Any]:
    now = datetime.now(tz=UTC)
    async with session_scope() as session:
        result = await sweep(session, now=now, limit=limit)

    if result.rescored:
        logger.info(
            "severity_rescore_sweep_completed",
            considered=result.considered,
            rescored=len(result.rescored),
            # Counted so "the sweep did nothing" can be told apart from "the rule
            # is switched off everywhere", which is the default and therefore the
            # normal reason for a quiet sweep.
            tenants_skipped=result.tenants_skipped,
            swept_at=now.isoformat(),
        )

    return {
        "considered": result.considered,
        "rescored": len(result.rescored),
        "tenants_skipped": result.tenants_skipped,
        "swept_at": now.isoformat(),
    }


@celery_app.task(name="nemesis.severity.reconcile_incidents", queue=QUEUE_IO, bind=False)
def reconcile_incidents(limit: int = RECONCILE_BATCH_SIZE) -> dict[str, Any]:
    """Record scores that an incident's own chain does not yet carry (ADR-0093)."""
    return run_async(_reconcile(limit))


async def _reconcile(limit: int) -> dict[str, Any]:
    now = datetime.now(tz=UTC)
    async with session_scope() as session:
        result = await reconcile(session, now=now, limit=limit)

    return {
        "considered": result.considered,
        "recorded": result.recorded,
        "swept_at": now.isoformat(),
    }
