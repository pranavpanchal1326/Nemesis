"""The labelled fixture set the §14 gate is measured against.

**What "labelled" means here, precisely.** The corpus is a list of *incidents*,
each with one or more citizen reports. Two reports of the same incident are a
true duplicate; two reports of different incidents are truly distinct, however
close together they sit and however alike they sound. Ground truth is therefore
a partition, not a list of pairs — which is the honest shape, because "is this
the same pothole" is a fact about the world and pairwise labels of a partition
can contradict each other in ways a partition cannot.

**Why the hard cases are deliberate.** Two potholes thirty metres apart on the
same street in the same week; a burst water main and a flooded junction at the
same corner. A corpus where every incident sits a kilometre from every other
measures the geospatial filter and reports it as dedup accuracy. These pairs are
the ones the gate is actually about, and the corpus says so in each incident's
``note`` so a reader can see what was and was not attempted.

**Why incidents are gathered into groups, and why the group is the split unit.**
Phase 10's first measurement could adopt neither of the two remedies its own
diagnosis named, because the corpus had no calibration/held-out split and tuning
against the only measurement available publishes a number about the tuning. A
split needs a unit, and neither obvious candidate works. Splitting by *report*
would tear an incident in half and destroy the ground truth, since the reports
of one incident are each other's labels. Splitting by *incident* would tear a
near-pair in half — and a near-pair separated across the two halves is a hard
case present on neither side, because each half would then hold one lonely
incident with nothing nearby to be confused with. So the unit is the **group**:
a set of incidents close enough to be candidates for one another. A group moves
whole, the hard case stays intact, and both halves get one.

**Hardness is declared, not inferred.** Each group says which kind of hard case
it is, and the four kinds are separated by *different predicates* in Stage 1 — a
same-category near-pair by the radius, a cross-category pair at one spot by the
category predicate, a repaired-and-reopened defect by the time window. Mixing
them in one stratum would let a split hand all the radius evidence to one side.
Stratifying by (hardness, category) is what makes a per-category radius fitted
on the calibration half measurable on the held-out half.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

CORPORA = Path(__file__).resolve().parent / "corpora"
DEFAULT_CORPUS = "municipality-dedup-v2"

#: Metres per degree of latitude. The corpus expresses within-incident jitter in
#: metres because "the second reporter stood six metres further along" is a
#: sentence somebody can check, and a decimal degree offset is not.
_METRES_PER_DEGREE = 111_320.0

#: Fraction of each stratum reserved for fitting. A third rather than a half,
#: matching ``perception.corpus``: the published number is the held-out one, and
#: a fit needs enough groups per stratum to be worth doing but not at the cost
#: of the measurement it exists to serve.
DEFAULT_CALIBRATION_FRACTION: Final = 1.0 / 3.0

#: Fewest groups a stratum may carry. Two, because that is the smallest number
#: that can appear on both sides of the split, and a hard case present only in
#: the calibration half is one the published number does not cover while the
#: report's own description says it does.
MIN_STRATUM_GROUPS: Final = 2


class CorpusError(Exception):
    """A corpus file cannot be used as a measurement instrument.

    Raised rather than repaired, for the reason ``perception.corpus`` states at
    length: every failure here produces a *number* if it is tolerated, and a
    number from a broken instrument is worse than none, because it is quotable.
    """


class Hardness(StrEnum):
    """Which Stage 1 predicate a group is the hard case for.

    The values are load-bearing rather than descriptive. ``calibration.fit_radii``
    reads them to decide which groups carry evidence about a radius, and a group
    whose hardness is anything but ``NEAR_PAIR`` carries none: a cross-category
    pair is held apart by the category predicate however close it is, and a
    reopened defect by the time window however far apart its reports are not.
    """

    #: Two incidents of the same category inside one radius of each other.
    NEAR_PAIR = "near_pair"
    #: Two incidents of different categories at one spot.
    CROSS_CATEGORY = "cross_category"
    #: One defect repaired and failing again outside the time window, labelled
    #: as two incidents because that is what the policy says they are.
    REOPENED = "reopened"
    #: An incident with no same-category neighbour.
    ISOLATED = "isolated"


class Split(StrEnum):
    CALIBRATION = "calibration"
    HOLDOUT = "holdout"


@dataclass(frozen=True, slots=True)
class Report:
    """One citizen's submission, and where its incident sits."""

    id: str
    incident_id: str
    group_id: str
    category: str
    locale: str
    text: str
    latitude: float
    longitude: float
    reported_at: datetime


@dataclass(frozen=True, slots=True)
class Incident:
    """One real-world problem. Its reports are each other's true duplicates."""

    id: str
    group_id: str
    category: str
    latitude: float
    longitude: float
    note: str
    reports: tuple[Report, ...]


@dataclass(frozen=True, slots=True)
class Group:
    """Incidents close enough to be candidates for one another.

    The unit the split moves. ``primary_category`` is the category the group's
    hardness is *about* — for a cross-category pair or a reopened defect the
    group holds more than one category, and the stratum needs one name.
    """

    id: str
    hardness: Hardness
    primary_category: str
    note: str
    incidents: tuple[Incident, ...]

    @property
    def stratum(self) -> tuple[str, str]:
        return (self.hardness.value, self.primary_category)

    @property
    def reports(self) -> tuple[Report, ...]:
        return tuple(report for incident in self.incidents for report in incident.reports)


@dataclass(frozen=True, slots=True)
class Corpus:
    corpus_id: str
    template: str
    description: str
    authored: str
    licence: str
    groups: tuple[Group, ...]
    #: Every incident, in group order. Stored rather than derived from
    #: ``groups`` because a pre-split corpus file has incidents and no groups at
    #: all, and a property would have had to invent a grouping to return them.
    incidents: tuple[Incident, ...]
    #: Which half this is, when it is a half. ``None`` for the whole corpus, so
    #: a report can never print "held-out" over a number measured on all of it.
    split: Split | None = None

    @property
    def reports(self) -> tuple[Report, ...]:
        """Every report, in submission order.

        Chronological rather than grouped by incident, because that is the order
        the engine will see them in production and dedup is order-dependent by
        construction: the second report of an incident can only merge into a
        cluster the first one created.
        """
        everything = [report for incident in self.incidents for report in incident.reports]
        return tuple(sorted(everything, key=lambda report: (report.reported_at, report.id)))

    @property
    def truth(self) -> dict[str, str]:
        """Report id → incident id. The partition, as a lookup."""
        return {report.id: report.incident_id for report in self.reports}

    @property
    def categories(self) -> tuple[str, ...]:
        return tuple(sorted({incident.category for incident in self.incidents}))

    def counts(self) -> dict[tuple[str, str], int]:
        """Groups per stratum. What ``_validate`` checks and the report prints."""
        counts: dict[tuple[str, str], int] = {}
        for group in self.groups:
            counts[group.stratum] = counts.get(group.stratum, 0) + 1
        return counts

    def pairs(self) -> Iterator[tuple[Report, Report, bool]]:
        """Every unordered pair and whether it is a true duplicate.

        Reported alongside the sequential measurement because the two answer
        different questions: the pair count says how discriminable the corpus
        is in principle, and the sequential run says what the engine did with it
        in the order it actually arrives.
        """
        everything = self.reports
        for index, left in enumerate(everything):
            for right in everything[index + 1 :]:
                yield left, right, left.incident_id == right.incident_id

    def halves(
        self, *, calibration_fraction: float = DEFAULT_CALIBRATION_FRACTION
    ) -> tuple[Corpus, Corpus]:
        """``(calibration, holdout)``, stratified by (hardness, category).

        Deterministic from the corpus file alone: within each stratum the groups
        are ordered by ``sha256(corpus_id + group id)`` and the first
        ``ceil(n * fraction)`` go to calibration. No seed, because a seed is one
        more thing that has to travel with the report for the number to be
        reproducible, and it is the thing most likely not to.

        ``ceil`` rather than ``round`` so a stratum of two contributes one to
        each side rather than zero to calibration.
        """
        if not self.groups:
            raise CorpusError(
                f"corpus {self.corpus_id!r} declares no groups, so it cannot be split. "
                f"A corpus without groups predates the split and can only be measured "
                f"whole — which is what its published number already says."
            )
        if not 0.0 < calibration_fraction < 1.0:
            raise CorpusError(
                f"calibration_fraction must be strictly between 0 and 1; "
                f"{calibration_fraction} would leave one of the two halves empty and the "
                f"report would be measuring the set it was fitted on"
            )
        calibration: list[Group] = []
        holdout: list[Group] = []
        for _, members in sorted(self._by_stratum().items()):
            ordered = sorted(members, key=self._rank)
            cut = math.ceil(len(ordered) * calibration_fraction)
            calibration.extend(ordered[:cut])
            holdout.extend(ordered[cut:])
        return (
            self._subset(calibration, split=Split.CALIBRATION),
            self._subset(holdout, split=Split.HOLDOUT),
        )

    def _subset(self, groups: Sequence[Group], *, split: Split) -> Corpus:
        ordered = tuple(sorted(groups, key=lambda group: group.id))
        return Corpus(
            corpus_id=self.corpus_id,
            template=self.template,
            description=self.description,
            authored=self.authored,
            licence=self.licence,
            groups=ordered,
            incidents=tuple(incident for group in ordered for incident in group.incidents),
            split=split,
        )

    def _by_stratum(self) -> dict[tuple[str, str], list[Group]]:
        grouped: dict[tuple[str, str], list[Group]] = {}
        for group in self.groups:
            grouped.setdefault(group.stratum, []).append(group)
        return grouped

    def _rank(self, group: Group) -> str:
        return hashlib.sha256(f"{self.corpus_id}\x00{group.id}".encode()).hexdigest()


def _offset(latitude: float, longitude: float, *, metres: float) -> tuple[float, float]:
    return latitude + metres / _METRES_PER_DEGREE, longitude


def _report_of(
    item: dict[str, Any], *, incident: dict[str, Any], group_id: str, origin: datetime
) -> Report:
    latitude, longitude = _offset(
        float(incident["latitude"]),
        float(incident["longitude"]),
        metres=float(item.get("offset_meters", 0.0)),
    )
    return Report(
        id=item["id"],
        incident_id=incident["id"],
        group_id=group_id,
        category=incident["category"],
        locale=item.get("locale", "en"),
        text=item["text"],
        latitude=latitude,
        longitude=longitude,
        reported_at=origin + timedelta(hours=float(item.get("offset_hours", 0.0))),
    )


def _incident_of(entry: dict[str, Any], *, group_id: str, origin: datetime) -> Incident:
    return Incident(
        id=entry["id"],
        group_id=group_id,
        category=entry["category"],
        latitude=float(entry["latitude"]),
        longitude=float(entry["longitude"]),
        note=entry.get("note", ""),
        reports=tuple(
            _report_of(item, incident=entry, group_id=group_id, origin=origin)
            for item in entry["reports"]
        ),
    )


def _group_of(entry: dict[str, Any], *, origin: datetime) -> Group:
    try:
        hardness = Hardness(entry["hardness"])
    except ValueError as exc:
        raise CorpusError(
            f"group {entry.get('id')!r} declares hardness {entry.get('hardness')!r}, "
            f"which is not one of {', '.join(item.value for item in Hardness)}. Hardness "
            f"decides which groups carry evidence about a radius, so an unrecognised "
            f"value cannot be treated as a harmless label"
        ) from exc
    group_id = str(entry["id"])
    return Group(
        id=group_id,
        hardness=hardness,
        primary_category=str(entry["primary_category"]),
        note=entry.get("note", ""),
        incidents=tuple(
            _incident_of(item, group_id=group_id, origin=origin) for item in entry["incidents"]
        ),
    )


def load(name: str = DEFAULT_CORPUS, *, base: datetime | None = None) -> Corpus:
    """Read a corpus file and resolve its relative offsets into absolutes.

    Accepts both shapes. A file with ``groups`` is splittable; a file with
    top-level ``incidents`` is the pre-split shape, loads with no groups, and
    raises from ``halves`` rather than inventing a grouping for it — the old
    published number was measured whole and must stay reproducible as such.
    """
    path = CORPORA / f"{name}.json"
    if not path.is_file():
        available_names = ", ".join(sorted(item.stem for item in CORPORA.glob("*.json"))) or "none"
        raise FileNotFoundError(f"no dedup corpus named {name!r}; available: {available_names}")
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    origin = base or datetime.fromisoformat(f"{raw['authored']}T06:00:00+00:00")

    if "groups" in raw:
        groups = tuple(_group_of(entry, origin=origin) for entry in raw["groups"])
        incidents = tuple(incident for group in groups for incident in group.incidents)
    else:
        # The pre-split shape: incidents and no group to move them by. It loads,
        # so the number published against it stays reproducible, and `halves` is
        # the thing that refuses rather than a grouping invented here.
        groups = ()
        incidents = tuple(
            _incident_of(entry, group_id="", origin=origin) for entry in raw["incidents"]
        )

    corpus = Corpus(
        corpus_id=raw["corpus_id"],
        template=raw["template"],
        description=raw["description"],
        authored=raw["authored"],
        licence=raw.get("licence", ""),
        groups=groups,
        incidents=incidents,
    )
    _validate(corpus, splittable=bool(groups))
    return corpus


def _validate(corpus: Corpus, *, splittable: bool) -> None:
    if not corpus.incidents:
        raise CorpusError(f"corpus {corpus.corpus_id!r} is empty; there is nothing to measure")

    seen: set[str] = set()
    duplicates: set[str] = set()
    for report in corpus.reports:
        if report.id in seen:
            duplicates.add(report.id)
        seen.add(report.id)
    if duplicates:
        raise CorpusError(
            f"duplicate report id(s): {', '.join(sorted(duplicates))}. Ids key the truth "
            f"map, so a duplicate would score one report against the other's incident"
        )

    incident_ids = [incident.id for incident in corpus.incidents]
    if len(incident_ids) != len(set(incident_ids)):
        raise CorpusError(
            "duplicate incident id(s); an incident id is a ground-truth label and two "
            "incidents sharing one would be silently treated as duplicates of each other"
        )

    for incident in corpus.incidents:
        if not incident.reports:
            raise CorpusError(f"incident {incident.id!r} has no reports, so it labels nothing")
        if incident.reports[0].latitude != incident.latitude:
            raise CorpusError(
                f"incident {incident.id!r} does not start at its own centre: its first "
                f"report carries a non-zero offset_meters. The harness seeds a cluster "
                f"centroid from the first report, so every distance the engine measures "
                f"is from that point — an incident whose first report is already offset "
                f"makes the within-incident jitter this corpus declares a different "
                f"quantity from the one Stage 1 compares"
            )

    if not splittable:
        return

    thin = sorted(
        f"{hardness}/{category} ({count})"
        for (hardness, category), count in corpus.counts().items()
        if count < MIN_STRATUM_GROUPS
    )
    if thin:
        raise CorpusError(
            f"stratum too small to appear on both sides of the split: {', '.join(thin)}. "
            f"Either add a second group or drop the stratum — a hard case that reaches "
            f"the report with no held-out group is one the published number does not "
            f"cover while the corpus description says it does"
        )


@lru_cache(maxsize=4)
def content_hash(name: str = DEFAULT_CORPUS) -> str:
    """A stable digest of the corpus file, stamped onto every published number.

    Without it a report says "precision 1.0 on municipality-dedup-v2" and the
    next reader has no way to know whether their copy of the corpus is the one
    that produced it.
    """
    return hashlib.sha256((CORPORA / f"{name}.json").read_bytes()).hexdigest()[:12]


def available() -> Sequence[str]:
    return sorted(item.stem for item in CORPORA.glob("*.json"))


__all__ = [
    "CORPORA",
    "DEFAULT_CALIBRATION_FRACTION",
    "DEFAULT_CORPUS",
    "MIN_STRATUM_GROUPS",
    "Corpus",
    "CorpusError",
    "Group",
    "Hardness",
    "Incident",
    "Report",
    "Split",
    "available",
    "content_hash",
    "load",
]
