"""Replaying a finished run from its events alone.

The machine runs again with ports that can only read back what was recorded:
no database, no Ollama, no resident's text. It must ask for the same tools with
the same arguments in the same order and reach the same conclusion. Anything
else is a mismatch, and is named.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nemesis.agent.contracts import (
    Action,
    AgentFailureError,
    Case,
    Conclusion,
    FailedAt,
    Step,
    Verdict,
)
from nemesis.agent.machine import Findings, investigate

#: A run cut off by a dead worker, concluded later by ``service``. The machine
#: never decided it, so there is no decision to reproduce after its last step.
ABANDONED = "abandoned"


@dataclass(frozen=True, slots=True)
class Replay:
    steps: tuple[Step, ...]
    conclusion: Conclusion
    mismatches: tuple[str, ...]

    @property
    def matches(self) -> bool:
        return not self.mismatches


class _RecordedPorts:
    def __init__(self, steps: Sequence[Step], conclusion: Conclusion) -> None:
        self._steps = list(steps)
        self._conclusion = conclusion
        self._next = 0

    def _failure(self) -> AgentFailureError:
        return AgentFailureError(self._conclusion.failure_mode or "unknown", dependency="recorded")

    async def choose(self, findings: Findings, options: Sequence[Action]) -> Action:
        if self._next < len(self._steps):
            return self._steps[self._next].action
        if self._conclusion.failed_at is FailedAt.CHOOSE:
            raise self._failure()
        return Action.CONCLUDE

    async def run_tool(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if self._next >= len(self._steps):
            raise AgentFailureError("replay_ran_past_the_log", dependency="recorded")
        step = self._steps[self._next]
        self._next += 1
        if step.result is None:
            raise AgentFailureError(step.failure_mode or "unknown", dependency="recorded")
        return dict(step.result)

    async def conclude(self, findings: Findings) -> Verdict:
        if self._conclusion.verdict is None:
            raise self._failure()
        return self._conclusion.verdict


async def replay(case: Case, steps: Sequence[Step], conclusion: Conclusion) -> Replay:
    replayed: list[Step] = []

    async def record(step: Step) -> None:
        replayed.append(step)

    outcome = await investigate(case, _RecordedPorts(steps, conclusion), record=record)

    mismatches = []
    if conclusion.failure_mode == ABANDONED:
        replayed = replayed[: len(steps)]
    elif outcome != conclusion:
        mismatches.append("conclusion")
    if len(replayed) != len(steps):
        mismatches.append(f"{len(steps)} steps recorded, {len(replayed)} replayed")
    mismatches += [
        f"step {recorded.step}"
        for recorded, again in zip(steps, replayed, strict=False)
        if recorded != again
    ]
    return Replay(tuple(replayed), outcome, tuple(mismatches))
