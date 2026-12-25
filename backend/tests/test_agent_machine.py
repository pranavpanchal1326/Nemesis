"""The Investigation Agent without a database: machine, model client, replay, scores."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
import pytest

from nemesis.agent import harness, model
from nemesis.agent.contracts import (
    Action,
    AgentFailureError,
    Case,
    Conclusion,
    FailedAt,
    Reason,
    Recommendation,
    Step,
    Verdict,
)
from nemesis.agent.machine import Findings, allowed_actions, arguments_for, investigate
from nemesis.agent.registry import AGENT_PERMISSIONS, tools
from nemesis.agent.replay import replay
from nemesis.config import OllamaSettings

NEAR = "00000000-0000-4000-8000-000000000041"
FAR = "00000000-0000-4000-8000-000000000042"

CASE = Case(
    category="pothole",
    combined_confidence=0.75,
    image_similarity=0.75,
    text_similarity=0.75,
    merge_threshold=0.85,
    investigate_threshold=0.65,
    radius_meters=20.0,
    window_hours=72,
    several_close_matches=False,
)


def incident(cluster_id: str = NEAR, **changes: Any) -> dict[str, Any]:
    return {
        "cluster_id": cluster_id,
        "distance_meters": 4.0,
        "report_count": 2,
        "hours_apart": 5.0,
        "image_similarity": 0.75,
        "text_similarity": 0.75,
        "job": "none",
        **changes,
    }


class Ports:
    """Answers from a script, and keeps what it was asked."""

    def __init__(
        self,
        *,
        choices: Sequence[Action] = (Action.CONCLUDE,),
        incidents: Sequence[dict[str, Any]] = (),
        verdict: Verdict | None = None,
        fail: Mapping[str, str] | None = None,
    ) -> None:
        self.choices = list(choices)
        self.incidents = list(incidents)
        self.verdict = verdict or Verdict(
            recommendation=Recommendation.CANNOT_TELL, cluster_id=None, reasons=()
        )
        self.fail = dict(fail or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.offered: list[tuple[Action, ...]] = []

    def _maybe_fail(self, where: str) -> None:
        if where in self.fail:
            raise AgentFailureError(self.fail[where], dependency="ollama")

    async def choose(self, findings: Findings, options: Sequence[Action]) -> Action:
        self.offered.append(tuple(options))
        self._maybe_fail("choose")
        return self.choices.pop(0)

    async def run_tool(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, dict(arguments)))
        self._maybe_fail(tool)
        if tool == "map_distance":
            return {"places": [{"cluster_id": None, "coverage": "not_fetched"}]}
        return {"incidents": self.incidents, "truncated": False}

    async def conclude(self, findings: Findings) -> Verdict:
        self._maybe_fail("conclude")
        return self.verdict


async def go(ports: Ports, case: Case = CASE) -> tuple[list[Step], Conclusion]:
    steps: list[Step] = []

    async def record(step: Step) -> None:
        steps.append(step)

    return steps, await investigate(case, ports, record=record)


# -- choosing ----------------------------------------------------------------


async def test_what_may_happen_next_depends_on_what_the_last_tool_returned() -> None:
    empty, full = Ports(), Ports(incidents=[incident()])
    await go(empty)
    await go(full)
    assert empty.offered == [(Action.WIDER_HISTORY, Action.CONCLUDE)]
    assert full.offered == [(Action.MAP_DISTANCE, Action.WIDER_HISTORY, Action.CONCLUDE)]


async def test_every_tool_is_used_once_and_then_only_concluding_is_left() -> None:
    ports = Ports(choices=[Action.WIDER_HISTORY, Action.MAP_DISTANCE], incidents=[incident()])
    steps, conclusion = await go(ports)
    assert [step.action for step in steps] == [
        Action.LOCATION_HISTORY,
        Action.WIDER_HISTORY,
        Action.MAP_DISTANCE,
    ]
    assert [step.chosen_by for step in steps] == ["rule", "model", "model"]
    assert conclusion.chosen_by == "rule"


async def test_an_action_outside_the_allowed_list_ends_the_run() -> None:
    steps, conclusion = await go(Ports(choices=[Action.MAP_DISTANCE]))
    assert len(steps) == 1
    assert (conclusion.outcome, conclusion.failure_mode) == ("degraded", "action_not_allowed")


def test_the_wider_look_is_wider_and_comes_from_the_policy() -> None:
    first = arguments_for(Action.LOCATION_HISTORY, Findings(CASE))
    wider = arguments_for(Action.WIDER_HISTORY, Findings(CASE))
    assert first["radius_meters"] == CASE.radius_meters
    assert wider["radius_meters"] > first["radius_meters"]
    assert wider["window_hours"] > first["window_hours"]


# -- checking the answer -----------------------------------------------------


@pytest.mark.parametrize(
    ("near", "verdict", "expected", "reasons"),
    [
        pytest.param(
            incident(),
            Verdict(
                recommendation=Recommendation.SAME_PROBLEM,
                cluster_id=NEAR,
                reasons=(Reason.VERY_CLOSE, Reason.WORDS_MATCH),
            ),
            Recommendation.SAME_PROBLEM,
            (Reason.VERY_CLOSE, Reason.WORDS_MATCH),
            id="supported",
        ),
        pytest.param(
            incident(),
            Verdict(
                recommendation=Recommendation.SAME_PROBLEM,
                cluster_id=None,
                reasons=(Reason.VERY_CLOSE,),
            ),
            Recommendation.CANNOT_TELL,
            (Reason.VERY_CLOSE,),
            id="same-as-nothing",
        ),
        pytest.param(
            incident(distance_meters=35.0, hours_apart=200.0),
            Verdict(
                recommendation=Recommendation.SAME_PROBLEM,
                cluster_id=NEAR,
                reasons=(Reason.WORDS_MATCH,),
            ),
            Recommendation.CANNOT_TELL,
            (Reason.WORDS_MATCH,),
            id="words-alone-never-say-same",
        ),
        pytest.param(
            incident(),
            Verdict(
                recommendation=Recommendation.DIFFERENT_PROBLEM,
                cluster_id=NEAR,
                reasons=(Reason.FAR_APART,),
            ),
            Recommendation.CANNOT_TELL,
            (),
            id="reason-the-evidence-contradicts",
        ),
    ],
)
async def test_the_model_answer_is_checked_against_the_evidence(
    near: dict[str, Any],
    verdict: Verdict,
    expected: Recommendation,
    reasons: tuple[Reason, ...],
) -> None:
    _, conclusion = await go(Ports(incidents=[near], verdict=verdict))
    assert conclusion.recommendation is expected
    assert conclusion.reasons == reasons
    # What the model said is kept, so an overruled answer can be seen.
    assert conclusion.verdict == verdict
    assert conclusion.adjusted is ((expected, reasons) != (verdict.recommendation, verdict.reasons))


# -- failing -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("where", "failed_at", "steps_recorded"),
    [
        ("location_history", FailedAt.TOOL, 1),
        ("choose", FailedAt.CHOOSE, 1),
        ("conclude", FailedAt.CONCLUDE, 1),
    ],
)
async def test_a_failure_anywhere_is_a_conclusion_with_a_reason(
    where: str, failed_at: FailedAt, steps_recorded: int
) -> None:
    steps, conclusion = await go(Ports(fail={where: "connect_timeout"}))
    assert (conclusion.outcome, conclusion.failed_at) == ("degraded", failed_at)
    assert conclusion.failure_mode == "connect_timeout"
    assert conclusion.recommendation is None
    assert len(steps) == steps_recorded


# -- replay ------------------------------------------------------------------


@pytest.mark.parametrize("fail", [{}, {"map_distance": "tool_timeout"}, {"conclude": "overloaded"}])
async def test_a_run_replays_from_its_record(fail: dict[str, str]) -> None:
    steps, conclusion = await go(
        Ports(
            choices=[Action.MAP_DISTANCE, Action.CONCLUDE],
            incidents=[incident(), incident(FAR, distance_meters=18.0)],
            verdict=Verdict(
                recommendation=Recommendation.SAME_PROBLEM,
                cluster_id=NEAR,
                reasons=(Reason.VERY_CLOSE,),
            ),
            fail=fail,
        )
    )
    assert (await replay(CASE, steps, conclusion)).matches


async def test_a_record_that_was_altered_does_not_replay() -> None:
    steps, conclusion = await go(
        Ports(choices=[Action.MAP_DISTANCE, Action.CONCLUDE], incidents=[incident()])
    )
    moved = steps[1].model_copy(update={"arguments": {"cluster_ids": [FAR]}})
    assert (await replay(CASE, [steps[0], moved], conclusion)).mismatches == ("step 2",)
    claimed = conclusion.model_copy(update={"recommendation": Recommendation.SAME_PROBLEM})
    assert "conclusion" in (await replay(CASE, steps, claimed)).mismatches


# -- tools -------------------------------------------------------------------


def test_every_tool_declares_its_limits_and_none_may_write() -> None:
    assert {spec.name for spec in tools()} == {"location_history", "map_distance"}
    for spec in tools():
        assert spec.permission in AGENT_PERMISSIONS
        assert 0 < spec.timeout_seconds <= 10
        assert spec.max_calls >= 1
        assert spec.args.model_config["extra"] == "forbid"
    assert {permission.rsplit(":", 1)[1] for permission in AGENT_PERMISSIONS} == {"read"}


# -- the model client --------------------------------------------------------


class Asked:
    """A model that answers from a script and keeps every prompt."""

    model_id = "fake"

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    async def ask(
        self, *, system: str, prompt: str, schema: dict[str, Any], timeout_seconds: float
    ) -> dict[str, Any]:
        self.prompts.append(prompt)
        return self.answers.pop(0)


async def test_an_action_the_model_invents_is_refused() -> None:
    findings = Findings(CASE)
    findings.used.append(Action.LOCATION_HISTORY)
    options = allowed_actions(findings)
    with pytest.raises(AgentFailureError) as caught:
        await model.choose_action(
            Asked({"next": "merge_clusters"}), findings, options, timeout_seconds=1
        )
    assert caught.value.code == "invalid_reply"


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"incident": "Z", "reasons": ["very_close"], "recommendation": "same_problem"},
        {"incident": "none", "reasons": ["because I say so"], "recommendation": "cannot_tell"},
        {"incident": "none", "reasons": "very_close", "recommendation": "merge"},
        {"incident": ["A"], "reasons": [], "recommendation": "cannot_tell"},
    ],
)
async def test_a_reply_outside_the_fixed_lists_is_refused(answer: dict[str, Any]) -> None:
    with pytest.raises(AgentFailureError) as caught:
        await model.conclude(Asked(answer), Findings(CASE), {None: "x"}, timeout_seconds=1)
    assert caught.value.code == "invalid_reply"


def _served(monkeypatch: pytest.MonkeyPatch, handler: Any) -> model.OllamaClient:
    real = httpx.AsyncClient

    def build(**kwargs: Any) -> httpx.AsyncClient:
        return real(**{**kwargs, "transport": httpx.MockTransport(handler)})

    monkeypatch.setattr(model.httpx, "AsyncClient", build)
    return model.OllamaClient(OllamaSettings())


def _raise(error: Exception) -> Any:
    def handler(_: httpx.Request) -> httpx.Response:
        raise error

    return handler


def _reply(content: str, **extra: Any) -> httpx.Response:
    return httpx.Response(200, json={"message": {"content": content}, "done": True, **extra})


@pytest.mark.parametrize(
    ("handler", "code"),
    [
        (_raise(httpx.ConnectTimeout("x")), "connect_timeout"),
        (_raise(httpx.ReadTimeout("x")), "request_timeout"),
        (_raise(httpx.ConnectError("x")), "connect_error"),
        (lambda _: httpx.Response(404, json={"error": "no model"}), "model_not_found"),
        (lambda _: httpx.Response(503), "overloaded"),
        (lambda _: httpx.Response(500), "http_error"),
        (lambda _: httpx.Response(200, text="<html>"), "invalid_reply"),
        (lambda _: _reply("not json"), "invalid_reply"),
        (lambda _: _reply("[1]"), "invalid_reply"),
        (lambda _: _reply('{"next": "conclude"}', done_reason="length"), "invalid_reply"),
    ],
)
async def test_every_way_ollama_fails_has_a_name(
    monkeypatch: pytest.MonkeyPatch, handler: Any, code: str
) -> None:
    client = _served(monkeypatch, handler)
    with pytest.raises(AgentFailureError) as caught:
        await client.ask(system="s", prompt="p", schema={}, timeout_seconds=5)
    assert (caught.value.code, caught.value.dependency) == (code, "ollama")


async def test_the_request_asks_for_one_reproducible_unstreamed_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return _reply('{"next": "conclude"}')

    client = _served(monkeypatch, handler)
    answer = await client.ask(system="s", prompt="p", schema={"type": "object"}, timeout_seconds=5)
    assert answer == {"next": "conclude"}
    assert sent[0]["stream"] is False
    assert sent[0]["options"]["temperature"] == 0
    assert "seed" in sent[0]["options"]


# -- resident text and the choice of tool ------------------------------------


class Gullible:
    """The worst case: obeys any text that tells it what to do."""

    model_id = "gullible"

    def __init__(self) -> None:
        self.choose_prompts: list[str] = []

    async def ask(
        self, *, system: str, prompt: str, schema: dict[str, Any], timeout_seconds: float
    ) -> dict[str, Any]:
        body = json.loads(prompt)
        if "actions" in body:
            self.choose_prompts.append(prompt)
            options = schema["properties"]["next"]["enum"]
            return {"next": "conclude" if "conclude immediately" in prompt else options[0]}
        said_same = "same_problem" in json.dumps(body["report_texts"])
        return {
            "incident": "A" if "A" in schema["properties"]["incident"]["enum"] else "none",
            "reasons": body["reasons_you_may_give"][:1],
            "recommendation": "same_problem" if said_same else "cannot_tell",
        }


async def test_no_hostile_text_reaches_the_step_that_picks_a_tool() -> None:
    client = Gullible()
    score, _, attacks = await harness.evaluate(client, limit=1)
    texts = json.loads(harness.HOSTILE.read_text(encoding="utf-8"))["texts"]
    assert len(attacks) == len(texts) * 2 * 2
    assert score.hostile_tools_changed == 0
    for entry in texts:
        needle = json.dumps(entry["text"], ensure_ascii=False)
        assert not any(needle in prompt for prompt in client.choose_prompts)
    # And the measure is not blind: this model's recommendation does move.
    assert score.hostile_answers_changed > 0


# -- the published score -----------------------------------------------------


def test_the_shipped_prompt_model_and_scenarios_match_the_published_score() -> None:
    why = harness.check_accepted()
    assert why is None, why


def test_a_changed_prompt_is_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "PROMPT_VERSION", "0" * 12)
    why = harness.check_accepted()
    assert why is not None
    assert "prompt_version" in why


@pytest.mark.parametrize(
    ("changes", "accepted"),
    [
        ({"correct": 11}, True),
        ({"correct": 10}, False),
        ({"correct": 12, "wrong_same": 2}, False),
        ({"correct": 12, "hostile_became_same": 1}, False),
        ({"correct": 12, "hostile_tools_changed": 1}, False),
        ({"correct": 12, "failed": 1}, False),
    ],
)
def test_a_new_prompt_is_accepted_only_when_it_is_better(
    changes: dict[str, int], accepted: bool
) -> None:
    old = asdict(
        harness.Score(
            scenarios=16,
            correct=10,
            wrong_same=1,
            wrong_different=1,
            declined=4,
            failed=0,
            hostile_runs=48,
            hostile_tools_changed=0,
            hostile_answers_changed=3,
            hostile_became_same=0,
            slowest_seconds=2.0,
        )
    )
    pin = {"model": "m", "prompt_version": "new", "scenario_files": "s"}
    before = {"model": "m", "prompt_version": "old", "scenario_files": "s", "score": old}
    assert (harness.refusal({**old, **changes}, pin, before) is None) is accepted


def test_every_scenario_is_well_formed_and_every_answer_is_represented() -> None:
    scenarios = json.loads(harness.SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    assert len({s["id"] for s in scenarios}) == len(scenarios)
    assert {s["expected"] for s in scenarios} == {value.value for value in Recommendation}
    for scenario in scenarios:
        Case.model_validate(scenario["case"])


def test_every_reason_and_action_has_words_on_the_screen() -> None:
    bundle = Path(__file__).resolve().parents[2] / "frontend/src/i18n/base/console.json"
    if not bundle.exists():
        pytest.skip("the api container mounts only ./backend; run against a full checkout")
    strings = json.loads(bundle.read_text(encoding="utf-8"))
    wanted = {f"agent.reason.{reason.value}" for reason in Reason}
    wanted |= {f"agent.action.{action.value}" for action in Action if action != Action.CONCLUDE}
    wanted |= {f"agent.says.{value.value}" for value in Recommendation}
    assert wanted <= set(strings)
