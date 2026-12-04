"""Turning a complaint into the four numbers §13.1's rubric weighs.

**A measurement is either taken or absent, and absent is a value here.** The
rubric's ``missing_component_score`` exists because a missing measurement is not
evidence of absence — but a 5.0 that was defaulted and a 5.0 that was measured
are the same float, so this module returns *which* components it could not
measure alongside the ones it could. ``severity_scored`` v2 records that set,
and §13.1 owes a citizen the difference between "we looked" and "we could not".

**Two of the four components come from OSM, and B-12.4 is what made them real.**
``road_class`` and ``poi_proximity`` are properties of the street network — a
road's ``highway`` tag and the distance to the nearest
``amenity=school|hospital`` — and ``nemesis.enrichment`` supplies both from a
local cache that a background sweep fills. This module asks for them and merges
whatever comes back; it does not know what Overpass is, and nothing on this code
path makes an outbound request.

**The degraded path did not go away, it became the cold-start case.** Before
B-12.4 both components were absent on every score, always. They are now absent
when the cache has not reached that square yet, when the warmer gave up on it,
when the report carries no coordinates, or when the nearest road's tag is one
this build cannot rank — each with its own sentence in ``absent``, because each
needs a different person to do a different thing. So the shape §24.2 requires to
be real shipped behaviour — a score computed from two of four components with
the other two declared missing — is still exactly what the first complaint in a
new deployment produces.

**``visual_damage`` is a proxy, and the proxy is the interesting part.** §13.1
specifies it as *"from CLIP confidence + damage-type weight"*. What this reads is
``classification_confidence`` — the calibrated confidence that the photograph
shows the category it was classified as. That is a measurement of *what the
defect is*, not of *how bad it is*: a crisp photograph of a shallow pothole can
score higher than a blurred one of a sinkhole. §13.2 authorises exactly this
("a rules engine with CV as one input") and it is still an approximation, so it
is named as one here, in the module that makes it, rather than discovered later
by someone reading the weights. Closing it needs severity-labelled photographs,
which is the same corpus gap as B-10.1.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.config import OsmSettings
from nemesis.db.models.complaint import ComplaintCluster
from nemesis.enrichment.osm import OsmEnrichment, enrich
from nemesis.observability.logging import get_logger

log = get_logger(__name__)

#: The four §13.1 component keys. Declared here as constants rather than written
#: as literals at each use, because they are the join between a policy document
#: a tenant edits and the code that supplies values for it: a typo in one place
#: produces a component that silently takes ``missing_component_score`` forever,
#: which looks exactly like a degraded measurement.
COMPONENT_VISUAL_DAMAGE: Final = "visual_damage"
COMPONENT_ROAD_CLASS: Final = "road_class"
COMPONENT_POI_PROXIMITY: Final = "poi_proximity"
COMPONENT_CLUSTER_COUNT: Final = "cluster_count"

#: Components nothing in this build can measure, with the reason, so the log can
#: say *why* a component is absent rather than only that it is.
#:
#: **Empty since B-12.4, and kept rather than deleted.** It held ``road_class``
#: and ``poi_proximity`` until the OSM enrichment landed, and the comment above
#: it predicted exactly this: "keyed by component so a future OSM provider
#: removes an entry and nothing else changes". Both entries were removed and
#: nothing else changed. It stays because the *category* has not gone away —
#: §13.1 is not the last rubric this system will have, and the next component
#: nobody can measure yet belongs here rather than as a special case somewhere
#: in the function below.
UNMEASURABLE: Final[dict[str, str]] = {}

#: The scale every component is expressed on. §13.1's rubric is 0-10 and
#: ``score_severity`` clamps to it; a measurement that arrived on 0-1 and was
#: not scaled would be a tenth of its intended contribution and would look like
#: a weight that had been mistuned.
SCALE_MAX: Final = 10.0


@dataclass(frozen=True, slots=True)
class Measurements:
    """What could be measured, and what could not.

    ``values`` carries only the components that were genuinely measured.
    ``score_severity`` fills the rest from the rubric, which keeps the decision
    about *what a missing component is worth* in the approved document where a
    tenant can see it, rather than in this module.
    """

    values: dict[str, float]
    #: Component key → why it could not be measured. Logged, and the keys go
    #: into ``severity_scored.missing_components``.
    absent: dict[str, str]
    #: The cluster this complaint belongs to, and how many reports it holds.
    #: Carried because §12.5's rule needs the count and re-reading it would be a
    #: second query against a row this function already fetched.
    cluster_id: uuid.UUID | None
    report_count: int
    #: Hours between the cluster's first and last report — the span §12.5's rule
    #: measures its threshold *within*. ``None`` when there is no cluster or its
    #: timestamps cannot be compared, and the rule then declines to fire.
    #:
    #: **It comes from the cluster row and not from the complaint's projected
    #: state, and that distinction cost a test.** The first version of the stage
    #: read ``cluster_first_reported`` off ``ctx.state``; those keys are not
    #: there, because they are facts about the *cluster's* chain and §9.1 keeps a
    #: complaint's state derived from its own log. The rule therefore never
    #: fired, silently, with the escalation enabled and the threshold crossed.
    window_hours_elapsed: float | None = None
    #: What the OSM cache said, carried for the log rather than for the score.
    #: §13.1 owes a citizen an explanation, and "a primary road, with a school
    #: 40 m away" is one where "8.0 and 8.0" is not. ``None`` only in tests that
    #: construct a ``Measurements`` directly; ``measure`` always sets it.
    geography: OsmEnrichment | None = None

    @property
    def missing(self) -> list[str]:
        return sorted(self.absent)


def _coordinate(value: Any) -> float | None:
    """A latitude or longitude off the projected state, or ``None``.

    Narrowed rather than cast at the call site: ``state`` is a ``Mapping[str,
    Any]`` read from a JSONB projection, so a coordinate can legitimately be a
    ``Decimal``, a ``float``, or absent, and ``float(None)`` inside a pipeline
    stage is a ``TypeError`` on a citizen's submission path. A value that is
    present but not a number is treated as absent, which the enrichment then
    reports as "the complaint carries no coordinates" — truthful, and the
    alternative is guessing at what a string was supposed to mean.

    ``bool`` is excluded explicitly because it is an ``int`` in Python and
    ``True`` would otherwise be latitude 1.0, which is a real place.
    """
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    return float(value)


def _visual_damage(state: Mapping[str, Any]) -> float | None:
    """Classification confidence, rescaled to the rubric's 0-10.

    ``None`` when the complaint was never classified — perception degraded, or
    the report arrived without a photograph. Not zero: zero on a 0-10 scale is
    the *least severe* reading, and a report that could not be classified is not
    thereby a mild one.
    """
    confidence = state.get("classification_confidence")
    if confidence is None:
        return None
    return min(max(float(confidence), 0.0), 1.0) * SCALE_MAX


def _cluster_count(report_count: int, *, cap: int) -> float:
    """Reports of the same incident, capped and rescaled to 0-10.

    The cap is §13.5's and the reason is in the baseline rubric's own
    description: without it a single busy street dominates the queue. A count at
    or above the cap scores the full 10, and one report scores the bottom of the
    scale rather than zero-by-accident — a single report is the normal case, not
    a defect with no support.
    """
    if cap <= 1:
        # A cap of one makes every complaint identical on this component. Degenerate
        # rather than impossible, and dividing by (cap - 1) below would raise.
        return SCALE_MAX if report_count >= 1 else 0.0
    bounded = min(max(report_count, 1), cap)
    return (bounded - 1) / (cap - 1) * SCALE_MAX


def _span_hours(first: Any, last: Any) -> float | None:
    """Hours between a cluster's first and last report.

    ``None`` when either timestamp is absent or naive. A naive timestamp would be
    interpreted in the worker's locale and the span would be wrong by the UTC
    offset — which for a six-hour window is the difference between a rule that
    fires and one that does not, decided by where the container is.
    """
    if not isinstance(first, datetime) or not isinstance(last, datetime):
        return None
    if first.tzinfo is None or last.tzinfo is None:
        return None
    return max((last - first).total_seconds(), 0.0) / 3600.0


async def measure(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    state: Mapping[str, Any],
    cluster_report_count_cap: int,
    osm_settings: OsmSettings,
    now: datetime,
) -> Measurements:
    """Gather what this build can measure for one complaint.

    Reads the cluster row for its report count, because that is a fact about
    *other* complaints and the projected state of this one cannot carry it.
    Everything else comes from ``state`` rather than from the ``complaints``
    table, so the §9.1 rule that current state is derived from events stays
    true for this stage too — plus the OSM cache, which is geography rather than
    state and is keyed on the coordinate ``state`` carries.

    ``osm_settings`` and ``now`` are arguments rather than reads, for the reason
    the whole severity package takes its inputs: ``now`` decides whether cached
    features are stale, and a function that read the clock could not be tested
    at the moment a TTL expires.
    """
    values: dict[str, float] = {}
    absent: dict[str, str] = dict(UNMEASURABLE)

    # Geography, from the local cache. This neither makes nor can make an
    # outbound request — see `nemesis.enrichment`.
    geography = await enrich(
        session,
        latitude=_coordinate(state.get("latitude")),
        longitude=_coordinate(state.get("longitude")),
        settings=osm_settings,
        now=now,
    )
    values.update(geography.values)
    absent.update(geography.absent)

    visual = _visual_damage(state)
    if visual is None:
        absent[COMPONENT_VISUAL_DAMAGE] = (
            "the complaint carries no classification confidence; it was never "
            "classified or perception degraded"
        )
    else:
        values[COMPONENT_VISUAL_DAMAGE] = visual

    cluster_id = state.get("cluster_id")
    report_count = 1
    window_hours_elapsed: float | None = None
    if cluster_id is None:
        # Dedup runs before scoring, so an unclustered complaint means dedup
        # degraded or decided `distinct` without recording membership. Either
        # way one report is the truthful count, not an absent measurement.
        absent.pop(COMPONENT_CLUSTER_COUNT, None)
        values[COMPONENT_CLUSTER_COUNT] = _cluster_count(1, cap=cluster_report_count_cap)
    else:
        row = (
            await session.execute(
                select(
                    ComplaintCluster.report_count,
                    ComplaintCluster.first_reported,
                    ComplaintCluster.last_reported,
                ).where(
                    ComplaintCluster.tenant_id == tenant_id,
                    ComplaintCluster.id == cluster_id,
                )
            )
        ).one_or_none()
        if row is None:
            # The complaint claims a cluster that is not there. A data-integrity
            # problem rather than a degraded measurement, so it is said loudly
            # and the component is treated as absent instead of silently scoring
            # as a single report.
            log.warning(
                "severity_cluster_missing",
                complaint_id=str(state.get("id")),
                cluster_id=str(cluster_id),
                consequence=(
                    "the cluster_count component is recorded as absent; the complaint "
                    "references a cluster row that does not exist for this tenant"
                ),
            )
            absent[COMPONENT_CLUSTER_COUNT] = "the referenced cluster row does not exist"
        else:
            report_count = int(row[0])
            window_hours_elapsed = _span_hours(row[1], row[2])
            values[COMPONENT_CLUSTER_COUNT] = _cluster_count(
                report_count, cap=cluster_report_count_cap
            )

    return Measurements(
        values=values,
        absent=absent,
        cluster_id=cluster_id,
        report_count=report_count,
        window_hours_elapsed=window_hours_elapsed,
        geography=geography,
    )


__all__ = [
    "COMPONENT_CLUSTER_COUNT",
    "COMPONENT_POI_PROXIMITY",
    "COMPONENT_ROAD_CLASS",
    "COMPONENT_VISUAL_DAMAGE",
    "SCALE_MAX",
    "UNMEASURABLE",
    "Measurements",
    "measure",
]
