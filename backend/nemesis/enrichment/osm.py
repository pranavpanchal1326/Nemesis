"""The two §13.1 components OSM supplies, measured or honestly declared absent.

One function, ``enrich``, called by ``severity.measure``. Everything it can
decide it decides from ``enrichment.scales`` (pure arithmetic) and
``enrichment.cache`` (three indexed reads); the outbound half is somebody else's
module on somebody else's clock.

**Absence is a value here, and every reason is distinct.** ``severity.measure``
already makes the argument: a defaulted 5.0 and a measured 5.0 are the same
float, so the set of components that could *not* be measured goes onto the event
in ``missing_components``. What this module adds is that the five ways the
enrichment can fail to measure are five different sentences — no coordinates, the
enrichment switched off, a square nobody has fetched, a square the warmer gave up
on, and a road whose tag this build cannot rank. Each needs a different person to
do a different thing, and a single "unavailable" would hide which.

**The asymmetry between the two components is deliberate.** With a ready tile and
nothing nearby:

* ``road_class`` is **absent**. A defect more than ``ROAD_SEARCH_RADIUS_M`` from
  any mapped way has no road class; the nearest arterial two streets over is not
  its road, and scoring it as one would inflate every complaint in a grid of
  back lanes beside a highway.
* ``poi_proximity`` is **measured, at zero**. "No school within 200 m" is a fact
  about the world, and the baseline rubric states it to citizens in those words
  ("scored to zero beyond 200 metres"). Treating it as absent would make the
  safest locations in the city look like the least-measured ones.

**Nothing here raises.** It runs inside a pipeline stage on a citizen's
submission, and a severity score computed from two components with the other two
declared missing is a worse answer than four — but an exception is no answer at
all, and §13.1's degraded path exists precisely so that a cold cache, an unknown
tag or an absent coordinate is a *recorded* loss of precision rather than a
complaint that fails to be scored.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.config import OsmSettings
from nemesis.enrichment import cache
from nemesis.enrichment.scales import (
    POI_ZERO_SCORE_RADIUS_M,
    ROAD_SEARCH_RADIUS_M,
    poi_proximity_score,
    road_class_score,
)
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger

log = get_logger(__name__)

#: The two §13.1 component keys this module supplies. Mirrored from
#: ``severity.measure`` rather than imported, because importing the consumer
#: would make this module depend on the package that depends on it — and the
#: mirror is asserted by a test, the same arrangement ``db.models.trust`` uses
#: for the tuples it mirrors into CHECK constraints.
COMPONENT_ROAD_CLASS = "road_class"
COMPONENT_POI_PROXIMITY = "poi_proximity"

_COMPONENTS = (COMPONENT_ROAD_CLASS, COMPONENT_POI_PROXIMITY)


@dataclass(frozen=True, slots=True)
class OsmEnrichment:
    """What the cache could say about one point.

    ``values`` and ``absent`` are the same shape ``severity.measure`` already
    uses, so the stage merges them rather than translating. The remaining fields
    are for the log: §13.1 owes a citizen an explanation of their score, and
    "a primary road, with a school 40 m away" is one where "8.0 and 8.0" is not.
    """

    values: dict[str, float] = field(default_factory=dict)
    absent: dict[str, str] = field(default_factory=dict)
    road_class: str | None = None
    road_distance_m: float | None = None
    nearest_amenity: str | None = None
    poi_distance_m: float | None = None
    #: The ``(z, x, y)`` square this point fell in, when one was computed. Named
    #: in the log so an operator reading a degraded score can go straight to the
    #: tile row rather than recomputing the index by hand.
    tile: tuple[int, int, int] | None = None


def _absent_everything(reason: str) -> OsmEnrichment:
    """Both components absent for the same reason, counted once each."""
    for component in _COMPONENTS:
        metrics.osm_enrichment_total.labels(component=component, outcome="absent").inc()
    return OsmEnrichment(absent=dict.fromkeys(_COMPONENTS, reason))


async def enrich(
    session: AsyncSession,
    *,
    latitude: float | None,
    longitude: float | None,
    settings: OsmSettings,
    now: datetime,
) -> OsmEnrichment:
    """Measure ``road_class`` and ``poi_proximity``, or say why not.

    ``settings`` is passed in rather than read from ``get_settings()`` so the
    caller owns the configuration boundary — the same reason ``dedup.engine``
    takes a ``DedupSettings``. Nothing in it changes a score: the scales and the
    radii are constants in ``enrichment.scales`` precisely so that two workers
    with different environments cannot score the same complaint differently.
    """
    if latitude is None or longitude is None:
        # §26.1 requires coordinates on a submission, so this is a report that
        # arrived through a path that does not — a backfill, an integration, a
        # future channel. Both components are geography and there is no
        # geography, which is not a cache problem and must not be counted as one.
        return _absent_everything("the complaint carries no coordinates")

    if not settings.enabled:
        # The warmer is switched off, so the cache will never fill and saying
        # "not fetched yet" would be a promise nobody is keeping.
        metrics.system_degradation_total.labels(
            dependency=metrics.Dependency.OSM.value, reason="enrichment_disabled"
        ).inc()
        return _absent_everything("OSM enrichment is disabled for this deployment")

    found = await cache.coverage(
        session,
        latitude=latitude,
        longitude=longitude,
        zoom=settings.tile_zoom,
        now=now,
    )
    tile = (found.z, found.x, found.y)

    if not found.usable:
        if found.status == cache.STATUS_FAILED:
            reason = "the OSM cache could not be filled for this area"
            degradation = "tile_fetch_failed"
        else:
            # No row, or a row the warmer has not reached. Requesting it is what
            # makes the next report from this street measured, and it is the
            # whole of B-12.4's cold-start fallback: the first complaint in a new
            # area is scored on two components and says so, and the area is warm
            # within one warmer tick.
            reason = "the OSM cache has not been filled for this area yet"
            degradation = "tile_cold"
            if found.status is None:
                await cache.request_tile(session, z=found.z, x=found.x, y=found.y, now=now)
        metrics.system_degradation_total.labels(
            dependency=metrics.Dependency.OSM.value, reason=degradation
        ).inc()
        log.info(
            "osm_enrichment_unavailable",
            tile=tile,
            status=found.status,
            last_error=found.last_error,
            consequence=(
                "road_class and poi_proximity take the rubric's "
                "missing_component_score and are named in missing_components"
            ),
        )
        enriched = _absent_everything(reason)
        return OsmEnrichment(values=enriched.values, absent=enriched.absent, tile=tile)

    if found.stale:
        # Used anyway: a road's class does not change because a refresh is
        # overdue, and refusing stale features would convert a slow warmer into
        # a city-wide loss of two components. Said out loud so a stalled warmer
        # is distinguishable from a healthy one.
        log.info(
            "osm_cache_stale",
            tile=tile,
            note="features past their TTL were used; the warmer has not refreshed this square",
        )

    values: dict[str, float] = {}
    absent: dict[str, str] = {}

    road = await cache.nearest_road(
        session, latitude=latitude, longitude=longitude, radius_m=ROAD_SEARCH_RADIUS_M
    )
    score = None if road is None else road_class_score(road.highway)
    if road is None:
        absent[COMPONENT_ROAD_CLASS] = (
            f"no mapped road within {ROAD_SEARCH_RADIUS_M:.0f} m of the report"
        )
    elif score is None:
        # A tag this build cannot rank. Absent rather than mid-scale, so an OSM
        # value we have never seen is a visible gap in `missing_components`
        # instead of an invisible 5.0 — and the tag is in the log, which is what
        # makes adding it to the scale a two-line change rather than an
        # investigation.
        absent[COMPONENT_ROAD_CLASS] = (
            f"the nearest road is tagged highway={road.highway!r}, which this build cannot rank"
        )
        log.info(
            "osm_road_class_unranked",
            tile=tile,
            highway=road.highway,
            consequence="road_class is absent; add the tag to enrichment.scales to rank it",
        )
    else:
        values[COMPONENT_ROAD_CLASS] = score

    poi = await cache.nearest_poi_distance(
        session,
        latitude=latitude,
        longitude=longitude,
        radius_m=POI_ZERO_SCORE_RADIUS_M,
    )
    # Measured either way — see the module docstring on why this component is
    # not symmetric with road_class.
    values[COMPONENT_POI_PROXIMITY] = poi_proximity_score(None if poi is None else poi[1])

    for component in _COMPONENTS:
        outcome = "absent" if component in absent else "measured"
        metrics.osm_enrichment_total.labels(component=component, outcome=outcome).inc()

    return OsmEnrichment(
        values=values,
        absent=absent,
        road_class=None if road is None else road.highway,
        road_distance_m=None if road is None else road.distance_m,
        nearest_amenity=None if poi is None else poi[0],
        poi_distance_m=None if poi is None else poi[1],
        tile=tile,
    )


__all__ = [
    "COMPONENT_POI_PROXIMITY",
    "COMPONENT_ROAD_CLASS",
    "OsmEnrichment",
    "enrich",
]
