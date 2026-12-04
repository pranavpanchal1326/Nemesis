"""The cache warmer: what it picks, what it stores, and when it gives up.

Every case here injects a fetcher. Not to avoid slowness — to avoid querying a
volunteer-run service on every commit, and to make the failure branches
reachable at all: "Overpass is unreachable" and "Overpass abandoned a square
after three tries" are not states a real endpoint can be asked to produce on
demand.

**The four claims worth asserting, in the order they can go wrong.**

1. *Order of selection.* A cold square beats an expired one, because a stale
   road class is a slightly wrong number and a missing one is two absent
   components.
2. *Replace, not merge.* OSM edits delete things. A merge would make the cache
   drift one way towards "more things nearby than there are", and for
   ``poi_proximity`` that means scores that only ever rise.
3. *Give up, and keep the reason.* ``attempts`` rises, the row goes to
   ``failed``, ``last_error`` survives. Retrying forever would turn one bad
   square into sustained load against the service that asked us not to.
4. *An empty square is not a failure.* An unmapped area is a measured fact and
   scores normally; conflating the two makes a legitimately blank area read as
   an outage.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.config import OsmSettings
from nemesis.db.models.osm import OsmPoi, OsmRoad, OsmTile
from nemesis.enrichment.cache import STATUS_FAILED, STATUS_PENDING, STATUS_READY
from nemesis.enrichment.overpass import FetchedPoi, FetchedRoad, FetchResult, OverpassError
from nemesis.enrichment.warm import MAX_BATCH, sweep
from tests.conftest import postgres_required

NOW = datetime(2026, 12, 3, 9, tzinfo=UTC)
SETTINGS = OsmSettings()

pytestmark = [postgres_required, pytest.mark.integration]


def _sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def _answer(
    roads: tuple[FetchedRoad, ...] = (), pois: tuple[FetchedPoi, ...] = (), skipped: int = 0
) -> Any:
    async def fetcher(**_: Any) -> FetchResult:
        return FetchResult(roads=roads, pois=pois, skipped=skipped)

    return fetcher


def _refuses(message: str = "overpass unreachable: timed out") -> Any:
    async def fetcher(**_: Any) -> FetchResult:
        raise OverpassError(message)

    return fetcher


def _road(osm_id: int = 1, highway: str = "primary") -> FetchedRoad:
    return FetchedRoad(osm_id=osm_id, highway=highway, points=((73.85, 18.52), (73.86, 18.53)))


def _poi(osm_id: int = 2, amenity: str = "school") -> FetchedPoi:
    return FetchedPoi(osm_id=osm_id, amenity=amenity, longitude=73.855, latitude=18.525)


async def _tile(
    session: AsyncSession,
    *,
    x: int = 11_700,
    y: int = 7_600,
    status: str = STATUS_PENDING,
    requested_at: datetime = NOW,
    expires_at: datetime | None = None,
    attempts: int = 0,
) -> OsmTile:
    tile = OsmTile(
        z=SETTINGS.tile_zoom,
        x=x,
        y=y,
        status=status,
        requested_at=requested_at,
        expires_at=expires_at,
        attempts=attempts,
        fetched_at=None if status != STATUS_READY else requested_at,
    )
    session.add(tile)
    await session.flush()
    return tile


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


async def test_a_fetched_square_becomes_ready_with_an_expiry(
    migrated_engine: AsyncEngine,
) -> None:
    async with _sessions(migrated_engine)() as session:
        tile = await _tile(session)

        result = await sweep(
            session,
            settings=SETTINGS,
            now=NOW,
            fetcher=_answer(roads=(_road(),), pois=(_poi(),)),
        )
        await session.refresh(tile)

    assert result.fetched == 1
    assert result.failed == 0
    assert tile.status == STATUS_READY
    assert tile.fetched_at == NOW
    assert tile.expires_at == NOW + timedelta(days=SETTINGS.tile_ttl_days)
    assert (tile.road_count, tile.poi_count) == (1, 1)
    assert tile.last_error is None


async def test_the_features_land_as_queryable_geography(
    migrated_engine: AsyncEngine,
) -> None:
    """The WKT the writer builds has to actually be WKT.

    Asserted by reading the row back through PostGIS rather than by comparing
    strings: a malformed LINESTRING is accepted by `ST_GeogFromText` or not, and
    only the database knows which.
    """
    async with _sessions(migrated_engine)() as session:
        await _tile(session)
        await sweep(
            session, settings=SETTINGS, now=NOW, fetcher=_answer(roads=(_road(),), pois=(_poi(),))
        )

        road_text = (await session.execute(select(func.ST_AsText(OsmRoad.geom)))).scalar_one()
        poi_text = (await session.execute(select(func.ST_AsText(OsmPoi.geom)))).scalar_one()

    assert str(road_text).startswith("LINESTRING")
    assert str(poi_text).startswith("POINT")


async def test_an_unmapped_square_is_ready_and_empty_rather_than_failed(
    migrated_engine: AsyncEngine,
) -> None:
    """Zero features is a measurement.

    The square has been looked at, so complaints in it get a measured
    ``poi_proximity`` of zero and an absent ``road_class`` — not the cold-start
    reason, which would wrongly promise that the warmer is about to fix it.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _tile(session)

        result = await sweep(session, settings=SETTINGS, now=NOW, fetcher=_answer())
        await session.refresh(tile)

    assert result.empty == 1
    assert result.fetched == 1
    assert tile.status == STATUS_READY
    assert (tile.road_count, tile.poi_count) == (0, 0)


async def test_skipped_elements_are_reported_not_swallowed(
    migrated_engine: AsyncEngine,
) -> None:
    """A rise in this number means Overpass's answer changed shape.

    Which otherwise presents as squares that are quietly half-populated — the
    worst kind of cache bug, because every individual score looks reasonable.
    """
    async with _sessions(migrated_engine)() as session:
        await _tile(session)

        result = await sweep(
            session, settings=SETTINGS, now=NOW, fetcher=_answer(roads=(_road(),), skipped=4)
        )

    assert result.skipped_elements == 4


async def test_a_duplicate_way_does_not_abort_the_sweep(
    migrated_engine: AsyncEngine,
) -> None:
    """Overpass returns the same element twice when it matches both selectors.

    Deduplicated in the writer rather than left to the unique constraint,
    because a constraint violation aborts the transaction and would lose every
    square already written in the same sweep.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _tile(session)

        result = await sweep(
            session,
            settings=SETTINGS,
            now=NOW,
            fetcher=_answer(roads=(_road(osm_id=9), _road(osm_id=9, highway="service"))),
        )
        await session.refresh(tile)

    assert result.fetched == 1
    assert tile.road_count == 1


async def test_a_duplicate_place_does_not_abort_the_sweep(
    migrated_engine: AsyncEngine,
) -> None:
    """The same argument for places, which is a separate code path and a separate
    unique constraint.

    It is also the likelier of the two to happen: a hospital mapped as both a
    node and an enclosing way, or a school tagged on a building inside its own
    campus polygon, matches the amenity selector more than once. Left to the
    constraint, the first such square in a sweep would abort the transaction and
    take every square already written in that tick with it — and the warmer would
    then re-fetch all of them next tick, against a service with a fair-use
    policy.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _tile(session)

        result = await sweep(
            session,
            settings=SETTINGS,
            now=NOW,
            fetcher=_answer(
                roads=(_road(),),
                pois=(_poi(osm_id=4), _poi(osm_id=4, amenity="hospital")),
            ),
        )
        await session.refresh(tile)

    assert result.fetched == 1
    assert tile.poi_count == 1


# ---------------------------------------------------------------------------
# Selection order
# ---------------------------------------------------------------------------


async def test_a_cold_square_is_fetched_before_an_expired_one(
    migrated_engine: AsyncEngine,
) -> None:
    """With one request per tick, the order *is* the policy.

    A stale road class is a slightly wrong number; a missing one is two absent
    components. So a square nobody has fetched always wins.
    """
    async with _sessions(migrated_engine)() as session:
        expired = await _tile(
            session,
            x=1,
            status=STATUS_READY,
            requested_at=NOW - timedelta(days=60),
            expires_at=NOW - timedelta(days=30),
        )
        cold = await _tile(session, x=2, requested_at=NOW - timedelta(minutes=1))

        await sweep(session, settings=SETTINGS, now=NOW, fetcher=_answer(roads=(_road(),)))
        await session.refresh(cold)
        await session.refresh(expired)

    assert cold.fetched_at == NOW
    assert expired.fetched_at != NOW


async def test_the_oldest_request_is_served_first(migrated_engine: AsyncEngine) -> None:
    """Otherwise a busy area starves a quiet one forever."""
    async with _sessions(migrated_engine)() as session:
        older = await _tile(session, x=1, requested_at=NOW - timedelta(hours=3))
        newer = await _tile(session, x=2, requested_at=NOW - timedelta(minutes=2))

        await sweep(session, settings=SETTINGS, now=NOW, fetcher=_answer())
        await session.refresh(older)
        await session.refresh(newer)

    assert older.status == STATUS_READY
    assert newer.status == STATUS_PENDING


async def test_an_expired_square_is_refreshed_when_nothing_is_cold(
    migrated_engine: AsyncEngine,
) -> None:
    async with _sessions(migrated_engine)() as session:
        expired = await _tile(
            session,
            status=STATUS_READY,
            requested_at=NOW - timedelta(days=60),
            expires_at=NOW - timedelta(days=1),
        )

        result = await sweep(session, settings=SETTINGS, now=NOW, fetcher=_answer())
        await session.refresh(expired)

    assert result.fetched == 1
    assert expired.expires_at == NOW + timedelta(days=SETTINGS.tile_ttl_days)


async def test_a_refresh_replaces_the_features_rather_than_adding_to_them(
    migrated_engine: AsyncEngine,
) -> None:
    """**OSM edits delete things, and a merge cannot express that.**

    A clinic closes, a lane is downgraded to a footpath. Merging would keep the
    deleted feature forever and the cache would drift one way towards "more
    things nearby than there are" — which for ``poi_proximity`` means severity
    scores that only ever rise, on evidence that no longer exists.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _tile(session)
        await sweep(
            session,
            settings=SETTINGS,
            now=NOW,
            fetcher=_answer(roads=(_road(osm_id=1),), pois=(_poi(osm_id=2),)),
        )

        # Second pass: the school is gone from OSM and the road was retagged.
        tile.expires_at = NOW - timedelta(days=1)
        await session.flush()
        await sweep(
            session,
            settings=SETTINGS,
            now=NOW,
            fetcher=_answer(roads=(_road(osm_id=1, highway="footway"),)),
        )
        await session.refresh(tile)

        roads = (await session.execute(select(OsmRoad.highway))).scalars().all()
        pois = (await session.execute(select(func.count()).select_from(OsmPoi))).scalar_one()

    assert list(roads) == ["footway"]
    assert pois == 0
    assert tile.poi_count == 0


# ---------------------------------------------------------------------------
# Failure, retry, abandonment
# ---------------------------------------------------------------------------


async def test_a_failed_fetch_counts_the_attempt_and_keeps_the_reason(
    migrated_engine: AsyncEngine,
) -> None:
    async with _sessions(migrated_engine)() as session:
        tile = await _tile(session)

        result = await sweep(session, settings=SETTINGS, now=NOW, fetcher=_refuses())
        await session.refresh(tile)

    assert result.failed == 1
    assert result.abandoned == 0
    assert tile.status == STATUS_PENDING
    assert tile.attempts == 1
    assert tile.last_error is not None
    assert "unreachable" in tile.last_error


async def test_the_last_attempt_abandons_the_square(migrated_engine: AsyncEngine) -> None:
    """A permanently failing square is a query or boundary problem, not a blip.

    Retrying it every tick converts one bad square into sustained load against
    a service with a published fair-use policy — so the row goes to ``failed``
    and stays there until an operator resets it, which the runbook describes.
    """
    async with _sessions(migrated_engine)() as session:
        tile = await _tile(session, attempts=SETTINGS.max_fetch_attempts - 1)

        result = await sweep(session, settings=SETTINGS, now=NOW, fetcher=_refuses())
        await session.refresh(tile)

    assert result.abandoned == 1
    assert tile.status == STATUS_FAILED
    assert tile.attempts == SETTINGS.max_fetch_attempts


async def test_an_abandoned_square_is_never_picked_up_again(
    migrated_engine: AsyncEngine,
) -> None:
    async with _sessions(migrated_engine)() as session:
        await _tile(session, status=STATUS_FAILED, attempts=SETTINGS.max_fetch_attempts)

        result = await sweep(session, settings=SETTINGS, now=NOW, fetcher=_refuses())

    assert result.considered == 0


async def test_one_failure_does_not_cost_the_rest_of_the_batch(
    migrated_engine: AsyncEngine,
) -> None:
    """The sweep's job is to make progress on every square it was given.

    Raising out of the loop would roll back the squares already written in the
    same transaction, which is the difference between a slow warmer and one
    that never completes a tick while any square is unreachable.
    """
    calls: list[int] = []

    async def flaky(**_: Any) -> FetchResult:
        calls.append(1)
        if len(calls) == 1:
            raise OverpassError("first square refused")
        return FetchResult(roads=(_road(),), pois=(), skipped=0)

    async with _sessions(migrated_engine)() as session:
        first = await _tile(session, x=1, requested_at=NOW - timedelta(hours=2))
        second = await _tile(session, x=2, requested_at=NOW - timedelta(hours=1))

        result = await sweep(session, settings=SETTINGS, now=NOW, limit=2, fetcher=flaky)
        await session.refresh(first)
        await session.refresh(second)

    assert (result.failed, result.fetched) == (1, 1)
    assert first.status == STATUS_PENDING
    assert second.status == STATUS_READY


# ---------------------------------------------------------------------------
# Rate and configuration
# ---------------------------------------------------------------------------


async def test_the_batch_size_is_respected(migrated_engine: AsyncEngine) -> None:
    """One square per tick by default, and the reason is Overpass's fair-use
    policy rather than anything about this system's capacity."""
    async with _sessions(migrated_engine)() as session:
        for x in range(5):
            await _tile(session, x=x, requested_at=NOW - timedelta(hours=5 - x))

        result = await sweep(session, settings=SETTINGS, now=NOW, fetcher=_answer())

    assert SETTINGS.warm_batch_size == 1
    assert result.considered == 1


async def test_an_absurd_batch_size_is_capped(migrated_engine: AsyncEngine) -> None:
    """A guard, not a policy.

    ``warm_batch_size`` is an operator setting and a typo of 100000 would
    otherwise be a sweep holding one transaction open across a Beat interval.
    """
    async with _sessions(migrated_engine)() as session:
        for x in range(3):
            await _tile(session, x=x)

        result = await sweep(
            session, settings=SETTINGS, now=NOW, limit=MAX_BATCH * 100, fetcher=_answer()
        )

    assert result.considered == 3


async def test_a_disabled_warmer_fetches_nothing(migrated_engine: AsyncEngine) -> None:
    """And is silent about it.

    A disabled enrichment already reports itself on every score through
    ``system_degradation_total{reason="enrichment_disabled"}``; a second signal
    from the warmer would make a deliberate configuration look like a recurring
    fault.
    """

    async def must_not_be_called(**_: Any) -> FetchResult:
        raise AssertionError("the warmer made a request while disabled")

    async with _sessions(migrated_engine)() as session:
        tile = await _tile(session)

        result = await sweep(
            session,
            settings=OsmSettings(enabled=False),
            now=NOW,
            fetcher=must_not_be_called,
        )
        await session.refresh(tile)

    assert result.considered == 0
    assert tile.status == STATUS_PENDING


async def test_the_fetcher_is_given_the_tiles_own_bounding_box(
    migrated_engine: AsyncEngine,
) -> None:
    """The box comes from the stored ``(z, x, y)``, not from a complaint.

    Which is what makes the grid canonical: two reports 30 m apart cannot
    produce two overlapping fetched areas that each believe they are complete.
    """
    seen: dict[str, Any] = {}

    async def recording(**kwargs: Any) -> FetchResult:
        seen.update(kwargs)
        return FetchResult(roads=(), pois=(), skipped=0)

    async with _sessions(migrated_engine)() as session:
        await _tile(session, x=11_700, y=7_600)

        await sweep(session, settings=SETTINGS, now=NOW, fetcher=recording)

    assert seen["south"] < seen["north"]
    assert seen["west"] < seen["east"]
    assert seen["amenities"] == SETTINGS.poi_amenities
    assert seen["overpass_url"] == SETTINGS.overpass_url
