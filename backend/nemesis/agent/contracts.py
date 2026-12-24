"""The shapes the agent's parts exchange, and the closed sets they choose from.

Every value a model may pick is an enum member here. A model reply that is not
one of them is refused, so nothing it writes in free text can reach the log, a
screen, or a tool argument.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field


class AgentModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Action(StrEnum):
    """What the agent may do next. Each names server-bound arguments."""

    LOCATION_HISTORY = "location_history"
    #: The same tool over a wider area and a longer window.
    WIDER_HISTORY = "wider_history"
    MAP_DISTANCE = "map_distance"
    CONCLUDE = "conclude"


class Recommendation(StrEnum):
    SAME_PROBLEM = "same_problem"
    DIFFERENT_PROBLEM = "different_problem"
    CANNOT_TELL = "cannot_tell"


class Reason(StrEnum):
    """Why. A fixed list, because the log is permanent (gap G19, ADR-0088).

    All but the last two are checked against the evidence by ``machine``
    before they are recorded. The last two are the model's own reading of the
    reports' words, and the screen labels them as that.
    """

    VERY_CLOSE = "very_close"
    CLOSE_IN_TIME = "close_in_time"
    PHOTOS_ALIKE = "photos_alike"
    FAR_APART = "far_apart"
    LONG_GAP = "long_gap"
    PHOTOS_DIFFER = "photos_differ"
    DIFFERENT_ROAD_TYPE = "different_road_type"
    EARLIER_JOB_FINISHED = "earlier_job_finished"
    SEVERAL_CLOSE_MATCHES = "several_close_matches"
    NOTHING_NEARBY = "nothing_nearby"
    MAP_NOT_AVAILABLE = "map_not_available"
    WORDS_MATCH = "words_match"
    WORDS_DIFFER = "words_differ"


#: Facts that support "same problem". One of these must hold before that
#: recommendation stands, so a resident's words alone can never produce it.
SUPPORTS_SAME: Final = frozenset({Reason.VERY_CLOSE, Reason.CLOSE_IN_TIME, Reason.PHOTOS_ALIKE})
JUDGED_FROM_WORDS: Final = frozenset({Reason.WORDS_MATCH, Reason.WORDS_DIFFER})


class FailedAt(StrEnum):
    CHOOSE = "choose"
    TOOL = "tool"
    CONCLUDE = "conclude"


class AgentFailureError(Exception):
    """The run cannot finish, and why.

    ``code`` becomes a metric label and an event field, so it is one of a short
    set of names and never an exception's message.
    """

    def __init__(self, code: str, *, dependency: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.dependency = dependency


class Case(AgentModel):
    """What dedup knew when it gave up. The agent's starting point."""

    category: str | None
    combined_confidence: float | None
    image_similarity: float | None
    text_similarity: float | None
    merge_threshold: float
    investigate_threshold: float
    radius_meters: float
    window_hours: int
    #: True when two incidents both cleared the merge bar.
    several_close_matches: bool


# -- tool schemas ------------------------------------------------------------


class LocationHistoryArgs(AgentModel):
    radius_meters: float = Field(gt=0, le=500)
    window_hours: int = Field(gt=0, le=24 * 365)
    limit: int = Field(gt=0, le=10)


class NearbyIncident(AgentModel):
    cluster_id: str
    distance_meters: float
    report_count: int
    #: Between this report and the incident's latest one.
    hours_apart: float
    image_similarity: float | None
    text_similarity: float | None
    job: Literal["none", "open", "finished"]


class LocationHistoryResult(AgentModel):
    incidents: tuple[NearbyIncident, ...]
    #: The cap bound, so "nothing else nearby" would be a stronger claim than
    #: the query supports.
    truncated: bool


class MapDistanceArgs(AgentModel):
    cluster_ids: tuple[str, ...] = Field(min_length=1, max_length=3)


class PlaceReading(AgentModel):
    """``cluster_id`` is None for the report itself."""

    cluster_id: str | None
    #: "Not fetched yet", "the fetch failed" and "measured" are different facts.
    coverage: Literal["measured", "not_fetched", "failed"]
    road_type: str | None = None
    road_distance_meters: float | None = None
    amenity: str | None = None
    amenity_distance_meters: float | None = None


class MapDistanceResult(AgentModel):
    places: tuple[PlaceReading, ...]


# -- what a run produces -----------------------------------------------------


class Step(AgentModel):
    """One tool call. ``result`` is None exactly when it failed."""

    step: int
    action: Action
    tool: str
    options: tuple[Action, ...]
    #: ``rule`` when only one action was allowed and no model was asked.
    chosen_by: Literal["model", "rule"]
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    failure_mode: str | None = None


class Verdict(AgentModel):
    """The model's own answer, before anything checks it."""

    recommendation: Recommendation
    cluster_id: str | None
    reasons: tuple[Reason, ...]


class Conclusion(AgentModel):
    outcome: Literal["recommended", "degraded"]
    recommendation: Recommendation | None = None
    cluster_id: str | None = None
    reasons: tuple[Reason, ...] = ()
    #: What the model said. Differs from the above when a check overruled it.
    verdict: Verdict | None = None
    adjusted: bool = False
    options: tuple[Action, ...] = ()
    chosen_by: Literal["model", "rule"] | None = None
    failed_at: FailedAt | None = None
    failure_mode: str | None = None
    tool_calls_made: int = 0
