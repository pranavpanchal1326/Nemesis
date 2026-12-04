"""Composing a rubric result with §12.5's rule, and reproducing it afterwards.

**Why this is a separate module from the resolver's ``score_severity``.** That
function is Phase 6's and it applies *one* document: weighted sum, multiplier,
floor, clamp. §12.5 adds a second adjustment that is not part of the rubric's
arithmetic — a density multiplier applied once a cluster crosses a threshold —
and folding it into ``score_severity`` would mean every caller of a Phase 6
function suddenly needed a report count. So the composition lives here, and the
order it composes in is stated below rather than implied by the code.

**The order, and why the density multiplier goes last.**

    total  = Σ components[k] * weights[k]
    rubric = max(total * multiplier_applied, floor_applied)
    score  = min(rubric * density_multiplier, 10.0)

The floor is inside, because a category floor means "never below this, whatever
else happened" — that is Phase 6's documented intent and applying the density
multiplier before it would let the floor erase an escalation. The clamp is
outside and last, because 10.0 is the top of the scale and a density-escalated
9.5 must land at 10.0 rather than 11.875.

**``reproduce`` is the gate clause, as a function.** Phase 12's first gate clause
is that any scored complaint reproduces its score from its logged breakdown
alone. That is only a real claim if something actually recomputes it from the
payload and nothing else — no rubric lookup, no settings, no database. This is
that something, and the property test drives it over generated inputs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from nemesis.policy.documents import SeverityRubric
from nemesis.policy.resolver import score_severity
from nemesis.severity.measure import Measurements

#: Top of §13.1's scale. Duplicated from ``resolver`` deliberately: ``reproduce``
#: must not import the scoring path it is checking, or the two would agree by
#: construction and the gate clause would assert nothing.
SCALE_MAX: Final = 10.0

#: Float slack when comparing a reproduced score to a recorded one. A weighted
#: sum of four floats times two multipliers does not reassociate exactly, and a
#: gate that demanded bit equality would fail on arithmetic rather than on a
#: breakdown that does not add up.
REPRODUCTION_TOLERANCE: Final = 1e-9


@dataclass(frozen=True, slots=True)
class ScoredSeverity:
    """A score, everything that produced it, and why it was computed.

    This is the whole event payload in object form. It exists so the stage does
    not build a dict by hand — a payload assembled at the call site is one where
    a forgotten field is a runtime validation error inside a worker, after the
    work is done.
    """

    score: float
    components: dict[str, float]
    weights: dict[str, float]
    multiplier_applied: float
    floor_applied: float
    density_multiplier: float
    missing_components: list[str]
    reason: str

    def payload(self, *, policy_version: str) -> dict[str, Any]:
        return {
            "score": self.score,
            "components": self.components,
            "weights": self.weights,
            "policy_version": policy_version,
            "multiplier_applied": self.multiplier_applied,
            "floor_applied": self.floor_applied,
            "density_multiplier": self.density_multiplier,
            "missing_components": self.missing_components,
            "reason": self.reason,
        }


def density_multiplier_for(
    rubric: SeverityRubric, *, report_count: int, window_hours_elapsed: float | None
) -> float:
    """§12.5's multiplier, or 1.0 when the rule does not fire.

    **This is a threshold comparison and nothing else.** §12.5 says so: if the
    step is a hardcoded count rule rather than an LLM synthesis over aggregated
    evidence, it must be described as exactly that. There is no model here, no
    justification string, and the event records ``reason="cluster_density"`` so
    the distinction survives into the log.

    ``window_hours_elapsed`` is how long the cluster has been accumulating. The
    rule is "N reports *within* W hours", so a cluster that took three weeks to
    reach five reports is not dense and must not escalate — that is a steady
    trickle, which is a different fact about the world than five people
    reporting in one morning. ``None`` means the span is unknown, and the rule
    declines to fire: escalating on an unknown window would make the busiest
    path the one with the least evidence behind it.
    """
    rule = rubric.cluster_density
    if not rule.enabled:
        return 1.0
    if report_count < rule.report_count_threshold:
        return 1.0
    if window_hours_elapsed is None or window_hours_elapsed > rule.window_hours:
        return 1.0
    return rule.multiplier


def score_complaint(
    rubric: SeverityRubric,
    *,
    measurements: Measurements,
    lineage: tuple[str, ...] = (),
    reason: str = "initial",
) -> ScoredSeverity:
    """Apply the rubric to the measurements, then §12.5's rule.

    ``lineage`` is the category's ancestor walk, which is how a per-category
    floor or multiplier is found. Passing the bare key is correct for a tenant
    whose taxonomy does not define the category — ``resolve_severity_override``
    falls through to no override, which is the honest result.
    """
    result = score_severity(rubric, measurements=measurements.values, lineage=lineage)
    # Both inputs to the rule come off the same object. Taking the span as a
    # separate argument meant a caller could pass one span while `measurements`
    # carried another, and the stage did exactly that: it read the complaint's
    # projected state, which does not hold the cluster's timestamps at all.
    density = density_multiplier_for(
        rubric,
        report_count=measurements.report_count,
        window_hours_elapsed=measurements.window_hours_elapsed,
    )
    # Narrowed to the components this rubric actually has, and the narrowing
    # belongs here rather than in `measure`. `measure` reports everything it
    # could not measure — including the two that need OSM — without knowing
    # which rubric is about to be applied; the rubric is the only authority on
    # which components exist. A tenant whose rubric drops `road_class` is not
    # owed a note saying its road class was unavailable, and `severity_scored`
    # refuses such a payload outright: a breakdown naming an absent measurement
    # for a component nobody scored describes a different rubric.
    declared = {component.key for component in rubric.components}
    return ScoredSeverity(
        score=min(result.score * density, SCALE_MAX),
        components=dict(result.components),
        weights=dict(result.weights),
        multiplier_applied=result.multiplier_applied,
        floor_applied=result.floor_applied,
        density_multiplier=density,
        missing_components=sorted(set(measurements.missing) & declared),
        reason=reason,
    )


def reproduce(breakdown: Mapping[str, Any]) -> float:
    """Recompute a score from a logged breakdown and nothing else.

    Phase 12's first gate clause, as arithmetic. It takes a mapping — an event
    payload, or the ``severity_breakdown`` JSONB column, which carry the same
    fields — and reads no rubric, no settings and no database. That constraint is
    the point: a reproduction that consulted today's rubric would pass for a
    complaint scored last year under different weights, which is precisely the
    audit this clause exists to make possible.

    Raises ``KeyError`` on a breakdown missing a field it needs, rather than
    defaulting. A breakdown that cannot be reproduced must fail loudly here; a
    tolerant reader would return a plausible number for an unreproducible score,
    which is worse than no number at all.
    """
    components = breakdown["components"]
    weights = breakdown["weights"]
    total = sum(float(components[key]) * float(weights[key]) for key in weights)
    adjusted = total * float(breakdown["multiplier_applied"])
    floored = max(adjusted, float(breakdown["floor_applied"]))
    return min(floored * float(breakdown["density_multiplier"]), SCALE_MAX)


def reproduces(breakdown: Mapping[str, Any]) -> bool:
    """Whether a breakdown reproduces its own recorded score."""
    return abs(reproduce(breakdown) - float(breakdown["score"])) <= REPRODUCTION_TOLERANCE


__all__ = [
    "REPRODUCTION_TOLERANCE",
    "SCALE_MAX",
    "ScoredSeverity",
    "density_multiplier_for",
    "reproduce",
    "reproduces",
    "score_complaint",
]
