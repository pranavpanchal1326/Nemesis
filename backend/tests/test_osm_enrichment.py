"""The OSM cache against a real PostGIS, and the five ways it declines to measure.

These need a database because the whole claim is about geography: ``ST_DWithin``
over a GiST index on a ``Geography`` column, measuring in metres on the
spheroid. A test with a stubbed session would assert that the code calls the
functions it calls, which is not the thing that can be wrong — what can be wrong
is the radius, the units, the argument order of ``ST_MakePoint``, and whether a
point on a tile edge finds the road in the next square.

**The structure follows the three outcomes, because they are three different
facts.** Measured, cold, and failed. Most of the file is about the second and
third: the degraded paths are the ones a citizen's score depends on while a city
is being mapped, and they were the *only* behaviour this system had before
B-12.4.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.config import OsmSettings
from nemesis.db.models.osm import TILE_STATUSES, OsmPoi, OsmRoad, OsmTile
from nemesis.enrichment import cache
from nemesis.enrichment.osm import (
    COMPONENT_POI_PROXIMITY,
    COMPONENT_ROAD_CLASS,
    enrich,
)
from nemesis.enrichment.scales import POI_ZERO_SCORE_RADIUS_M, SCALE_MAX, tile_for
from nemesis.severity.measure import (
    COMPONENT_POI_PROXIMITY as MEASURE_POI,
)
from nemesis.severity.measure import (
    COMPONENT_ROAD_CLASS as MEASURE_ROAD,
)
from nemesis.severity.measure import measure
from tests.conftest import postgres_required

#: Somewhere in Pune, which is the deployment this product is designed around.
LAT = 18.5204
LON = 73.8567
NOW = datetime(2026, 12, 3, 9, tzinfo=UTC)
SETTINGS = OsmSettings()

pytestmark = [postgres_required, pytest.mark.integration]


def _sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def _ready_tile(
    session: AsyncSession, *, latitude: float = LAT, longitude: float = LON
) -> OsmTile:
    """A fetched square covering the point, with no features in it yet."""
    x, y = tile_for(latitude, longitude, zoom=SETTINGS.tile_zoom)
    tile = OsmTile(
        z=SETTINGS.tile_zoom,
        x=x,
        y=y,
        status=cache.STATUS_READY,
        requested_at=NOW - timedelta(hours=1),
        fetched_at=NOW - timedelta(minutes=30),
        expires_at=NOW + timedelta(days=30),
    )
    session.add(tile)
    await session.flush()
    return tile


def _metres_east(longitude: float, metres: float, latitude: float) -> float:
    """Shift a longitude by roughly ``metres`` at this latitude.

    Approximate on purpose: every assertion below has a wide margin, because the
    point of these tests is that the *units are metres at all* rather than that
    the arithmetic agrees with PostGIS to a centimetre.
    """
    import math

    return longitude + metres / (111_320.0 * math.cos(math.radians(latitude)))


async def _road(session: AsyncSession, tile: OsmTile, *, highway: str, metres_away: float) -> None:
    start_lon = _metres_east(LON, metres_away, LAT)
    end_lon = _metres_east(LON, metres_away, LAT + 0.001)
    session.add(
        OsmRoad(
            tile_id=tile.id,
            osm_id=int(uuid.uuid4().int % 10_000_000),
            highway=highway,
            geom=func.ST_GeogFromText(
                f"SRID=4326;LINESTRING({start_lon} {LAT - 0.001}, {end_lon} {LAT + 0.001})"
            ),
        )
    )
    await session.flush()


async def _poi(session: AsyncSession, tile: OsmTile, *, amenity: str, metres_away: float) -> None:
    session.add(
        OsmPoi(
            tile_id=tile.id,
            osm_id=int(uuid.uuid4().int % 10_000_000),
            amenity=amenity,
            geom=func.ST_GeogFromText(
                f"SRID=4326;POINT({_metres_east(LON, metres_away, LAT)} {LAT})"
            ),
        )
    )
    await session.flush()


# ---------------------------------------------------------------------------
# The mirrors
# ---------------------------------------------------------------------------


def test_the_component_keys_match_the_ones_the_rubric_is_scored_against() -> None:
    """``enrichment.osm`` mirrors two constants rather than importing them.

    Importing ``severity.measure`` would make the enrichment depend on the
    package that depends on it. The mirror is the alternative, and an unasserted
    mirror is how a typo produces a component that silently takes
    ``missing_component_score`` forever — which looks exactly like a degraded
    measurement.
    """
    assert COMPONENT_ROAD_CLASS == MEASURE_ROAD
    assert COMPONENT_POI_PROXIMITY == MEASURE_POI


def test_the_tile_statuses_match_the_check_constraint() -> None:
    """The model mirrors these into DDL; the cache module mirrors them into code.

    A member added on one side and not the other is a constraint that rejects a
    legitimate row, which is the failure ``db.models.trust`` writes the same
    assertion against.
    """
    assert set(TILE_STATUSES) == {
        cache.STATUS_PENDING,
        cache.STATUS_READY,
        cache.STATUS_FAILED,
    }


# ---------------------------------------------------------------------------
# Measured
# ---------------------------------------------------------------------------


async def test_a_nearby_arterial_road_is_measured_from_its_tag(
    migrated_engine: AsyncEngine,
) -> None:
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        await _road(session, tile, highway="primary", metres_away=10.0)

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert found.road_class == "primary"
    assert found.values[COMPONENT_ROAD_CLASS] == 8.0
    assert COMPONENT_ROAD_CLASS not in found.absent


async def test_the_closest_road_wins_not_the_most_important_one(
    migrated_engine: AsyncEngine,
) -> None:
    """``road_class`` is a property of *this* road, not of the neighbourhood.

    A motorway 45 m away and a service lane underfoot: the defect is in the
    service lane. Ordering by importance instead would inflate the severity of
    every complaint in a grid of back lanes beside a highway, which is the
    failure the 50 m radius is also sized against.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        await _road(session, tile, highway="motorway", metres_away=45.0)
        await _road(session, tile, highway="service", metres_away=3.0)

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert found.road_class == "service"


async def test_a_road_beyond_the_search_radius_leaves_the_component_absent(
    migrated_engine: AsyncEngine,
) -> None:
    """A defect 300 m from any mapped way has no road class.

    Absent rather than scored: the nearest arterial two streets over is not its
    road. This is the same decision as an unrecognised tag and for the same
    reason — a plausible number nobody can defend is worse than a declared gap.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        await _road(session, tile, highway="primary", metres_away=300.0)

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert COMPONENT_ROAD_CLASS in found.absent
    assert "no mapped road within" in found.absent[COMPONENT_ROAD_CLASS]
    assert COMPONENT_ROAD_CLASS not in found.values


async def test_an_unrankable_tag_names_itself_in_the_absence_reason(
    migrated_engine: AsyncEngine,
) -> None:
    """OSM adds ``highway`` values and local mappers use regional ones.

    The tag goes in the reason *and* in the log, which is what makes ranking it
    a two-line change to ``enrichment.scales`` rather than an investigation.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        await _road(session, tile, highway="proposed", metres_away=5.0)

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert "proposed" in found.absent[COMPONENT_ROAD_CLASS]
    assert found.road_class == "proposed"


async def test_a_school_next_door_scores_near_the_top_of_the_scale(
    migrated_engine: AsyncEngine,
) -> None:
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        await _poi(session, tile, amenity="school", metres_away=10.0)

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert found.nearest_amenity == "school"
    assert found.poi_distance_m is not None
    assert found.poi_distance_m < 20.0
    assert found.values[COMPONENT_POI_PROXIMITY] > 9.0


async def test_the_distance_is_in_metres_and_not_degrees(
    migrated_engine: AsyncEngine,
) -> None:
    """**The bug this whole column type exists to prevent.**

    A ``Geometry`` column in SRID 4326 answers ``ST_Distance`` in *degrees*, so a
    hospital 150 m away would come back as 0.0014 and score the top of the scale
    — and a 200 m radius would select half the city. ``Geography`` answers in
    metres on the spheroid. This is the assertion that would fail the day
    somebody "simplifies" the column type.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        await _poi(session, tile, amenity="hospital", metres_away=150.0)

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert found.poi_distance_m is not None
    assert 120.0 < found.poi_distance_m < 180.0
    # A quarter of the way to zero, give or take the longitude approximation.
    assert 1.0 < found.values[COMPONENT_POI_PROXIMITY] < 4.0


async def test_nothing_sensitive_nearby_is_measured_at_zero(
    migrated_engine: AsyncEngine,
) -> None:
    """**The asymmetry with ``road_class``, asserted.**

    "No school within 200 m" is a fact about the world and the baseline rubric
    promises citizens exactly that wording. Reporting it as absent would make
    the safest locations in a city look like the least-measured ones — and would
    make ``missing_components`` non-empty on almost every suburban complaint.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        await _poi(session, tile, amenity="school", metres_away=POI_ZERO_SCORE_RADIUS_M + 400.0)

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert found.values[COMPONENT_POI_PROXIMITY] == 0.0
    assert COMPONENT_POI_PROXIMITY not in found.absent
    assert found.nearest_amenity is None


async def test_a_feature_in_a_neighbouring_square_is_still_found(
    migrated_engine: AsyncEngine,
) -> None:
    """The feature lookup is a distance query, not a tile lookup.

    Overpass returns whole ways intersecting a box, so a tile's rows spill past
    its edges — and a report near a tile edge would otherwise take an absent
    road class while the row it needed sat in the table under the next square.
    The tile is bookkeeping (*have we looked here*); the cache is a geography.
    """
    async with _sessions(migrated_engine)() as session:
        here = await _ready_tile(session)
        # A second, adjacent square that owns the feature row.
        neighbour = OsmTile(
            z=here.z,
            x=here.x + 1,
            y=here.y,
            status=cache.STATUS_READY,
            requested_at=NOW,
            fetched_at=NOW,
            expires_at=NOW + timedelta(days=30),
        )
        session.add(neighbour)
        await session.flush()
        await _road(session, neighbour, highway="tertiary", metres_away=8.0)

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert found.road_class == "tertiary"


async def test_stale_features_are_used_rather_than_discarded(
    migrated_engine: AsyncEngine,
) -> None:
    """A road's class does not change because a refresh is overdue.

    Refusing expired features would turn a stalled warmer into a city-wide loss
    of two components — a much worse outcome than a slightly old road class. The
    staleness is logged instead, so a stopped warmer stays diagnosable.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        tile.expires_at = NOW - timedelta(days=1)
        await _road(session, tile, highway="secondary", metres_away=5.0)
        await session.flush()

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

    assert found.values[COMPONENT_ROAD_CLASS] == 7.0


# ---------------------------------------------------------------------------
# Cold — the B-12.4 fallback
# ---------------------------------------------------------------------------


async def test_an_uncached_square_is_requested_and_both_components_absent(
    migrated_engine: AsyncEngine,
) -> None:
    """**The cold-start fallback, which is the normal state of a new deployment.**

    The first complaint in an unfetched square is scored on two of four
    components and says so; requesting the tile is what makes the *next* report
    from that street measured. Nothing blocks, nothing raises, and no outbound
    request is made on this path.
    """
    async with _sessions(migrated_engine)() as session:
        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)

        pending = (await session.execute(select(OsmTile.status, OsmTile.requested_at))).all()

    assert set(found.absent) == {COMPONENT_ROAD_CLASS, COMPONENT_POI_PROXIMITY}
    assert found.values == {}
    assert [(status, requested) for status, requested in pending] == [(cache.STATUS_PENDING, NOW)]


async def test_two_reports_from_one_square_request_it_once(
    migrated_engine: AsyncEngine,
) -> None:
    """Every report from an uncached street runs this, concurrently.

    ``ON CONFLICT DO NOTHING`` against the grid's unique constraint is what makes
    that produce one row and no error. A read-then-insert would race, and the
    error would surface inside a pipeline stage on a citizen's submission.
    """
    async with _sessions(migrated_engine)() as session:
        await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)
        await enrich(
            session,
            latitude=LAT + 0.0005,
            longitude=LON + 0.0005,
            settings=SETTINGS,
            now=NOW + timedelta(minutes=5),
        )

        rows = (await session.execute(select(func.count()).select_from(OsmTile))).scalar_one()

    assert rows == 1


async def test_a_report_with_no_coordinates_is_not_a_cache_problem(
    migrated_engine: AsyncEngine,
) -> None:
    """Both components are geography and there is no geography.

    Counting this as a cache miss would make an integration that submits without
    coordinates look like an Overpass outage, and would request a tile for a
    square nobody reported in.
    """
    async with _sessions(migrated_engine)() as session:
        found = await enrich(session, latitude=None, longitude=LON, settings=SETTINGS, now=NOW)

        rows = (await session.execute(select(func.count()).select_from(OsmTile))).scalar_one()

    assert "no coordinates" in found.absent[COMPONENT_ROAD_CLASS]
    assert rows == 0
    assert found.tile is None


async def test_a_disabled_enrichment_promises_nothing_it_cannot_keep(
    migrated_engine: AsyncEngine,
) -> None:
    """With the warmer off, "not fetched yet" would be a promise nobody keeps.

    So the reason says the deployment disabled it, and no tile is requested —
    a queue that will never drain is worse than an empty one.
    """
    async with _sessions(migrated_engine)() as session:
        found = await enrich(
            session,
            latitude=LAT,
            longitude=LON,
            settings=OsmSettings(enabled=False),
            now=NOW,
        )

        rows = (await session.execute(select(func.count()).select_from(OsmTile))).scalar_one()

    assert "disabled" in found.absent[COMPONENT_ROAD_CLASS]
    assert rows == 0


# ---------------------------------------------------------------------------
# Failed
# ---------------------------------------------------------------------------


async def test_an_abandoned_square_says_so_and_is_not_requeued(
    migrated_engine: AsyncEngine,
) -> None:
    """ "We have not looked" and "we looked and could not" need different fixes.

    Only the second needs anybody, which is why they are separate reasons — and
    why a later complaint does not reset a ``failed`` tile: the warmer gave up
    for a reason another report does not change, and re-queueing here would
    reinstate the retry loop ``max_fetch_attempts`` exists to stop.
    """
    async with _sessions(migrated_engine)() as session:
        x, y = tile_for(LAT, LON, zoom=SETTINGS.tile_zoom)
        session.add(
            OsmTile(
                z=SETTINGS.tile_zoom,
                x=x,
                y=y,
                status=cache.STATUS_FAILED,
                requested_at=NOW - timedelta(days=1),
                attempts=3,
                last_error="Overpass declined the query: runtime error",
            )
        )
        await session.flush()

        found = await enrich(session, latitude=LAT, longitude=LON, settings=SETTINGS, now=NOW)
        tile = (await session.execute(select(OsmTile))).scalar_one()

    assert "could not be filled" in found.absent[COMPONENT_ROAD_CLASS]
    assert tile.status == cache.STATUS_FAILED
    assert tile.attempts == 3


# ---------------------------------------------------------------------------
# Through `severity.measure`, which is the only caller that matters
# ---------------------------------------------------------------------------


async def test_the_severity_measurement_carries_the_geography_components(
    migrated_engine: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """End to end from the stage's point of view.

    `measure` is what the pipeline calls, and before B-12.4 it returned
    ``road_class`` and ``poi_proximity`` as permanently absent. This is the
    assertion that the two are now *measurements* when the cache can answer —
    the one claim the backlog row was actually about.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _ready_tile(session)
        await _road(session, tile, highway="primary", metres_away=6.0)
        await _poi(session, tile, amenity="hospital", metres_away=50.0)

        found = await measure(
            session,
            tenant_id=tenant_id,
            state={
                "classification_confidence": 0.9,
                "cluster_id": None,
                "latitude": LAT,
                "longitude": LON,
            },
            cluster_report_count_cap=10,
            osm_settings=SETTINGS,
            now=NOW,
        )

    assert found.missing == []
    assert found.values[MEASURE_ROAD] == 8.0
    assert 0.0 < found.values[MEASURE_POI] <= SCALE_MAX
    assert found.geography is not None
    assert found.geography.road_class == "primary"


async def test_the_severity_measurement_still_degrades_on_a_cold_cache(
    migrated_engine: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """The behaviour every score in this system had before B-12.4, preserved.

    §24.2 requires the degraded path to be real shipped behaviour rather than a
    branch nobody runs, and this is it: an unfetched square produces a score
    from two of four components with the other two named in
    ``missing_components``.
    """
    async with _sessions(migrated_engine)() as session:
        found = await measure(
            session,
            tenant_id=tenant_id,
            state={
                "classification_confidence": 0.9,
                "cluster_id": None,
                "latitude": LAT,
                "longitude": LON,
            },
            cluster_report_count_cap=10,
            osm_settings=SETTINGS,
            now=NOW,
        )

    assert found.missing == [MEASURE_POI, MEASURE_ROAD]
