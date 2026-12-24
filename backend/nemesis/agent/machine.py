"""The state machine. Pure: no database, no clock, no model client.

It says which actions are allowed, binds their arguments, and checks the
conclusion. Everything outside is reached through ``Ports``, which is what lets
``replay`` run this same code against the recorded log and compare. A replay
that used different code would prove only that the copy agrees with itself.

**The step that picks a tool is never shown a resident's words.** ``Ports.choose``
is handed the case and the tool results, and nothing else exists here for it to
be handed. Only ``Ports.conclude`` may load the reports' text.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from nemesis.agent.contracts import (
    JUDGED_FROM_WORDS,
    SUPPORTS_SAME,
    Action,
    AgentFailureError,
    Case,
    Conclusion,
    FailedAt,
    LocationHistoryResult,
    MapDistanceResult,
    NearbyIncident,
    PlaceReading,
    Reason,
    Recommendation,
    Step,
    Verdict,
)

TOOL_FOR: Final = {
    Action.LOCATION_HISTORY: "location_history",
    Action.WIDER_HISTORY: "location_history",
    Action.MAP_DISTANCE: "map_distance",
}

#: "Very close" is inside half the category's own radius, so it moves with the
#: tenant's policy rather than being a distance written here.
_VERY_CLOSE_SHARE: Final = 0.5
_WIDER_RADIUS_FACTOR: Final = 2.0
_WIDER_WINDOW_FACTOR: Final = 4
_MAX_RADIUS_METERS: Final = 500.0
_MAX_WINDOW_HOURS: Final = 24 * 365
_HISTORY_LIMIT: Final = 5
_MAP_INCIDENTS: Final = 3


@dataclass(slots=True)
class Findings:
    """What the run has learned so far."""

    case: Case
    used: list[Action] = field(default_factory=list)
    incidents: dict[str, NearbyIncident] = field(default_factory=dict)
    places: dict[str | None, PlaceReading] = field(default_factory=dict)

    def ranked(self) -> list[NearbyIncident]:
        """Likeliest near miss first: best similarity, then nearest."""
        return sorted(
            self.incidents.values(),
            key=lambda item: (
                -max(item.image_similarity or 0.0, item.text_similarity or 0.0),
                item.distance_meters,
                item.cluster_id,
            ),
        )


class Ports(Protocol):
    """Each may raise ``AgentFailureError``, which ends the run honestly."""

    async def choose(self, findings: Findings, options: Sequence[Action]) -> Action: ...

    async def run_tool(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]: ...

    async def conclude(self, findings: Findings) -> Verdict: ...


def allowed_actions(findings: Findings) -> tuple[Action, ...]:
    """What may happen next, given what the last tool returned."""
    used = findings.used
    if Action.LOCATION_HISTORY not in used:
        return (Action.LOCATION_HISTORY,)
    options = []
    if findings.incidents and Action.MAP_DISTANCE not in used:
        options.append(Action.MAP_DISTANCE)
    if Action.WIDER_HISTORY not in used:
        options.append(Action.WIDER_HISTORY)
    options.append(Action.CONCLUDE)
    return tuple(options)


def arguments_for(action: Action, findings: Findings) -> dict[str, Any]:
    """Bound here, from policy and earlier results. Never by the model."""
    case = findings.case
    if action is Action.LOCATION_HISTORY:
        return {
            "radius_meters": min(case.radius_meters, _MAX_RADIUS_METERS),
            "window_hours": min(case.window_hours, _MAX_WINDOW_HOURS),
            "limit": _HISTORY_LIMIT,
        }
    if action is Action.WIDER_HISTORY:
        return {
            "radius_meters": min(case.radius_meters * _WIDER_RADIUS_FACTOR, _MAX_RADIUS_METERS),
            "window_hours": min(case.window_hours * _WIDER_WINDOW_FACTOR, _MAX_WINDOW_HOURS),
            "limit": _HISTORY_LIMIT,
        }
    return {"cluster_ids": [item.cluster_id for item in findings.ranked()[:_MAP_INCIDENTS]]}


def absorb(findings: Findings, action: Action, result: Mapping[str, Any]) -> None:
    findings.used.append(action)
    if action is Action.MAP_DISTANCE:
        for place in MapDistanceResult.model_validate(result).places:
            findings.places[place.cluster_id] = place
        return
    for incident in LocationHistoryResult.model_validate(result).incidents:
        findings.incidents[incident.cluster_id] = incident


def facts_for(findings: Findings, incident: NearbyIncident | None) -> frozenset[Reason]:
    """The reasons the evidence actually supports, for one incident."""
    case = findings.case
    facts: set[Reason] = set()
    if case.several_close_matches:
        facts.add(Reason.SEVERAL_CLOSE_MATCHES)
    if incident is None:
        facts.add(Reason.NOTHING_NEARBY)
        return frozenset(facts)

    if incident.distance_meters <= case.radius_meters * _VERY_CLOSE_SHARE:
        facts.add(Reason.VERY_CLOSE)
    elif incident.distance_meters > case.radius_meters:
        facts.add(Reason.FAR_APART)
    if incident.hours_apart <= case.window_hours:
        facts.add(Reason.CLOSE_IN_TIME)
    else:
        facts.add(Reason.LONG_GAP)
    if incident.image_similarity is not None:
        if incident.image_similarity >= case.merge_threshold:
            facts.add(Reason.PHOTOS_ALIKE)
        elif incident.image_similarity < case.investigate_threshold:
            facts.add(Reason.PHOTOS_DIFFER)
    if incident.job == "finished":
        facts.add(Reason.EARLIER_JOB_FINISHED)

    here, there = findings.places.get(None), findings.places.get(incident.cluster_id)
    if here is not None and there is not None:
        if "measured" not in (here.coverage, there.coverage) or here.coverage != there.coverage:
            facts.add(Reason.MAP_NOT_AVAILABLE)
        elif here.road_type and there.road_type and here.road_type != there.road_type:
            facts.add(Reason.DIFFERENT_ROAD_TYPE)
    return frozenset(facts)


def settle(findings: Findings, verdict: Verdict) -> tuple[Recommendation, str | None, list[Reason]]:
    """Check the model's answer against the evidence.

    A reason the evidence does not support is dropped. "Same problem" needs a
    named incident and at least one supporting fact; "different problem" needs
    any surviving reason. Failing either, the answer becomes "cannot tell",
    because a wrong "same problem" is the costlier mistake (§14.3).
    """
    named = findings.incidents.get(verdict.cluster_id or "")
    ranked = findings.ranked()
    incident = named or (ranked[0] if ranked else None)
    true_here = facts_for(findings, incident)
    allowed = true_here | (JUDGED_FROM_WORDS if incident is not None else frozenset())
    reasons = [reason for reason in dict.fromkeys(verdict.reasons) if reason in allowed]

    recommendation = verdict.recommendation
    if recommendation is Recommendation.SAME_PROBLEM and (
        named is None or not SUPPORTS_SAME & true_here
    ):
        recommendation = Recommendation.CANNOT_TELL
    if recommendation is Recommendation.DIFFERENT_PROBLEM and not reasons:
        recommendation = Recommendation.CANNOT_TELL
    return recommendation, None if incident is None else incident.cluster_id, reasons


async def investigate(
    case: Case,
    ports: Ports,
    *,
    record: Callable[[Step], Awaitable[None]],
) -> Conclusion:
    """Run to a conclusion. Always returns one; a failure is a conclusion too.

    ``record`` is awaited before the next choice is made, so a run that dies
    leaves every completed step in the log.
    """
    findings = Findings(case)
    calls = 0
    while True:
        options = allowed_actions(findings)
        chosen_by = "rule" if len(options) == 1 else "model"
        try:
            action = options[0] if len(options) == 1 else await ports.choose(findings, options)
            if action not in options:
                raise AgentFailureError("action_not_allowed", dependency="ollama")
        except AgentFailureError as failure:
            return _degraded(failure, FailedAt.CHOOSE, calls, options)
        if action is Action.CONCLUDE:
            break

        arguments = arguments_for(action, findings)
        calls += 1
        base = {
            "step": calls,
            "action": action,
            "tool": TOOL_FOR[action],
            "options": options,
            "chosen_by": chosen_by,
            "arguments": arguments,
        }
        try:
            result = await ports.run_tool(TOOL_FOR[action], arguments)
        except AgentFailureError as failure:
            await record(
                Step.model_validate({**base, "result": None, "failure_mode": failure.code})
            )
            return _degraded(failure, FailedAt.TOOL, calls, options)
        await record(Step.model_validate({**base, "result": result}))
        absorb(findings, action, result)

    try:
        verdict = await ports.conclude(findings)
    except AgentFailureError as failure:
        return _degraded(failure, FailedAt.CONCLUDE, calls, options, chosen_by=chosen_by)
    recommendation, cluster_id, reasons = settle(findings, verdict)
    return Conclusion(
        outcome="recommended",
        recommendation=recommendation,
        cluster_id=cluster_id,
        reasons=tuple(reasons),
        verdict=verdict,
        adjusted=recommendation is not verdict.recommendation
        or tuple(reasons) != tuple(dict.fromkeys(verdict.reasons)),
        options=options,
        chosen_by="rule" if chosen_by == "rule" else "model",
        tool_calls_made=calls,
    )


def _degraded(
    failure: AgentFailureError,
    failed_at: FailedAt,
    calls: int,
    options: tuple[Action, ...],
    *,
    chosen_by: str | None = None,
) -> Conclusion:
    return Conclusion.model_validate(
        {
            "outcome": "degraded",
            "failed_at": failed_at,
            "failure_mode": failure.code,
            "tool_calls_made": calls,
            "options": options,
            "chosen_by": chosen_by,
        }
    )
