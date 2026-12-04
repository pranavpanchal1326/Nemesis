"""Fitting Stage 1's per-category radius, on the calibration half only.

**What this exists to fix.** Phase 10's first measurement failed its
zero-false-merge clause on two potholes thirty metres apart, and its own
diagnosis showed why no threshold could rescue it: the true-duplicate and
false-merge *confidence* distributions interleave, because two citizens
describing two different potholes on one street write nearly the same sentence.
The separating signal is not in the text. It is in the geometry, and
``DedupBand`` has been per-category since Phase 6 precisely so it can be used —
while ``policy.baselines`` gave every category the same 50 m.

**The rule, stated once.** For a category, over the calibration half:

``within``
    The largest distance from a report to the first report of its own incident.
    This is the real quantity Stage 1 compares, not the corpus's declared
    jitter: the harness seeds a cluster's centroid from the first report and
    never moves it, so "how far can a duplicate be from the cluster it must
    join" is a distance to that point.
``between``
    The smallest distance from a report to the first report of a *different*
    incident of the same category — counting only pairs whose timestamps fall
    inside the band's time window. A pair outside the window is already held
    apart by the time predicate, so its distance says nothing about what the
    radius needs to be. Without this restriction a repaired-and-reopened defect,
    which sits at the same coordinates as its predecessor by definition, would
    drive ``between`` to nearly zero and refuse every fit.

The radius is the **midpoint** of the two, and the fit is refused unless
``within < between`` with the radius strictly inside. A midpoint rather than
anything cleverer because there are a handful of groups per category: a rule
with a tunable in it would be a second thing fitted to the same small sample,
and the midpoint is the one choice that needs no justification beyond "as far
from both failure modes as the evidence allows".

**A fit is only offered where the default is demonstrably too loose.** If the
nearest same-category neighbour in the calibration half is further away than the
default radius, nothing in the evidence says the default would ever have merged
them, and the category keeps it. That is why ``footpath_damage`` and the water
categories come out of this unfitted: the corpus has no near-pair for them, and
inventing a tighter radius from a 9 km separation would be a number about the
arithmetic rather than about the city.

**What this cannot establish.** The corpus geography is authored. The
separations the fit exploits were chosen by the team from real spacing between
consecutive point defects, and the jitter from the scale of handset GPS error,
but neither was surveyed. So this module shows that per-category geometry is
applied correctly and that the text modality's interleaving is no longer what
decides these cases — not that 20 m is the right radius for a real city. Only
field data settles that, and the published report says so in those words.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from nemesis.dedup.corpus import Corpus, Hardness, Incident, Report
from nemesis.trust.exif import haversine_meters

#: How much closer than the default a neighbour must be before a fit is offered.
#: Equality rather than a margin: the question is simply whether the default
#: radius would have admitted the neighbour at all.
#:
#: Haversine here against PostGIS ``ST_Distance`` on geography in the engine —
#: a spheroid. The two differ by well under 0.5%, which is centimetres at these
#: distances and three orders of magnitude inside the margin any fit below
#: leaves itself.
_DEFAULT_RADIUS_METERS: Final = 50.0


@dataclass(frozen=True, slots=True)
class CategoryFit:
    """What the calibration half says about one category's radius."""

    category: str
    #: Largest distance from a report to its own incident's first report.
    within_meters: float
    #: Smallest distance to a different same-category incident, inside the
    #: time window. ``None`` when the category has no such neighbour at all.
    between_meters: float | None
    #: The fitted radius, or ``None`` when the fit was refused.
    radius_meters: float | None
    #: Why, in a sentence, for the published table. Always set — a refusal that
    #: does not say why reads as an oversight.
    reason: str
    #: Incidents and reports the two numbers were computed from.
    incidents: int
    reports: int

    @property
    def fitted(self) -> bool:
        return self.radius_meters is not None


def _first_reports(incidents: Sequence[Incident]) -> dict[str, Report]:
    return {incident.id: incident.reports[0] for incident in incidents}


def _distance(left: Report, right: Report) -> float:
    return haversine_meters(
        lat1=left.latitude, lon1=left.longitude, lat2=right.latitude, lon2=right.longitude
    )


def fit_category(
    corpus: Corpus, *, category: str, time_window_hours: int, default_radius_meters: float
) -> CategoryFit:
    """Fit one category's radius from this corpus half. See the module docstring."""
    incidents = [incident for incident in corpus.incidents if incident.category == category]
    reports = [report for incident in incidents for report in incident.reports]
    anchors = _first_reports(incidents)

    within = 0.0
    for report in reports:
        within = max(within, _distance(anchors[report.incident_id], report))

    between: float | None = None
    window_seconds = time_window_hours * 3600.0
    for report in reports:
        for incident_id, anchor in anchors.items():
            if incident_id == report.incident_id:
                continue
            # The time predicate already separates these two; their distance is
            # not evidence about the radius. See the module docstring.
            if abs((report.reported_at - anchor.reported_at).total_seconds()) > window_seconds:
                continue
            gap = _distance(anchor, report)
            between = gap if between is None else min(between, gap)

    counts = {"incidents": len(incidents), "reports": len(reports)}

    if between is None:
        return CategoryFit(
            category=category,
            within_meters=round(within, 1),
            between_meters=None,
            radius_meters=None,
            reason=(
                "no second incident of this category falls inside the time window anywhere "
                "in the calibration half, so there is no separation to fit against and the "
                "default radius stands"
            ),
            **counts,
        )

    if between > default_radius_meters:
        return CategoryFit(
            category=category,
            within_meters=round(within, 1),
            between_meters=round(between, 1),
            radius_meters=None,
            reason=(
                f"the nearest same-category neighbour is {between:.0f} m away, beyond the "
                f"{default_radius_meters:.0f} m default, so nothing here shows the default "
                f"is too loose and it stands"
            ),
            **counts,
        )

    if within >= between:
        return CategoryFit(
            category=category,
            within_meters=round(within, 1),
            between_meters=round(between, 1),
            radius_meters=None,
            reason=(
                f"within-incident spread ({within:.0f} m) reaches the nearest neighbour "
                f"({between:.0f} m), so no radius separates duplicates from distinct "
                f"incidents and tightening one would only start losing true merges"
            ),
            **counts,
        )

    radius = round((within + between) / 2.0, 1)
    return CategoryFit(
        category=category,
        within_meters=round(within, 1),
        between_meters=round(between, 1),
        radius_meters=radius,
        reason=(
            f"duplicates reach {within:.0f} m from their cluster and the nearest distinct "
            f"incident sits at {between:.0f} m, so {radius:.0f} m is the midpoint"
        ),
        **counts,
    )


def fit_radii(
    corpus: Corpus,
    *,
    time_window_hours: int,
    default_radius_meters: float = _DEFAULT_RADIUS_METERS,
) -> tuple[CategoryFit, ...]:
    """Fit every category this corpus half carries, in category order.

    Returns refusals as well as fits. A category that could not be fitted is
    the most interesting row in the published table — it is the one still
    running on a radius nothing has measured — and dropping it would make the
    table look like a complete account of the taxonomy when it is not.
    """
    return tuple(
        fit_category(
            corpus,
            category=category,
            time_window_hours=time_window_hours,
            default_radius_meters=default_radius_meters,
        )
        for category in corpus.categories
    )


def radii(fits: Sequence[CategoryFit]) -> Mapping[str, float]:
    """Just the fitted ones, as ``category -> radius``, for seeding bands."""
    return {fit.category: fit.radius_meters for fit in fits if fit.radius_meters is not None}


def near_pair_categories(corpus: Corpus) -> tuple[str, ...]:
    """Categories this half carries a same-category near-pair group for.

    Used by the report to say plainly which categories had evidence available,
    separately from which ones a fit was produced for — the two can differ, and
    a reader checking the method needs to see both.
    """
    found = {
        group.primary_category for group in corpus.groups if group.hardness is Hardness.NEAR_PAIR
    }
    return tuple(sorted(found))


__all__ = [
    "CategoryFit",
    "fit_category",
    "fit_radii",
    "near_pair_categories",
    "radii",
]
