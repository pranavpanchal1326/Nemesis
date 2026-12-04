"""OpenStreetMap enrichment — the two §13.1 components the pipeline could not measure.

**What this package is, in one sentence.** It answers two questions about a
coordinate — what class of road is this, and how close is the nearest school or
hospital — from a local cache of OSM features that a background sweep fills, so
that a pipeline stage on a citizen's submission path never waits on a third
party.

**B-12.4, and why it was the last thing standing in Phase 12.** §13.1 weighs four
components. Two of them have been taking the rubric's ``missing_component_score``
and appearing in ``missing_components`` on every single score since the severity
stage shipped, because there was no OSM in this repository. That was the designed
degraded path rather than a stub — and it was also half of §13.1 unbuilt.

**The reading order.**

1. ``scales`` — the arithmetic. OSM's ``highway`` taxonomy ranked 0-10, metres
   turned into proximity, and the slippy-tile grid. Pure functions; no session,
   no settings, no clock. Start here, because every judgement in the package is
   either in this module or is a database query.
2. ``cache`` — the read path, and the only module the pipeline touches. Three
   indexed queries and one upsert. It makes no outbound request and cannot.
3. ``osm`` — the two components, measured or declared absent with a reason. This
   is what ``severity.measure`` calls.
4. ``overpass`` — the client. One query, built and parsed, defensively.
5. ``warm`` — the sweep that fills the cache, on the warmer's clock.
6. ``tasks`` — the Beat binding.

**The one asymmetry to know before reading any of it.** With a fetched square
and nothing nearby, ``road_class`` is *absent* and ``poi_proximity`` is
*measured at zero*. A defect 200 m from any mapped way has no road class; a
defect 200 m from any school genuinely has no school nearby, and the baseline
rubric promises citizens exactly that. ``osm.enrich``'s docstring makes the
argument in full.

**Where the tenant boundary is, since there is no ``tenant_id`` in this package.**
A road's class is public geography; two tenants whose wards overlap are looking
at the same tarmac. ``db.models.osm`` states the argument and what the cache
therefore does and does not contain. The boundary that matters is enforced where
it always was — on ``complaints`` and on the events. This package reads a
coordinate and returns two floats.
"""

from __future__ import annotations

from nemesis.enrichment.osm import OsmEnrichment, enrich
from nemesis.enrichment.scales import (
    POI_ZERO_SCORE_RADIUS_M,
    ROAD_CLASS_SCORES,
    ROAD_SEARCH_RADIUS_M,
    poi_proximity_score,
    road_class_score,
    tile_bounds,
    tile_for,
)
from nemesis.enrichment.warm import WarmResult, sweep

__all__ = [
    "POI_ZERO_SCORE_RADIUS_M",
    "ROAD_CLASS_SCORES",
    "ROAD_SEARCH_RADIUS_M",
    "OsmEnrichment",
    "WarmResult",
    "enrich",
    "poi_proximity_score",
    "road_class_score",
    "sweep",
    "tile_bounds",
    "tile_for",
]
