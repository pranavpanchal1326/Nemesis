"""§13 severity scoring — the rubric, its measurements, and the §12.5 rule.

**What this package is, in one sentence.** It turns a complaint's projected state
into four numbers, applies an approved rubric document to them, and records the
arithmetic in a shape that reproduces the result from the log alone.

**§13.2 is the honest framing and it is worth repeating here rather than
pointing at it.** This is *a rules engine with CV as one input*, not a trained
severity model. There is no labelled severity dataset in this repository and
none is pretended at: the weights are a document somebody argued about, and the
score's credibility comes from being fully explainable rather than from being
learned. Phase 11 is where resolution outcomes start feeding back.

**The split across modules mirrors the split in what can go wrong.**
``measure`` reads state and a cluster row and can be wrong about the *inputs*;
``score`` is arithmetic and can be wrong about the *formula*; ``stage`` knows
about the pipeline and can be wrong about *when*. The first needs a database,
the second needs a property test, the third needs an integration test — and
collapsing them into one module would mean testing all three the weakest way.
"""

from __future__ import annotations

from nemesis.severity.measure import (
    COMPONENT_CLUSTER_COUNT,
    COMPONENT_POI_PROXIMITY,
    COMPONENT_ROAD_CLASS,
    COMPONENT_VISUAL_DAMAGE,
    Measurements,
    measure,
)
from nemesis.severity.rescore import Rescored, RescoreResult
from nemesis.severity.score import ScoredSeverity, reproduce, score_complaint
from nemesis.severity.stage import severity_scoring_stage

__all__ = [
    "COMPONENT_CLUSTER_COUNT",
    "COMPONENT_POI_PROXIMITY",
    "COMPONENT_ROAD_CLASS",
    "COMPONENT_VISUAL_DAMAGE",
    "Measurements",
    "RescoreResult",
    "Rescored",
    "ScoredSeverity",
    "measure",
    "reproduce",
    "score_complaint",
    "severity_scoring_stage",
]
