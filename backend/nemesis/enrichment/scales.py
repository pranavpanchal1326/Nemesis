"""Turning OSM tags and metres into §13.1's 0-10 components, and the tile grid.

Pure arithmetic over values, with no session, no settings and no clock — which
is what makes every decision in this module testable on its own and is the same
property ``severity.score.reproduce`` is built around.

**Why the road-class scale is a constant here and not a policy document.** Every
behavioural knob in this system that a *tenant* can reasonably disagree about is
a Phase 6 document, and §13.1's weights are exactly that. The ranking of OSM's
``highway`` values is a different kind of fact: it is the taxonomy of a global
dataset, and a tenant who wants a service lane to matter more has a weight to
turn (``weight_road_class``) rather than an opinion about what ``trunk`` means.
Making it a document would also mean a tenant could approve a rubric whose
road-class mapping disagreed with the one the cache was fetched under, with no
way to tell the two apart in a recorded breakdown. If a tenant ever does dispute
the ranking itself, that is a policy document and a migration, not an edit here.

**Why an unrecognised tag is absent rather than a middle value.** OSM adds
``highway`` values and local mappers use regional ones. A tag this table does
not know could be given 5.0 and nobody would ever find out — and a defaulted 5.0
and a measured 5.0 are the same float, which is the precise failure
``severity.measure`` exists to prevent. So an unknown tag produces an absent
component naming the tag, which is visible in ``missing_components`` on the
event and findable in a log.

**Why ``POI_ZERO_SCORE_RADIUS_M`` is a constant and not ``settings``.** It
decides a score, and ``severity.stage`` already states the rule for that: a
scoring input read from the environment makes the same complaint score
differently on two workers while the recorded ``policy_version`` explains
neither number. The value mirrors ``SeveritySettings.poi_zero_score_radius_m``'s
model *default* — which is what the baseline rubric's own citizen-facing
description quotes — and a test asserts the two agree, so they cannot drift.
"""

from __future__ import annotations

import math
from typing import Final

#: Top of §13.1's scale, mirrored from ``severity.measure.SCALE_MAX``. Not
#: imported: this module is the one place a scale is *defined*, and importing the
#: consumer's constant would make the two agree by construction.
SCALE_MAX: Final = 10.0

#: Metres beyond which a sensitive place contributes nothing. Mirrors
#: ``SeveritySettings.poi_zero_score_radius_m``'s default, which the baseline
#: rubric quotes to citizens verbatim ("scored to zero beyond 200 metres").
POI_ZERO_SCORE_RADIUS_M: Final = 200.0

#: How far from a reported point a road may be and still be *the* road. Fifty
#: metres: a GPS fix from a phone in a built-up street is commonly 10-30 m out,
#: and §11.1 already treats worse fixes as a trust problem rather than a
#: geometry one. Much larger and a report from the middle of a block would take
#: the class of the arterial one street over, which would inflate the severity of
#: every complaint in a grid of back lanes near a highway.
ROAD_SEARCH_RADIUS_M: Final = 50.0

#: OSM ``highway`` value → 0-10 location importance.
#:
#: The ordering is §13.1's sentence, made arithmetic: "an arterial road or a main
#: corridor scores above a service lane". The absolute numbers matter less than
#: the gaps — a rubric weight scales the whole component — so they are spaced
#: evenly rather than tuned, and tuning them against outcomes is an ML-platform
#: question (Phase 11) rather than something to guess at here.
ROAD_CLASS_SCORES: Final[dict[str, float]] = {
    # Grade-separated and national corridors. A defect here is a hazard at
    # speed and closing a lane has city-wide consequences.
    "motorway": 10.0,
    "trunk": 9.0,
    # The arterial network §13.1 names.
    "primary": 8.0,
    "secondary": 7.0,
    "tertiary": 6.0,
    # Streets with no classification in OSM. Mid-scale, and *measured*: an
    # `unclassified` tag is a mapper's positive statement that this is a public
    # through-road without a class, which is different from an absent tag.
    "unclassified": 5.0,
    "residential": 4.5,
    "living_street": 3.5,
    "pedestrian": 3.0,
    # Access and parking lanes — the "service lane" the blueprint contrasts.
    "service": 2.5,
    "cycleway": 2.0,
    "footway": 2.0,
    "bridleway": 1.5,
    "steps": 1.5,
    "path": 1.5,
    "track": 1.0,
}

#: Suffix OSM uses for a slip road onto a classified way (``primary_link``).
#: Mapped to its parent class rather than listed separately: a slip road off a
#: trunk road carries trunk-road traffic, and enumerating every pair would be
#: fifteen more rows that have to be kept in step with the table above.
_LINK_SUFFIX: Final = "_link"


def road_class_score(highway: str | None) -> float | None:
    """0-10 for an OSM ``highway`` tag, or ``None`` if the tag is unrecognised.

    ``None`` for an unknown tag rather than a default — see the module docstring.
    The caller turns it into an absent component naming the tag, so a value OSM
    introduces is a visible gap rather than an invisible 5.0.
    """
    if not highway:
        return None
    tag = highway.strip().lower()
    if tag.endswith(_LINK_SUFFIX):
        tag = tag[: -len(_LINK_SUFFIX)]
    return ROAD_CLASS_SCORES.get(tag)


def poi_proximity_score(distance_m: float | None) -> float:
    """0-10 for the distance to the nearest sensitive place.

    **Returns a measurement even when there is nothing nearby, and that is the
    one place this module defaults on purpose.** ``None`` here means "the cache
    was read and no school, hospital or clinic lies within the radius", which is
    a fact about the world and scores zero — the baseline rubric promises
    citizens exactly that ("scored to zero beyond 200 metres"). It does *not*
    mean "we could not look": a cold or failed tile never reaches this function,
    because the caller declares the component absent before asking.

    Linear rather than an inverse-square or a step. A step would make a defect
    199 m from a school score the same as one 10 m away and then fall off a
    cliff, which is the kind of discontinuity a department notices and distrusts;
    an inverse square would concentrate almost the whole component in the last
    twenty metres, where a phone's GPS error already lives.
    """
    if distance_m is None:
        return 0.0
    if distance_m <= 0.0:
        return SCALE_MAX
    if distance_m >= POI_ZERO_SCORE_RADIUS_M:
        return 0.0
    return (1.0 - distance_m / POI_ZERO_SCORE_RADIUS_M) * SCALE_MAX


# --- the tile grid ---------------------------------------------------------
# Standard slippy-map tiles (Web Mercator), the same scheme every OSM tile
# server and every Overpass example uses. Written out rather than taken from a
# dependency because it is nine lines of trigonometry and a dependency would be
# a third-party package in the pipeline's import graph for that.


def tile_for(latitude: float, longitude: float, *, zoom: int) -> tuple[int, int]:
    """The ``(x, y)`` tile containing a point at ``zoom``.

    Latitude is clamped to the Mercator projection's limits rather than allowed
    to produce an infinity: the projection is undefined at the poles, every
    coordinate this system sees is a street address, and a NaN tile index would
    surface as a database error inside a pipeline stage rather than as the bad
    input it is.
    """
    n = 2**zoom
    lon = min(max(longitude, -180.0), 180.0)
    lat = min(max(latitude, -85.05112878), 85.05112878)
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    # A point exactly on the eastern or southern edge lands one tile past the
    # grid. Clamping rather than wrapping: the only coordinate that does this is
    # the antimeridian, and a tile index out of range would violate the unique
    # constraint's assumptions rather than being merely wrong.
    return min(x, n - 1), min(max(y, 0), n - 1)


def tile_bounds(x: int, y: int, *, zoom: int) -> tuple[float, float, float, float]:
    """The ``(south, west, north, east)`` box of a tile, in degrees.

    This ordering is Overpass's ``bbox`` argument order, not the more common
    west-south-east-north of GeoJSON. Stated here because the two are
    indistinguishable in a pair of floats and swapping them produces a query
    that succeeds and returns the wrong continent.
    """
    n = 2**zoom
    west = x / n * 360.0 - 180.0
    east = (x + 1) / n * 360.0 - 180.0
    north = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n))))
    south = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (y + 1) / n))))
    return south, west, north, east


__all__ = [
    "POI_ZERO_SCORE_RADIUS_M",
    "ROAD_CLASS_SCORES",
    "ROAD_SEARCH_RADIUS_M",
    "SCALE_MAX",
    "poi_proximity_score",
    "road_class_score",
    "tile_bounds",
    "tile_for",
]
