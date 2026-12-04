"""The arithmetic B-12.4 rests on, tested without a database or a network.

``enrichment.scales`` is pure functions over values, which is the whole reason it
is a separate module: every judgement the OSM enrichment makes about *what a
measurement is worth* is in here, and none of it needs Postgres, Overpass, or a
clock to check.

Three claims get property tests rather than examples, because each is a statement
about every input rather than about the three somebody thought of:

* The road-class scale never leaves §13.1's 0-10 range.
* POI proximity is monotonic — further away is never worth more.
* A tile index round-trips: the box a tile covers contains the point that
  produced it. That one has caught a real class of bug in every geospatial
  codebase, and the mistake it catches is silent.
"""

from __future__ import annotations

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from nemesis.config import SeveritySettings
from nemesis.enrichment.scales import (
    POI_ZERO_SCORE_RADIUS_M,
    ROAD_CLASS_SCORES,
    SCALE_MAX,
    poi_proximity_score,
    road_class_score,
    tile_bounds,
    tile_for,
)
from nemesis.severity.measure import SCALE_MAX as MEASURE_SCALE_MAX

# Coordinates on land, away from the projection's limits. Not a fixed city:
# the tile maths must hold in both hemispheres, and a test pinned to Pune would
# pass against a y-axis sign error.
_latitudes = st.floats(min_value=-80.0, max_value=80.0, allow_nan=False, allow_infinity=False)
_longitudes = st.floats(min_value=-179.9, max_value=179.9, allow_nan=False, allow_infinity=False)


# ---------------------------------------------------------------------------
# The constants this module mirrors from elsewhere
# ---------------------------------------------------------------------------


def test_the_poi_radius_matches_the_rubric_citizens_are_shown() -> None:
    """The baseline rubric quotes this number to citizens verbatim.

    ``policy.baselines`` renders "scored to zero beyond 200 metres" from
    ``SeveritySettings.poi_zero_score_radius_m``, and this module scores against
    its own constant so that a score cannot depend on an environment variable.
    Two constants mean two things to keep in step, so this is the test that keeps
    them — without it, retuning the setting would silently make every citizen's
    explanation of their own score wrong.
    """
    assert SeveritySettings().poi_zero_score_radius_m == POI_ZERO_SCORE_RADIUS_M


def test_the_scale_ceiling_matches_the_one_measurements_use() -> None:
    """``measure`` and ``scales`` both express components on 0-10.

    Mirrored rather than imported in one direction, because ``scales`` is where a
    scale is *defined* and importing the consumer's constant would make the two
    agree by construction. This asserts the mirror instead.
    """
    assert SCALE_MAX == MEASURE_SCALE_MAX


# ---------------------------------------------------------------------------
# Road class
# ---------------------------------------------------------------------------


@given(st.sampled_from(sorted(ROAD_CLASS_SCORES)))
def test_every_ranked_tag_scores_inside_the_rubric_scale(tag: str) -> None:
    score = road_class_score(tag)

    assert score is not None
    assert 0.0 <= score <= SCALE_MAX


def test_an_arterial_road_outranks_a_service_lane() -> None:
    """§13.1's own sentence, as an assertion.

    "An arterial road or a main corridor scores above a service lane" is the
    specification. The absolute numbers are spaced rather than tuned — a rubric
    weight scales the whole component — so this checks the ordering, which is
    the part that is actually claimed.
    """
    primary = road_class_score("primary")
    service = road_class_score("service")
    residential = road_class_score("residential")

    assert primary is not None and service is not None and residential is not None
    assert primary > residential > service


def test_a_slip_road_takes_its_parent_class() -> None:
    """``trunk_link`` carries trunk-road traffic, so it scores as one.

    Mapped by stripping the suffix rather than enumerated, which is why this is
    worth a test: the alternative would be fifteen more rows in the table that
    have to be kept in step with their parents.
    """
    assert road_class_score("trunk_link") == road_class_score("trunk")
    assert road_class_score("primary_link") == road_class_score("primary")


@pytest.mark.parametrize("tag", ["Primary", " primary ", "PRIMARY"])
def test_tag_matching_ignores_case_and_surrounding_space(tag: str) -> None:
    """OSM tags are lowercase by convention and not by enforcement."""
    assert road_class_score(tag) == road_class_score("primary")


@pytest.mark.parametrize("tag", [None, "", "proposed", "escape_game", "corridor"])
def test_an_unrecognised_tag_is_unranked_rather_than_average(tag: str | None) -> None:
    """**The decision this module exists to make explicit.**

    Returning a middle value for a tag nobody has ranked would be invisible
    forever: a defaulted 5.0 and a measured 5.0 are the same float. ``None``
    makes the caller declare the component absent, which puts it in
    ``missing_components`` on the event and the tag itself in the log.
    """
    assert road_class_score(tag) is None


# ---------------------------------------------------------------------------
# POI proximity
# ---------------------------------------------------------------------------


def test_nothing_nearby_is_measured_at_zero_rather_than_absent() -> None:
    """The asymmetry with ``road_class``, and the reason for it.

    ``None`` here means the cache was read and no sensitive place lies within
    the radius. That is a fact about the world, and the baseline rubric promises
    citizens exactly this wording. Treating it as absent would make the safest
    locations in a city look like the least-measured ones.
    """
    assert poi_proximity_score(None) == 0.0


def test_a_place_at_the_radius_contributes_nothing() -> None:
    assert poi_proximity_score(POI_ZERO_SCORE_RADIUS_M) == 0.0
    assert poi_proximity_score(POI_ZERO_SCORE_RADIUS_M + 500.0) == 0.0


def test_a_place_underfoot_scores_the_top_of_the_scale() -> None:
    assert poi_proximity_score(0.0) == SCALE_MAX


def test_the_falloff_is_linear_and_not_a_step() -> None:
    """Half the radius is half the score.

    A step would make a defect 199 m from a school score the same as one 10 m
    away and then fall off a cliff — a discontinuity a department notices and
    distrusts. Pinning the midpoint is what stops the shape being quietly
    changed to one.
    """
    assert poi_proximity_score(POI_ZERO_SCORE_RADIUS_M / 2) == pytest.approx(SCALE_MAX / 2)


@given(
    st.floats(min_value=0.0, max_value=2000.0, allow_nan=False),
    st.floats(min_value=0.0, max_value=2000.0, allow_nan=False),
)
def test_further_away_is_never_worth_more(near: float, far: float) -> None:
    """Monotonic over every distance, which is the whole claim of the component."""
    if near > far:
        near, far = far, near

    assert poi_proximity_score(near) >= poi_proximity_score(far)


@given(st.floats(min_value=-1000.0, max_value=5000.0, allow_nan=False))
def test_proximity_never_leaves_the_scale(distance: float) -> None:
    assert 0.0 <= poi_proximity_score(distance) <= SCALE_MAX


# ---------------------------------------------------------------------------
# The tile grid
# ---------------------------------------------------------------------------


@given(_latitudes, _longitudes, st.integers(min_value=10, max_value=18))
def test_a_tile_contains_the_point_that_produced_it(
    latitude: float, longitude: float, zoom: int
) -> None:
    """The round-trip, and the bug class it rules out.

    Web Mercator's y axis runs *downwards* — tile y=0 is the north edge — so an
    inverted sign produces indices that look entirely plausible, hit the unique
    index happily, and describe a square in the wrong hemisphere. Nothing
    downstream can detect that: a nearest-road query over the wrong square simply
    returns nothing, which is indistinguishable from an unmapped area.
    """
    x, y = tile_for(latitude, longitude, zoom=zoom)
    south, west, north, east = tile_bounds(x, y, zoom=zoom)

    # The tolerance is not slack, it is the round-trip's exact cost. `tile_for`
    # projects with `asinh(tan(lat))` and `tile_bounds` inverts with
    # `atan(sinh(...))`; neither is exact in binary floating point, so a point
    # sitting *on* a tile edge can come back a few ulps outside the box it
    # produced. Hypothesis found it immediately with a latitude of 1e-57 — the
    # equator, which is a tile edge at every zoom. One nanodegree is about a
    # tenth of a millimetre, against a grid two kilometres wide and GPS fixes
    # tens of metres out: demanding exactness here would be asserting a property
    # of IEEE 754 rather than of the grid.
    edge_tolerance_deg = 1e-9

    assert south - edge_tolerance_deg <= latitude <= north + edge_tolerance_deg
    assert west - edge_tolerance_deg <= longitude <= east + edge_tolerance_deg


@given(_latitudes, _longitudes, st.integers(min_value=10, max_value=18))
def test_tile_indices_stay_inside_the_grid(latitude: float, longitude: float, zoom: int) -> None:
    x, y = tile_for(latitude, longitude, zoom=zoom)

    assert 0 <= x < 2**zoom
    assert 0 <= y < 2**zoom


def test_bounds_are_returned_in_overpass_order() -> None:
    """``(south, west, north, east)``, which is *not* GeoJSON's order.

    The two are indistinguishable in a tuple of four floats, and swapping them
    builds a query that succeeds and asks about the wrong continent. Asserted
    against a known tile rather than a property, because the claim is about
    which name goes with which value.
    """
    south, west, north, east = tile_bounds(*tile_for(18.52, 73.85, zoom=14), zoom=14)

    assert south < north
    assert west < east
    # Pune, so both are positive — a sign error in either axis fails here.
    assert 18.0 < south < 19.0
    assert 73.0 < west < 74.0


def test_a_zoom_14_tile_is_a_couple_of_kilometres_across() -> None:
    """The number the settings docstring claims, checked rather than asserted.

    ``OsmSettings.tile_zoom``'s comment says a zoom-14 square is about 2 km at
    Pune's latitude, and that number is the justification for the whole grid
    choice — small enough that one fetch is a modest query, large enough that a
    ward is tens of tiles. A docstring nobody checks is how a grid silently
    becomes 150 km wide.
    """
    south, west, north, east = tile_bounds(*tile_for(18.52, 73.85, zoom=14), zoom=14)
    metres_per_degree = 111_320.0
    height_m = (north - south) * metres_per_degree
    width_m = (east - west) * metres_per_degree * math.cos(math.radians(south))

    assert 1_500 < height_m < 3_000
    assert 1_500 < width_m < 3_000


def test_the_poles_do_not_produce_an_undefined_tile() -> None:
    """Mercator is undefined at the poles and ``tan`` diverges there.

    No complaint will ever be filed at the North Pole, which is exactly why this
    is worth clamping and testing: an unreachable branch that raises inside a
    pipeline stage is a crash on a citizen's submission for an input nobody
    thought about.
    """
    for latitude in (90.0, -90.0, 89.999):
        x, y = tile_for(latitude, 0.0, zoom=14)

        assert 0 <= x < 2**14
        assert 0 <= y < 2**14
