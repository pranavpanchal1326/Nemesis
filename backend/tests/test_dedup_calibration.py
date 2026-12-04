"""The split and the radius fit — the two things that make the gate's number mean something.

Phase 10's first pass failed its zero-false-merge clause and adopted neither
remedy its own diagnosis named, because the corpus had no held-out split and
tuning against the only measurement available publishes a number about the
tuning. These tests protect the machinery that fixed that, and they are mostly
about *refusals*: a split that silently put a stratum on one side, or a fit that
produced a confident radius from evidence it should have declined, would both
leave the published number looking exactly the same as a sound one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nemesis.control_plane import templates
from nemesis.dedup import calibration as calibration_module
from nemesis.dedup import corpus as corpus_module
from nemesis.dedup.corpus import Corpus, CorpusError, Group, Hardness, Incident, Report
from nemesis.policy.baselines import baseline_body
from nemesis.policy.documents import DedupThresholds, PolicyKind

BASE = datetime(2026, 1, 1, tzinfo=UTC)
_METRES_PER_DEGREE = 111_320.0


def _report(
    report_id: str,
    *,
    incident_id: str,
    group_id: str,
    category: str,
    north_meters: float = 0.0,
    east_meters: float = 0.0,
    hours: float = 0.0,
    latitude: float = 18.52,
    longitude: float = 73.84,
) -> Report:
    from math import cos, radians

    per_degree_east = _METRES_PER_DEGREE * cos(radians(latitude))
    return Report(
        id=report_id,
        incident_id=incident_id,
        group_id=group_id,
        category=category,
        locale="en",
        text=f"a report about {incident_id}",
        latitude=latitude + north_meters / _METRES_PER_DEGREE,
        longitude=longitude + east_meters / per_degree_east,
        reported_at=BASE + timedelta(hours=hours),
    )


def _incident(
    incident_id: str, *, group_id: str, category: str, reports: tuple[Report, ...]
) -> Incident:
    return Incident(
        id=incident_id,
        group_id=group_id,
        category=category,
        latitude=reports[0].latitude,
        longitude=reports[0].longitude,
        note="",
        reports=reports,
    )


def _group(
    group_id: str, *, hardness: Hardness, category: str, incidents: tuple[Incident, ...]
) -> Group:
    return Group(
        id=group_id,
        hardness=hardness,
        primary_category=category,
        note="",
        incidents=incidents,
    )


def _corpus(*groups: Group) -> Corpus:
    return Corpus(
        corpus_id="test-corpus",
        template="municipality",
        description="",
        authored="2026-01-01",
        licence="",
        groups=groups,
        incidents=tuple(incident for group in groups for incident in group.incidents),
    )


def _pair_group(
    group_id: str,
    *,
    category: str,
    separation_meters: float,
    jitter_meters: float,
    hours_apart: float = 1.0,
) -> Group:
    """Two incidents of one category, `separation_meters` apart."""
    left = _incident(
        f"{group_id}-a",
        group_id=group_id,
        category=category,
        reports=(
            _report(
                f"{group_id}-a1", incident_id=f"{group_id}-a", group_id=group_id, category=category
            ),
            _report(
                f"{group_id}-a2",
                incident_id=f"{group_id}-a",
                group_id=group_id,
                category=category,
                north_meters=jitter_meters,
                hours=hours_apart,
            ),
        ),
    )
    right = _incident(
        f"{group_id}-b",
        group_id=group_id,
        category=category,
        reports=(
            _report(
                f"{group_id}-b1",
                incident_id=f"{group_id}-b",
                group_id=group_id,
                category=category,
                east_meters=separation_meters,
                hours=hours_apart,
            ),
        ),
    )
    return _group(group_id, hardness=Hardness.NEAR_PAIR, category=category, incidents=(left, right))


# ---------------------------------------------------------------------------
# The split
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def shipped() -> Corpus:
    return corpus_module.load()


def test_the_split_puts_every_stratum_on_both_sides(shipped: Corpus) -> None:
    """The property the whole method rests on.

    A stratum present only in the calibration half is a hard case the published
    number does not cover while the report's description says it does — and
    nothing about the number would look wrong.
    """
    calibration, holdout = shipped.halves()

    assert set(calibration.counts()) == set(shipped.counts())
    assert set(holdout.counts()) == set(shipped.counts())


def test_the_split_is_a_partition(shipped: Corpus) -> None:
    calibration, holdout = shipped.halves()
    left = {group.id for group in calibration.groups}
    right = {group.id for group in holdout.groups}

    assert not left & right, "a group on both sides would be fitted on and measured on"
    assert left | right == {group.id for group in shipped.groups}


def test_the_split_is_reproducible_without_a_seed(shipped: Corpus) -> None:
    """Reproducible from the corpus file alone: a seed is one more thing that
    has to travel with the report for the number to be checkable, and it is the
    thing most likely not to."""
    first, _ = shipped.halves()
    again, _ = corpus_module.load().halves()

    assert [group.id for group in first.groups] == [group.id for group in again.groups]


def test_each_half_knows_which_half_it_is(shipped: Corpus) -> None:
    """So a report can never print "held-out" over a number measured on all of it."""
    calibration, holdout = shipped.halves()

    assert shipped.split is None
    assert calibration.split is corpus_module.Split.CALIBRATION
    assert holdout.split is corpus_module.Split.HOLDOUT


def test_both_halves_carry_a_same_category_near_pair(shipped: Corpus) -> None:
    """The case the gate is actually about has to be on both sides.

    On the calibration side there is nothing to fit without one; on the held-out
    side the zero-false-merge claim would be made against no hard case at all.
    """
    calibration, holdout = shipped.halves()

    assert calibration_module.near_pair_categories(calibration)
    assert calibration_module.near_pair_categories(holdout)


def test_a_corpus_with_no_groups_refuses_to_be_split() -> None:
    """The pre-split corpus still loads, so its published number stays
    reproducible, and it refuses here rather than inventing a grouping."""
    legacy = corpus_module.load("municipality-dedup-v1")

    assert legacy.reports
    with pytest.raises(CorpusError, match="no groups"):
        legacy.halves()


def test_a_thin_stratum_is_refused() -> None:
    """One group in a stratum cannot appear on both sides of the split."""
    lonely = _pair_group("only-one", category="pothole", separation_meters=30.0, jitter_meters=5.0)

    with pytest.raises(CorpusError, match="stratum too small"):
        corpus_module._validate(_corpus(lonely), splittable=True)


def test_an_incident_whose_first_report_is_offset_is_refused() -> None:
    """The harness seeds a cluster centroid from the first report, so an
    incident that does not start at its own centre makes the jitter the corpus
    declares a different quantity from the one Stage 1 compares."""
    moved = Incident(
        id="drifting",
        group_id="g",
        category="pothole",
        latitude=18.52,
        longitude=73.84,
        note="",
        reports=(
            _report(
                "drifting-r1",
                incident_id="drifting",
                group_id="g",
                category="pothole",
                north_meters=6.0,
            ),
        ),
    )
    group = _group("g", hardness=Hardness.ISOLATED, category="pothole", incidents=(moved,))

    with pytest.raises(CorpusError, match="does not start at its own centre"):
        corpus_module._validate(_corpus(group), splittable=False)


# ---------------------------------------------------------------------------
# The fit
# ---------------------------------------------------------------------------


def test_the_radius_is_the_midpoint_of_the_two_distances() -> None:
    corpus = _corpus(
        _pair_group("pair", category="pothole", separation_meters=30.0, jitter_meters=10.0)
    )

    fit = calibration_module.fit_category(
        corpus, category="pothole", time_window_hours=72, default_radius_meters=50.0
    )

    assert fit.within_meters == pytest.approx(10.0, abs=0.2)
    assert fit.between_meters == pytest.approx(30.0, abs=0.2)
    assert fit.radius_meters == pytest.approx(20.0, abs=0.2)


def test_a_fit_is_refused_when_the_two_distributions_touch() -> None:
    """Jitter reaching the neighbour means no radius separates them, and
    tightening one would only start losing true merges."""
    corpus = _corpus(
        _pair_group("pair", category="pothole", separation_meters=12.0, jitter_meters=14.0)
    )

    fit = calibration_module.fit_category(
        corpus, category="pothole", time_window_hours=72, default_radius_meters=50.0
    )

    assert fit.radius_meters is None
    assert "no radius separates" in fit.reason


def test_a_distant_neighbour_leaves_the_default_alone() -> None:
    """Nothing in the evidence says the default is too loose, so it stands.

    Without this the arithmetic would happily return a 2 km radius from two
    incidents 4 km apart, and publish it as a fitted number.
    """
    corpus = _corpus(
        _pair_group("pair", category="pothole", separation_meters=4000.0, jitter_meters=8.0)
    )

    fit = calibration_module.fit_category(
        corpus, category="pothole", time_window_hours=72, default_radius_meters=50.0
    )

    assert fit.radius_meters is None
    assert "beyond the 50 m default" in fit.reason


def test_a_category_with_one_incident_is_not_fitted() -> None:
    solo = _incident(
        "alone",
        group_id="g",
        category="footpath_damage",
        reports=(
            _report("alone-r1", incident_id="alone", group_id="g", category="footpath_damage"),
        ),
    )
    corpus = _corpus(
        _group("g", hardness=Hardness.ISOLATED, category="footpath_damage", incidents=(solo,))
    )

    fit = calibration_module.fit_category(
        corpus, category="footpath_damage", time_window_hours=72, default_radius_meters=50.0
    )

    assert fit.radius_meters is None
    assert fit.between_meters is None


def test_a_neighbour_outside_the_time_window_is_not_evidence_about_the_radius() -> None:
    """The case this rule exists for: a repaired-and-reopened defect.

    It sits at its predecessor's coordinates by definition, and the time
    predicate is what separates the two. Counting its distance would drive
    `between` to nearly zero and refuse every fit for that category — a radius
    silently abandoned because of a pair the radius was never deciding.
    """
    near = _pair_group("pair", category="pothole", separation_meters=30.0, jitter_meters=6.0)
    # A different part of the city, so the only distance-zero pair in this
    # corpus is the reopened one and the assertion below cannot pass by accident.
    elsewhere = {"latitude": 18.60, "longitude": 73.76}
    original = _incident(
        "reopened-a",
        group_id="reopened",
        category="pothole",
        reports=(
            _report(
                "reopened-a1",
                incident_id="reopened-a",
                group_id="reopened",
                category="pothole",
                **elsewhere,
            ),
        ),
    )
    again = _incident(
        "reopened-b",
        group_id="reopened",
        category="pothole",
        reports=(
            _report(
                "reopened-b1",
                incident_id="reopened-b",
                group_id="reopened",
                category="pothole",
                hours=2880.0,
                **elsewhere,
            ),
        ),
    )
    corpus = _corpus(
        near,
        _group(
            "reopened",
            hardness=Hardness.REOPENED,
            category="pothole",
            incidents=(original, again),
        ),
    )

    fit = calibration_module.fit_category(
        corpus, category="pothole", time_window_hours=72, default_radius_meters=50.0
    )

    assert fit.between_meters == pytest.approx(30.0, abs=0.2), (
        "the reopened pair sits at distance zero and must not be read as a separation"
    )
    assert fit.radius_meters is not None


def test_refusals_are_reported_rather_than_dropped() -> None:
    """A category still running on a radius nothing measured is the most
    interesting row in the published table."""
    corpus = _corpus(
        _pair_group("pair", category="pothole", separation_meters=30.0, jitter_meters=6.0),
        _pair_group("far", category="garbage_pile", separation_meters=900.0, jitter_meters=4.0),
    )

    fits = calibration_module.fit_radii(corpus, time_window_hours=72)

    assert {fit.category for fit in fits} == {"pothole", "garbage_pile"}
    assert set(calibration_module.radii(fits)) == {"pothole"}
    assert all(fit.reason for fit in fits)


# ---------------------------------------------------------------------------
# The drift guard
# ---------------------------------------------------------------------------


def _municipality_dedup() -> DedupThresholds:
    """The dedup document a municipality tenant is actually provisioned with.

    From the template, not the baseline: the fitted radii name a municipality's
    taxonomy, so the platform baseline — which every template is seeded from —
    must not carry them. See ADR-0069.
    """
    body = templates.policy_documents(templates.load("municipality"))[PolicyKind.DEDUP_THRESHOLDS]
    assert isinstance(body, DedupThresholds)
    return body


def test_the_shipped_radii_are_the_ones_the_calibration_half_fits() -> None:
    """The published report says these radii were fitted on the calibration
    half. This is what keeps that sentence true.

    Editing the corpus without re-fitting, or editing the template by hand,
    leaves every published number reproducing perfectly while its stated
    provenance is false. That is the failure this repository is least able to
    detect by reading a number, so it is asserted directly.
    """
    body = _municipality_dedup()
    default = next(band for band in body.bands if band.category is None)
    shipped_radii = {
        band.category: band.geo_radius_meters for band in body.bands if band.category is not None
    }

    calibration, _ = corpus_module.load().halves()
    fits = calibration_module.fit_radii(
        calibration,
        time_window_hours=default.time_window_hours,
        default_radius_meters=default.geo_radius_meters,
    )

    assert dict(calibration_module.radii(fits)) == shipped_radii


def test_no_per_category_band_moved_a_threshold() -> None:
    """The fit is geometric and nothing else.

    The first pass showed the confidence distributions interleave, so a
    threshold could not have been the fix; a per-category band that quietly
    carried a different one would be exactly the tuning this method exists to
    avoid, hidden inside a change that looks like geometry.
    """
    body = _municipality_dedup()
    default = next(band for band in body.bands if band.category is None)

    for band in body.bands:
        if band.category is None:
            continue
        assert band.merge_threshold == default.merge_threshold
        assert band.investigate_threshold == default.investigate_threshold
        assert band.image_weight == default.image_weight
        assert band.text_weight == default.text_weight
        assert band.time_window_hours == default.time_window_hours
        assert band.geo_radius_meters < default.geo_radius_meters


def test_the_template_default_band_matches_the_platform_baseline() -> None:
    """The template overrides geometry per category, not the default itself.

    If the template's own fallback band drifted from the baseline's, a
    municipality tenant would silently differ from every other tenant for every
    category that was never fitted — which is most of them — and nothing in the
    fitted-radii table would show it.
    """
    baseline = baseline_body(PolicyKind.DEDUP_THRESHOLDS)
    assert isinstance(baseline, DedupThresholds)
    platform_default = next(band for band in baseline.bands if band.category is None)
    template_default = next(band for band in _municipality_dedup().bands if band.category is None)

    assert template_default == platform_default


def test_the_platform_baseline_names_no_category() -> None:
    """It is seeded to every template, and most have no `pothole`.

    `policy.service._validate_references` refuses a document naming a category
    the tenant does not define, so a category in this baseline breaks
    provisioning for the campus and industrial-park templates. That is how this
    was found; this is what stops it coming back.
    """
    body = baseline_body(PolicyKind.DEDUP_THRESHOLDS)
    assert isinstance(body, DedupThresholds)

    assert [band.category for band in body.bands] == [None]
