"""The Beat binding for §27.2's escalation sweep.

Nothing but a clock and a session. The sweep itself takes ``now`` as an argument
so it can be tested at an arbitrary instant without waiting, and this is the one
place the real clock is read — which keeps "what time is it" out of the module
whose correctness depends on it.

On the ``io`` queue, like the other scheduled work: it holds no model weights and
must not compete with the ``safety`` queue for a worker slot.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from nemesis.db.session import session_scope
from nemesis.observability.logging import get_logger
from nemesis.sla.sweep import SWEEP_BATCH_SIZE, sweep
from nemesis.worker.celery_app import QUEUE_IO, celery_app
from nemesis.worker.loop import run_async

logger = get_logger(__name__)


@celery_app.task(name="nemesis.sla.sweep_escalations", queue=QUEUE_IO, bind=False)
def sweep_sla_escalations(limit: int = SWEEP_BATCH_SIZE) -> dict[str, Any]:
    """Escalate every work order whose warning or deadline has passed."""
    return run_async(_sweep(limit))


async def _sweep(limit: int) -> dict[str, Any]:
    now = datetime.now(tz=UTC)
    async with session_scope() as session:
        result = await sweep(session, now=now, limit=limit)

    if result.escalated:
        logger.info(
            "sla_sweep_completed",
            scanned=result.scanned,
            breached=result.breached,
            approaching=result.approaching,
            # The gate clause's measurement. A worst-lateness above the Beat
            # interval means the sweep is falling behind, which is a different
            # problem from the deadlines being wrong and needs a different fix.
            worst_lateness_seconds=round(result.worst_lateness_seconds, 3),
            swept_at=now.isoformat(),
        )

    return {
        "scanned": result.scanned,
        "breached": result.breached,
        "approaching": result.approaching,
        "worst_lateness_seconds": result.worst_lateness_seconds,
        "swept_at": now.isoformat(),
    }
