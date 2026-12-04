"""The Beat binding for the OSM cache warmer.

A clock, a session and the settings, like ``sla.tasks`` and ``severity.tasks``.
The sweep takes ``now`` as an argument so it can be tested at an arbitrary
instant, and this is the one place the real clock is read.

**Scheduled on the ``io`` queue and nowhere near the ML one.** The work is a
single outbound HTTP request and a handful of inserts; putting it on the queue
that serves model inference would let a slow volunteer-run service sit behind a
worker that a citizen's classification is waiting for.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from nemesis.config import get_settings
from nemesis.db.session import session_scope
from nemesis.enrichment.warm import sweep
from nemesis.observability.logging import get_logger
from nemesis.worker.celery_app import QUEUE_IO, celery_app
from nemesis.worker.loop import run_async

logger = get_logger(__name__)


@celery_app.task(name="nemesis.enrichment.warm_osm_cache", queue=QUEUE_IO, bind=False)
def warm_osm_cache(limit: int | None = None) -> dict[str, Any]:
    """Fetch the OSM squares complaints have asked about, and refresh stale ones."""
    return run_async(_sweep(limit))


async def _sweep(limit: int | None) -> dict[str, Any]:
    now = datetime.now(tz=UTC)
    settings = get_settings().osm
    async with session_scope() as session:
        result = await sweep(session, settings=settings, now=now, limit=limit)

    if result.considered:
        logger.info(
            "osm_warm_sweep_completed",
            considered=result.considered,
            fetched=result.fetched,
            # Reported separately from `fetched` because an unmapped square is a
            # measured fact rather than a fetch problem — see `warm.WarmResult`.
            empty=result.empty,
            failed=result.failed,
            abandoned=result.abandoned,
            skipped_elements=result.skipped_elements,
            swept_at=now.isoformat(),
        )

    return {
        "considered": result.considered,
        "fetched": result.fetched,
        "empty": result.empty,
        "failed": result.failed,
        "abandoned": result.abandoned,
        "skipped_elements": result.skipped_elements,
        "swept_at": now.isoformat(),
    }


__all__ = ["warm_osm_cache"]
