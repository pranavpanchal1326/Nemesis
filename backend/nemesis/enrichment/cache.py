"""Reading the OSM cache, and recording that somebody looked.

This is the only module the severity pipeline touches. It performs no outbound
request and cannot: filling the cache is ``enrichment.warm``'s job, on the
warmer's clock. A stage that could reach Overpass would let a volunteer-run
service hold a worker slot open on a citizen's submission path, which is the
same argument ``webhooks`` and ``ollama`` make and the reason both are
asynchronous.

**The three outcomes, which are three different facts and are kept apart.**

* *Measured.* A tile covering the point has been fetched, and the nearest road
  or sensitive place within the search radius is whatever the rows say —
  including nothing, for POI proximity, which scores zero because the baseline
  rubric promises citizens exactly that.
* *Cold.* No tile covers the point, or the one that does has not been fetched
  yet. Both components come back absent, a request is recorded so the warmer
  picks the square up, and the next complaint from that street is measured.
  **This is the cold-start fallback B-12.4 asks for, and it is the normal state
  of a new deployment** — not an error path bolted on afterwards.
* *Failed.* The warmer tried and gave up. Absent, with the reason naming the
  failure, because "we have not looked yet" and "we looked and could not" are
  different problems with different fixes, and only the second needs anybody.

**Why the feature queries are not restricted to the tile.** A road 40 m from a
report may belong to the neighbouring square, and a report near a tile edge
would otherwise take an absent road class while the row it needed sat in the
table. The tile is bookkeeping — *have we looked here* — and the feature lookup
is a distance predicate over the GiST index across the whole cache. Overpass
returns every way intersecting a box, so a tile's own rows already spill past
its edges; the cache is a geography, not a set of disjoint squares.

**Why a narrowed ``poi_amenities`` takes effect only as tiles refresh.** The
queries read whatever was fetched rather than filtering on today's configured
set. Filtering would make a score depend on an environment variable — the thing
``severity.stage`` refuses for ``_CLUSTER_COUNT_CAP`` — and would mean two
workers with different env could score the same complaint differently. Removing
an amenity therefore stops it being *fetched* immediately and stops it being
*scored* within ``tile_ttl_days``, which is a slower but explainable path.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from geoalchemy2 import Geography
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.osm import OsmPoi, OsmRoad, OsmTile
from nemesis.enrichment.scales import ROAD_SEARCH_RADIUS_M, tile_for

#: Tile statuses, mirrored from the model's ``TILE_STATUSES`` the way the model
#: mirrors them into its CHECK constraint, and asserted equal by a test.
STATUS_PENDING: Final = "pending"
STATUS_READY: Final = "ready"
STATUS_FAILED: Final = "failed"


@dataclass(frozen=True, slots=True)
class NearestRoad:
    """The closest classified way, and how far away it is."""

    highway: str
    distance_m: float


@dataclass(frozen=True, slots=True)
class CacheCoverage:
    """Whether the cache has looked at a point, and what it found if it has.

    ``tile`` is ``None`` when no row exists for the square at all. The split
    between that and a row with ``status != 'ready'`` matters to the caller only
    for the words in the absence reason, which is why the shape carries both
    rather than collapsing to a boolean.
    """

    z: int
    x: int
    y: int
    status: str | None
    #: Set when the tile is ready but the data is past ``expires_at``. Stale
    #: features are still used — a road's class does not change because a
    #: refresh is overdue — but the fact is surfaced so an operator can tell a
    #: stalled warmer from a healthy one.
    stale: bool = False
    last_error: str | None = None

    @property
    def usable(self) -> bool:
        return self.status == STATUS_READY


async def coverage(
    session: AsyncSession, *, latitude: float, longitude: float, zoom: int, now: datetime
) -> CacheCoverage:
    """Has this square been fetched, and is what we have still fresh?

    One equality hit on ``uq_osm_tiles_z_x_y``. The tile index is integer
    arithmetic over the coordinate, so this costs a unique-index probe rather
    than a geometry predicate — which is why the grid exists at all.
    """
    x, y = tile_for(latitude, longitude, zoom=zoom)
    # tenant-scope-exempt: the OSM cache is public geography shared by every
    # tenant and carries no tenant_id — see nemesis/db/models/osm.py, which
    # states why partitioning a road network per tenant would multiply the
    # outbound request volume to produce byte-identical rows.
    row = (
        await session.execute(
            select(OsmTile.status, OsmTile.expires_at, OsmTile.last_error).where(
                OsmTile.z == zoom, OsmTile.x == x, OsmTile.y == y
            )
        )
    ).one_or_none()
    if row is None:
        return CacheCoverage(z=zoom, x=x, y=y, status=None)
    status, expires_at, last_error = row
    stale = status == STATUS_READY and expires_at is not None and expires_at <= now
    return CacheCoverage(z=zoom, x=x, y=y, status=str(status), stale=stale, last_error=last_error)


async def request_tile(session: AsyncSession, *, z: int, x: int, y: int, now: datetime) -> bool:
    """Record that a complaint needed this square. Returns whether it is new.

    ``ON CONFLICT DO NOTHING`` rather than a read-then-insert: every report from
    an uncached street runs this, concurrently, and two workers racing on the
    same square must produce one row and no error. The conflict target is the
    unique constraint the grid exists to provide.

    A square that already has a row — pending, ready or failed — is left exactly
    as it is. In particular this does **not** resurrect a ``failed`` tile: the
    warmer gave up for a reason that another complaint arriving does not change,
    and re-queueing it here would reinstate the retry loop
    ``max_fetch_attempts`` exists to stop. Clearing a failure is an operator
    action, and the runbook says so.
    """
    statement = (
        pg_insert(OsmTile)
        .values(
            z=z,
            x=x,
            y=y,
            status=STATUS_PENDING,
            requested_at=now,
            attempts=0,
            road_count=0,
            poi_count=0,
        )
        .on_conflict_do_nothing(constraint="uq_osm_tiles_z_x_y")
        .returning(OsmTile.id)
    )
    return (await session.execute(statement)).scalar_one_or_none() is not None


#: The type the reported coordinate is cast to before it is compared.
#:
#: **A POINT geography, and explicitly not the queried column's type.** The
#: obvious spelling — ``.cast(OsmRoad.geom.type)``, which is what
#: ``dedup.candidates`` does — works there only because that column is itself a
#: POINT. Here it casts a point to ``geography(LINESTRING, 4326)`` and Postgres
#: rejects it outright: *"Geometry type (Point) does not match column type
#: (LineString)"*. Caught by the first road query that ran against a real
#: PostGIS, which is the argument for these tests needing a database at all.
_POINT = Geography(geometry_type="POINT", srid=4326)


def _point(latitude: float, longitude: float) -> object:
    """The reported coordinate as a 4326 point geography.

    ``ST_MakePoint`` takes **longitude first**. Stated at every call site in this
    repository because the arguments are two floats of the same type and
    swapping them produces a query that succeeds and answers about a point in
    the wrong hemisphere.
    """
    return func.ST_SetSRID(func.ST_MakePoint(longitude, latitude), 4326).cast(_POINT)


async def nearest_road(
    session: AsyncSession,
    *,
    latitude: float,
    longitude: float,
    radius_m: float = ROAD_SEARCH_RADIUS_M,
) -> NearestRoad | None:
    """The closest classified way within ``radius_m``, or ``None`` if there is none.

    ``ST_DWithin`` for the predicate so the GiST index on ``geom`` does the
    elimination, and ``ST_Distance`` only for the ordering of what survives —
    the same two-step ``dedup.candidates`` uses, and for the same reason: a
    ``ST_Distance(...) < r`` filter computes the identical answer and cannot use
    an index.

    ``None`` here means *measured and nothing nearby*, which the caller turns
    into an absent road class — a defect 200 m from any mapped road has no road
    class, and inventing one would be the defaulted-5.0 problem again. The
    caller only reaches this function once the tile is known to be ready, so
    this result can never be confused with a cold cache.
    """
    point = _point(latitude, longitude)
    # tenant-scope-exempt: public geography, no tenant_id — see coverage() above.
    row = (
        await session.execute(
            select(
                OsmRoad.highway,
                func.ST_Distance(OsmRoad.geom, point).label("distance_m"),
            )
            .where(func.ST_DWithin(OsmRoad.geom, point, radius_m))
            .order_by("distance_m")
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return NearestRoad(highway=str(row[0]), distance_m=float(row[1]))


async def nearest_poi_distance(
    session: AsyncSession, *, latitude: float, longitude: float, radius_m: float
) -> tuple[str, float] | None:
    """The closest sensitive place within ``radius_m`` as ``(amenity, metres)``.

    The amenity value comes back with the distance so the log can say *what* is
    nearby rather than only that something is. §13.1 owes a citizen an
    explanation of their score, and "a school 40 m away" is one where "8.0" is
    not.
    """
    point = _point(latitude, longitude)
    # tenant-scope-exempt: public geography, no tenant_id — see coverage() above.
    row = (
        await session.execute(
            select(
                OsmPoi.amenity,
                func.ST_Distance(OsmPoi.geom, point).label("distance_m"),
            )
            .where(func.ST_DWithin(OsmPoi.geom, point, radius_m))
            .order_by("distance_m")
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return str(row[0]), float(row[1])


__all__ = [
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_READY",
    "CacheCoverage",
    "NearestRoad",
    "coverage",
    "nearest_poi_distance",
    "nearest_road",
    "request_tile",
]
