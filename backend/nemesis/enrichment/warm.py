"""Filling the OSM cache — the only module here that makes an outbound request.

A Beat sweep, with the same shape as ``sla.sweep`` and ``severity.rescore``: it
takes ``now`` as an argument, nothing sleeps, and the fetcher is injectable so
every branch is testable without a network.

**What it picks, and in what order.**

1. Squares a complaint asked about and nobody has fetched, oldest request first.
   A street somebody reported an hour ago matters more than one reported a
   moment ago, and ordering by request time is also what stops a busy area
   starving a quiet one forever.
2. Only if there is room left in the batch, squares whose features have expired.
   Second, deliberately: a stale road class is a slightly wrong number and a
   missing one is two absent components, so a cold square is always the better
   use of the one request this sweep is allowed to make.

**Why the batch is one square by default.** Overpass is run by volunteers under
a published fair-use policy. One query per tick is a rate this system can defend,
and a deployment that wants its whole city warm in an afternoon should point
``overpass_url`` at its own instance and raise ``warm_batch_size`` — which is
exactly the trade-off the setting exists to make visible rather than a limit
hidden in a loop.

**Why a failed square is kept and eventually abandoned.** ``attempts`` rises on
every try and the row goes to ``failed`` at ``max_fetch_attempts``. A
permanently failing square is almost always a malformed query or a boundary
problem rather than a blip, and retrying it every tick converts one bad square
into sustained load against the service that asked us not to. The row stays as
the record of *why* that area is unmeasured — ``enrichment.cache`` reads
``last_error`` and puts it in the log of every degraded score there — and
clearing it is a deliberate operator action the runbook describes.

**Why a successful fetch replaces rather than merges.** OSM edits delete things:
a clinic closes, a lane is downgraded to a footpath. A merge would keep the
deleted feature forever and the cache would drift one-way towards "more things
nearby than there are", which for ``poi_proximity`` means scores that only ever
rise. So the square's rows are deleted and rewritten, inside the sweep's
transaction, and the brief window where a square has no features is invisible to
a reader at the only isolation level this database runs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.config import OsmSettings
from nemesis.db.models.osm import OsmPoi, OsmRoad, OsmTile
from nemesis.enrichment.cache import STATUS_FAILED, STATUS_PENDING, STATUS_READY
from nemesis.enrichment.overpass import FetchResult, OverpassError, fetch_tile
from nemesis.enrichment.scales import tile_bounds
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger

log = get_logger(__name__)

#: A fetcher is anything that answers a bounding box with features. The real one
#: is ``overpass.fetch_tile``; the tests pass functions that return fixtures or
#: raise, which is how the failure, retry, abandon and empty-square branches are
#: exercised without pointing a test suite at a volunteer-run service.
Fetcher = Callable[..., Awaitable[FetchResult]]

#: Hard cap on squares considered in one sweep, independent of the configured
#: batch size. A guard rather than a policy: ``warm_batch_size`` is an operator
#: setting and a typo of 100000 would otherwise be a sweep that holds one
#: transaction open across a Beat interval.
MAX_BATCH: Final = 50


@dataclass(slots=True)
class WarmResult:
    """What one sweep did.

    Mutable, unlike most of the dataclasses in this codebase: the sweep
    accumulates into it as it walks the batch, and the alternative — building a
    per-tile outcome list and folding it afterwards — would be a second
    representation of the same five counters.

    ``empty`` is separated from ``fetched`` because an unmapped square is a
    *measured* fact that scores normally, and conflating the two would make a
    legitimately blank area read as a fetch problem.
    """

    considered: int = 0
    fetched: int = 0
    empty: int = 0
    failed: int = 0
    abandoned: int = 0
    skipped_elements: int = 0
    tiles: list[tuple[int, int, int]] = field(default_factory=list)


async def _due(
    session: AsyncSession, *, settings: OsmSettings, now: datetime, limit: int
) -> Sequence[tuple[UUID, int, int, int, int]]:
    """Squares to fetch this tick: cold ones first, then expired ones."""
    cold = (
        await session.execute(
            select(OsmTile.id, OsmTile.z, OsmTile.x, OsmTile.y, OsmTile.attempts)
            .where(
                OsmTile.status != STATUS_READY,
                OsmTile.attempts < settings.max_fetch_attempts,
            )
            .order_by(OsmTile.requested_at)
            .limit(limit)
        )
    ).all()
    rows = [tuple(row) for row in cold]
    if len(rows) >= limit:
        return rows

    stale = (
        await session.execute(
            select(OsmTile.id, OsmTile.z, OsmTile.x, OsmTile.y, OsmTile.attempts)
            .where(
                OsmTile.status == STATUS_READY,
                OsmTile.expires_at.isnot(None),
                OsmTile.expires_at <= now,
            )
            .order_by(OsmTile.expires_at)
            .limit(limit - len(rows))
        )
    ).all()
    rows.extend(tuple(row) for row in stale)
    return rows


async def _store(
    session: AsyncSession, *, tile_id: UUID, result: FetchResult, now: datetime, ttl_days: int
) -> None:
    """Replace a square's features and mark it ready. See the module docstring."""
    await session.execute(delete(OsmRoad).where(OsmRoad.tile_id == tile_id))
    await session.execute(delete(OsmPoi).where(OsmPoi.tile_id == tile_id))

    seen_roads: set[int] = set()
    for road in result.roads:
        # Overpass can return the same way twice when it matches both selectors.
        # Deduplicated here rather than relying on the unique constraint,
        # because a constraint violation would abort the sweep's transaction and
        # lose the squares already written in it.
        if road.osm_id in seen_roads:
            continue
        seen_roads.add(road.osm_id)
        wkt = ", ".join(f"{lon} {lat}" for lon, lat in road.points)
        session.add(
            OsmRoad(
                tile_id=tile_id,
                osm_id=road.osm_id,
                highway=road.highway,
                geom=func.ST_GeogFromText(f"SRID=4326;LINESTRING({wkt})"),
            )
        )
    seen_pois: set[int] = set()
    for poi in result.pois:
        if poi.osm_id in seen_pois:
            continue
        seen_pois.add(poi.osm_id)
        session.add(
            OsmPoi(
                tile_id=tile_id,
                osm_id=poi.osm_id,
                amenity=poi.amenity,
                geom=func.ST_GeogFromText(f"SRID=4326;POINT({poi.longitude} {poi.latitude})"),
            )
        )

    await session.execute(
        update(OsmTile)
        .where(OsmTile.id == tile_id)
        .values(
            status=STATUS_READY,
            fetched_at=now,
            expires_at=now + timedelta(days=ttl_days),
            road_count=len(seen_roads),
            poi_count=len(seen_pois),
            last_error=None,
            attempts=OsmTile.attempts + 1,
        )
    )


async def _record_failure(
    session: AsyncSession, *, tile_id: UUID, attempts: int, settings: OsmSettings, message: str
) -> bool:
    """Count the attempt, keep the message, and say whether we have given up."""
    abandoned = attempts + 1 >= settings.max_fetch_attempts
    await session.execute(
        update(OsmTile)
        .where(OsmTile.id == tile_id)
        .values(
            status=STATUS_FAILED if abandoned else STATUS_PENDING,
            attempts=attempts + 1,
            # Truncated, because this is a third party's error text going into a
            # row that an operator reads: a stack trace rendered into a log line
            # is noise, and the first 500 characters have always been the part
            # that says what happened.
            last_error=message[:500],
        )
    )
    return abandoned


async def _report_backlog(session: AsyncSession) -> int:
    """Set the gauge, and return what it was set to."""
    pending = (
        await session.execute(
            select(func.count()).select_from(OsmTile).where(OsmTile.status != STATUS_READY)
        )
    ).scalar_one()
    metrics.osm_tiles_awaiting_fetch.set(int(pending))
    return int(pending)


async def sweep(
    session: AsyncSession,
    *,
    settings: OsmSettings,
    now: datetime,
    limit: int | None = None,
    fetcher: Fetcher = fetch_tile,
) -> WarmResult:
    """Fetch the squares that are due, and record what happened to each.

    Returns rather than raises on a fetch failure: the sweep's job is to make
    progress on every square it was given, and one unreachable request must not
    cost the others. A database error is a different matter and does propagate,
    because the transaction is then not one this function can reason about.
    """
    if not settings.enabled:
        # Nothing to do, and said once rather than counted: a disabled
        # enrichment already reports itself on every score through
        # `system_degradation_total{reason="enrichment_disabled"}`, and a second
        # signal from the warmer would make a deliberate configuration look like
        # a recurring fault.
        return WarmResult()

    batch = min(limit or settings.warm_batch_size, MAX_BATCH)
    due = await _due(session, settings=settings, now=now, limit=batch)
    result = WarmResult(considered=len(due))

    for tile_id, z, x, y, attempts in due:
        south, west, north, east = tile_bounds(x, y, zoom=z)
        try:
            fetched = await fetcher(
                south=south,
                west=west,
                north=north,
                east=east,
                amenities=settings.poi_amenities,
                overpass_url=settings.overpass_url,
                request_timeout_seconds=settings.request_timeout_seconds,
                connect_timeout_seconds=settings.connect_timeout_seconds,
            )
        except OverpassError as exc:
            abandoned = await _record_failure(
                session,
                tile_id=tile_id,
                attempts=attempts,
                settings=settings,
                message=str(exc),
            )
            result.failed += 1
            result.abandoned += int(abandoned)
            metrics.osm_tile_fetches_total.labels(outcome="failed").inc()
            metrics.system_degradation_total.labels(
                dependency=metrics.Dependency.OSM.value,
                reason="overpass_unreachable",
            ).inc()
            log.warning(
                "osm_tile_fetch_failed",
                tile=(z, x, y),
                attempt=attempts + 1,
                abandoned=abandoned,
                error=str(exc),
                consequence=(
                    "road_class and poi_proximity stay absent for complaints in this "
                    "square; abandoned squares are not retried until an operator "
                    "resets them"
                ),
            )
            continue

        await _store(
            session, tile_id=tile_id, result=fetched, now=now, ttl_days=settings.tile_ttl_days
        )
        is_empty = not fetched.roads and not fetched.pois
        result.fetched += 1
        result.empty += int(is_empty)
        result.skipped_elements += fetched.skipped
        result.tiles.append((z, x, y))
        metrics.osm_tile_fetches_total.labels(outcome="empty" if is_empty else "ok").inc()
        log.info(
            "osm_tile_fetched",
            tile=(z, x, y),
            roads=len(fetched.roads),
            pois=len(fetched.pois),
            # A rise here means Overpass's answer changed shape, which is the
            # failure that otherwise presents as a square that is quietly
            # half-populated.
            skipped_elements=fetched.skipped,
            empty=is_empty,
        )

    await _report_backlog(session)
    return result


__all__ = ["MAX_BATCH", "Fetcher", "WarmResult", "sweep"]
