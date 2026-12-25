"""The Investigation Agent against a real database and the real dedup stage."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import BaseModel
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis import flags
from nemesis.agent import registry, service, tasks
from nemesis.agent import tools as agent_tools
from nemesis.agent.contracts import AgentFailureError, LocationHistoryArgs
from nemesis.agent.replay import ABANDONED, replay
from nemesis.config import Settings, get_settings
from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.event import Event
from nemesis.db.models.osm import OsmRoad, OsmTile
from nemesis.db.models.trust import ReviewQueueItem
from nemesis.domain.constants import SYSTEM_TENANT_ID
from nemesis.enrichment import cache
from nemesis.enrichment.scales import tile_for
from nemesis.events.store import EventStore
from nemesis.flags import FeatureFlags, MemoryFlagStore
from nemesis.flags.store import FlagOverride
from nemesis.pipeline import tasks as pipeline_tasks
from nemesis.pipeline.orchestrator import StageExecution
from nemesis.worker.celery_app import TASK_MODULES, celery_app
from tests.conftest import postgres_required
from tests.dedup_fixtures import PUNE_LAT, PUNE_LON, image_vector, text_vector
from tests.test_dedup_stage import run_dedup, seed_incident, submit
from tests.test_trust_api import reviewer_headers

pytestmark = [postgres_required, pytest.mark.integration]

SEED = 21.0
#: Rotates the vectors to a cosine of about 0.78, inside the middle band.
SPREAD = 0.8


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
def agent_flags(monkeypatch: pytest.MonkeyPatch) -> FeatureFlags:
    """The agent switched on, in memory, so no running stack's flags change."""
    evaluator = FeatureFlags(
        MemoryFlagStore({service.FLAG: FlagOverride(enabled=True)}), reload_interval_seconds=0.0
    )
    monkeypatch.setattr(service, "get_flags", lambda: evaluator)
    monkeypatch.setattr(tasks, "get_flags", lambda: evaluator)
    return evaluator


@pytest.fixture(autouse=True)
async def environment(bound_session: None) -> AsyncIterator[None]:
    yield
    await flags.close_flags()


class FakeModel:
    model_id = "fake-model"

    def __init__(self, *, raises: str | None = None) -> None:
        self.raises = raises
        self.prompts: list[dict[str, Any]] = []

    async def ask(
        self, *, system: str, prompt: str, schema: dict[str, Any], timeout_seconds: float
    ) -> dict[str, Any]:
        if self.raises:
            raise AgentFailureError(self.raises, dependency="ollama")
        body = json.loads(prompt)
        self.prompts.append(body)
        if "actions" in body:
            options = schema["properties"]["next"]["enum"]
            return {"next": "map_distance" if "map_distance" in options else "conclude"}
        return {
            "incident": "A",
            "reasons": ["very_close", "words_match"],
            "recommendation": "same_problem",
        }


async def unclear_report(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A report dedup really does send to a person: ``(report, item, neighbour)``."""
    neighbour = await seed_incident(sessions, tenant_id=tenant_id, seed=SEED, north_m=0.0)
    async with sessions() as session:
        complaint_id = await submit(session, tenant_id=tenant_id, seed=SEED, north_m=4.0)
        await session.execute(
            update(Complaint)
            .where(Complaint.tenant_id == tenant_id, Complaint.id == complaint_id)
            .values(
                text_embedding=text_vector(SEED, spread=SPREAD),
                image_embedding=image_vector(SEED, spread=SPREAD),
            )
        )
        await session.commit()
    await run_dedup(sessions, tenant_id=tenant_id, complaint_id=complaint_id)
    async with sessions() as session:
        item_id = (
            await session.execute(
                select(ReviewQueueItem.id).where(
                    ReviewQueueItem.tenant_id == tenant_id,
                    ReviewQueueItem.complaint_id == complaint_id,
                    ReviewQueueItem.reason == "ambiguous_dedup",
                )
            )
        ).scalar_one()
    return complaint_id, item_id, neighbour


async def trace_of(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    complaint_id: uuid.UUID,
    item_id: uuid.UUID,
) -> service.Trace:
    async with sessions() as session:
        trace = await service.read_trace(
            session, tenant_id=tenant_id, complaint_id=complaint_id, item_id=item_id
        )
    assert trace is not None
    return trace


async def current_state(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    complaint_id: uuid.UUID,
    item_id: uuid.UUID,
) -> tuple[Any, ...]:
    """Everything the agent could be tempted to change."""
    async with sessions() as session:
        report = await session.execute(
            select(Complaint.status, Complaint.cluster_id).where(
                Complaint.tenant_id == tenant_id, Complaint.id == complaint_id
            )
        )
        clusters = await session.execute(
            select(ComplaintCluster.id, ComplaintCluster.report_count)
            .where(ComplaintCluster.tenant_id == tenant_id)
            .order_by(ComplaintCluster.id)
        )
        item = await session.execute(
            select(ReviewQueueItem.status, ReviewQueueItem.evidence).where(
                ReviewQueueItem.tenant_id == tenant_id, ReviewQueueItem.id == item_id
            )
        )
        return report.one(), clusters.all(), item.one()


async def degradations(sessions: async_sessionmaker[AsyncSession]) -> list[tuple[str, str]]:
    async with sessions() as session:
        rows = await session.execute(
            select(Event.payload).where(
                Event.tenant_id == SYSTEM_TENANT_ID, Event.event_type == "system_degradation"
            )
        )
        return [(row["component"], row["failure_mode"]) for row in rows.scalars()]


# -- a run that works --------------------------------------------------------


async def test_the_agent_recommends_and_changes_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    complaint_id, item_id, neighbour = await unclear_report(sessions, tenant_id)
    before = await current_state(sessions, tenant_id, complaint_id, item_id)
    model = FakeModel()
    outcome = await service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=model)
    assert outcome == "recommended"
    assert await current_state(sessions, tenant_id, complaint_id, item_id) == before

    trace = await trace_of(sessions, tenant_id, complaint_id, item_id)
    assert [step.step.tool for step in trace.steps] == ["location_history", "map_distance"]
    assert trace.conclusion is not None
    assert trace.conclusion.recommendation == "same_problem"
    assert trace.conclusion.cluster_id == str(neighbour)
    assert trace.texts_compared == 2

    found = trace.steps[0].step.result
    assert found is not None
    # The report's own incident of one is not a neighbour.
    assert [incident["cluster_id"] for incident in found["incidents"]] == [str(neighbour)]

    # Only the last question carried a resident's words, and the log has none.
    assert "report_texts" not in model.prompts[0]
    assert model.prompts[-1]["report_texts"]["this_report"] == "a hole in the road"
    async with sessions() as session:
        logged = await session.execute(
            select(Event.payload).where(
                Event.tenant_id == tenant_id, Event.event_type.like("investigation_agent_%")
            )
        )
        assert "a hole in the road" not in json.dumps([dict(row) for row in logged.scalars()])


async def test_a_run_replays_from_the_log_with_its_sources_out_of_reach(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    complaint_id, item_id, _ = await unclear_report(sessions, tenant_id)
    await service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=FakeModel())
    trace = await trace_of(sessions, tenant_id, complaint_id, item_id)

    def unreachable(*_: Any, **__: Any) -> Any:
        raise AssertionError("a replay reached outside the log")

    monkeypatch.setattr(service, "session_scope", unreachable)
    monkeypatch.setattr(registry, "session_scope", unreachable)
    monkeypatch.setattr(registry, "invoke", unreachable)
    assert trace.conclusion is not None
    again = await replay(trace.case, [step.step for step in trace.steps], trace.conclusion)
    assert again.matches, again.mismatches


async def test_a_second_delivery_adds_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    complaint_id, item_id, _ = await unclear_report(sessions, tenant_id)
    await service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=FakeModel())
    first = await trace_of(sessions, tenant_id, complaint_id, item_id)
    again = await service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=FakeModel())
    assert again == "already_concluded"
    assert await trace_of(sessions, tenant_id, complaint_id, item_id) == first


async def test_two_workers_on_one_item_write_one_run(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    _, item_id, _ = await unclear_report(sessions, tenant_id)
    outcomes = await asyncio.gather(
        *(
            service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=FakeModel())
            for _ in range(2)
        )
    )
    assert "recommended" in outcomes
    async with sessions() as session:
        counts = await session.execute(
            select(Event.event_type, func.count())
            .where(Event.tenant_id == tenant_id, Event.event_type.like("investigation_agent_%"))
            .group_by(Event.event_type)
        )
        assert dict(counts.tuples().all()) == {
            service.INVOKED: 1,
            service.EVIDENCE: 2,
            service.CONCLUDED: 1,
        }


async def test_two_workers_that_both_look_before_either_writes(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store looks for an earlier delivery before it takes the chain lock.

    Held here until both have looked, because the plain race above loses only on
    a busy machine. The database refuses the second write; the worker that lost
    has to stop quietly instead of failing its task.
    """
    _, item_id, _ = await unclear_report(sessions, tenant_id)
    both_looked = asyncio.Barrier(2)
    look = EventStore._find_by_idempotency_key

    async def look_together(self: EventStore, tenant: uuid.UUID, key: str) -> Any:
        found = await look(self, tenant, key)
        if key == f"agent:{item_id}:invoked":
            async with asyncio.timeout(20):
                await both_looked.wait()
        return found

    monkeypatch.setattr(EventStore, "_find_by_idempotency_key", look_together)
    outcomes = await asyncio.gather(
        *(
            service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=FakeModel())
            for _ in range(2)
        )
    )
    assert sorted(outcomes) == ["in_progress", "recommended"]


# -- runs that do not --------------------------------------------------------


async def test_ollama_down_is_recorded_and_the_item_stays_with_the_reviewer(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    complaint_id, item_id, _ = await unclear_report(sessions, tenant_id)
    before = await current_state(sessions, tenant_id, complaint_id, item_id)
    outcome = await service.investigate_item(
        tenant_id=tenant_id, item_id=item_id, client=FakeModel(raises="connect_timeout")
    )
    assert outcome == "degraded"
    trace = await trace_of(sessions, tenant_id, complaint_id, item_id)
    assert trace.conclusion is not None
    assert trace.conclusion.failure_mode == "connect_timeout"
    assert trace.conclusion.recommendation is None
    assert await degradations(sessions) == [("agent.ollama", "connect_timeout")]
    assert before[2].status == "open"
    assert await current_state(sessions, tenant_id, complaint_id, item_id) == before


async def test_a_slow_tool_is_cut_off_and_recorded(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow(session: AsyncSession, context: Any, args: Any) -> BaseModel:
        await session.execute(text("SELECT pg_sleep(30)"))
        raise AssertionError("unreachable")

    monkeypatch.setitem(
        registry._TOOLS,
        "location_history",
        dataclasses.replace(agent_tools.LOCATION_HISTORY, run=slow, timeout_seconds=0.2),
    )
    complaint_id, item_id, _ = await unclear_report(sessions, tenant_id)
    async with asyncio.timeout(10):
        await service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=FakeModel())
    trace = await trace_of(sessions, tenant_id, complaint_id, item_id)
    assert trace.conclusion is not None
    assert trace.conclusion.failure_mode == "tool_timeout"
    assert trace.steps[0].step.result is None
    assert await degradations(sessions) == [("agent.database", "tool_timeout")]


async def test_a_model_that_never_finishes_is_cut_off(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Hangs(FakeModel):
        async def ask(self, **_: Any) -> dict[str, Any]:
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

    complaint_id, item_id, _ = await unclear_report(sessions, tenant_id)
    settings = get_settings()
    agent = settings.agent.model_copy(update={"model_call_timeout_seconds": 0.1})
    monkeypatch.setattr(
        service, "get_settings", lambda: settings.model_copy(update={"agent": agent})
    )
    async with asyncio.timeout(10):
        await service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=Hangs())
    trace = await trace_of(sessions, tenant_id, complaint_id, item_id)
    assert trace.conclusion is not None
    assert trace.conclusion.failure_mode == "request_timeout"


async def test_a_run_whose_worker_died_is_closed_later(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class WorkerDiedError(BaseException):
        pass

    class Killed(FakeModel):
        async def ask(self, **_: Any) -> dict[str, Any]:
            raise WorkerDiedError

    complaint_id, item_id, _ = await unclear_report(sessions, tenant_id)
    with pytest.raises(WorkerDiedError):
        await service.investigate_item(tenant_id=tenant_id, item_id=item_id, client=Killed())
    args: dict[str, Any] = {"tenant_id": tenant_id, "item_id": item_id, "client": FakeModel()}
    assert await service.investigate_item(**args) == "in_progress"

    monkeypatch.setattr(service.Trace, "overdue", lambda self, now: self.conclusion is None)
    assert await service.investigate_item(**args) == ABANDONED
    trace = await trace_of(sessions, tenant_id, complaint_id, item_id)
    assert trace.conclusion is not None
    assert trace.conclusion.failure_mode == ABANDONED
    again = await replay(trace.case, [step.step for step in trace.steps], trace.conclusion)
    assert again.matches, again.mismatches


async def test_off_is_the_default_and_means_no_run_at_all(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    agent_flags: FeatureFlags,
) -> None:
    complaint_id, item_id, _ = await unclear_report(sessions, tenant_id)
    await agent_flags.clear(service.FLAG)
    outcome = await service.investigate_item(
        tenant_id=tenant_id, item_id=item_id, client=FakeModel()
    )
    assert outcome == "disabled"
    async with sessions() as session:
        trace = await service.read_trace(
            session, tenant_id=tenant_id, complaint_id=complaint_id, item_id=item_id
        )
    assert trace is None


# -- the tools ---------------------------------------------------------------


async def test_a_tool_cannot_write(tenant_id: uuid.UUID) -> None:
    async def writes(session: AsyncSession, context: Any, args: Any) -> BaseModel:
        await session.execute(text("UPDATE tenants SET name = 'x'"))
        raise AssertionError("unreachable")

    spec = dataclasses.replace(agent_tools.LOCATION_HISTORY, run=writes)
    with pytest.raises(AgentFailureError) as caught:
        await registry.invoke(
            spec,
            registry.ToolContext(tenant_id, uuid.uuid4()),
            {"radius_meters": 10, "window_hours": 1, "limit": 1},
            calls_so_far=0,
            remaining_seconds=5,
        )
    assert caught.value.code == "tool_error"
    assert "read-only transaction" in str(caught.value)


@pytest.mark.parametrize(
    ("radius", "calls", "remaining", "code"),
    [
        (9e9, 0, 5.0, "tool_arguments_invalid"),
        (10, 2, 5.0, "tool_budget_spent"),
        (10, 0, 0.0, "run_budget_spent"),
    ],
)
async def test_the_registry_enforces_what_a_tool_declares(
    tenant_id: uuid.UUID, radius: float, calls: int, remaining: float, code: str
) -> None:
    with pytest.raises(AgentFailureError) as caught:
        await registry.invoke(
            agent_tools.LOCATION_HISTORY,
            registry.ToolContext(tenant_id, uuid.uuid4()),
            {"radius_meters": radius, "window_hours": 1, "limit": 1},
            calls_so_far=calls,
            remaining_seconds=remaining,
        )
    assert caught.value.code == code


async def test_history_never_crosses_a_tenant(
    sessions: async_sessionmaker[AsyncSession], tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    ours, theirs = tenants
    await seed_incident(sessions, tenant_id=theirs, seed=SEED, north_m=1.0)
    async with sessions() as session:
        complaint_id = await submit(session, tenant_id=ours, seed=SEED)
        result = await agent_tools._location_history(
            session,
            registry.ToolContext(ours, complaint_id),
            LocationHistoryArgs(radius_meters=100, window_hours=100, limit=5),
        )
    assert result.incidents == ()


async def test_the_map_tool_tells_measured_from_not_fetched(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    complaint_id, _, neighbour = await unclear_report(sessions, tenant_id)

    async def look() -> list[dict[str, Any]]:
        result = await registry.invoke(
            agent_tools.MAP_DISTANCE,
            registry.ToolContext(tenant_id, complaint_id),
            {"cluster_ids": [str(neighbour)]},
            calls_so_far=0,
            remaining_seconds=5,
        )
        return list(result["places"])

    zoom = get_settings().osm.tile_zoom
    x, y = tile_for(PUNE_LAT, PUNE_LON, zoom=zoom)
    now = datetime.now(tz=UTC)
    async with sessions() as session:
        tile = OsmTile(z=zoom, x=x, y=y, status="pending", requested_at=now)
        session.add(tile)
        await session.commit()
        tile_id = tile.id
    assert [place["coverage"] for place in await look()] == ["not_fetched", "not_fetched"]

    async with sessions() as session:
        await session.execute(
            update(OsmTile)
            .where(OsmTile.id == tile_id)
            .values(status=cache.STATUS_READY, fetched_at=now, expires_at=now + timedelta(days=1))
        )
        await session.execute(
            insert(OsmRoad).values(
                tile_id=tile_id,
                osm_id=1,
                highway="residential",
                geom=func.ST_GeogFromText(
                    f"SRID=4326;LINESTRING({PUNE_LON} {PUNE_LAT - 0.001},"
                    f"{PUNE_LON} {PUNE_LAT + 0.001})"
                ),
            )
        )
        await session.commit()
    places = await look()
    assert [place["coverage"] for place in places] == ["measured", "measured"]
    assert {place["road_type"] for place in places} == {"residential"}
    # Nothing within reach is an answer, not a missing one.
    assert places[0]["amenity"] is None

    # The map cache belongs to no tenant, so no fixture clears it. Its road
    # goes with it, by cascade.
    async with sessions() as session:
        await session.execute(delete(OsmTile).where(OsmTile.id == tile_id))
        await session.commit()


# -- wiring ------------------------------------------------------------------


async def test_dedup_hands_the_unclear_report_over(
    tenant_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = uuid.uuid4()
    sent: list[tuple[str, list[str | None]]] = []

    def send_task(name: str, *, args: list[str | None], queue: str) -> None:
        sent.append((name, args))

    async def executed(**_: Any) -> StageExecution:
        return StageExecution(
            stage="dedup",
            ran=True,
            already_ran=False,
            halted=False,
            halt_reason=None,
            events_appended=1,
            next_stage=None,
            unclear_duplicate_item=item,
        )

    monkeypatch.setattr(pipeline_tasks.celery_app, "send_task", send_task)
    monkeypatch.setattr(pipeline_tasks, "execute_stage", executed)
    await pipeline_tasks._run_stage(
        task=SimpleNamespace(request=SimpleNamespace(retries=0)),
        tenant_id=tenant_id,
        complaint_id=uuid.uuid4(),
        stage="dedup",
        correlation_id="abc",
    )
    assert sent == [(tasks.TASK_INVESTIGATE, [str(tenant_id), str(item), "abc"])]


def test_the_task_is_imported_and_the_sweep_is_scheduled() -> None:
    assert "nemesis.agent.tasks" in TASK_MODULES
    assert tasks.TASK_INVESTIGATE in celery_app.tasks
    scheduled = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    assert "nemesis.agent.sweep" in scheduled


async def test_the_sweep_finds_only_what_was_never_concluded(
    sessions: async_sessionmaker[AsyncSession],
    tenants: tuple[uuid.UUID, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done, lost = tenants
    _, done_item, _ = await unclear_report(sessions, done)
    _, lost_item, _ = await unclear_report(sessions, lost)
    await service.investigate_item(tenant_id=done, item_id=done_item, client=FakeModel())

    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(tasks.investigate, "delay", lambda *args: sent.append(args))
    # Raised a moment ago, so dedup's own message still has its head start.
    assert await tasks._sweep(10) == {"enqueued": 0}

    async with sessions() as session:
        await session.execute(
            text("UPDATE review_queue_items SET created_at = now() - interval '10 minutes'")
        )
        await session.commit()
    assert await tasks._sweep(10) == {"enqueued": 1}
    assert sent == [(str(lost), str(lost_item))]


async def test_tenants_without_the_agent_never_crowd_out_one_that_has_it(
    sessions: async_sessionmaker[AsyncSession],
    tenants: tuple[uuid.UUID, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    agent_flags: FeatureFlags,
) -> None:
    has_it, without = tenants
    _, wanted, _ = await unclear_report(sessions, has_it)
    await unclear_report(sessions, without)
    async with sessions() as session:
        for tenant, minutes in ((has_it, 20), (without, 10)):
            await session.execute(
                text(
                    "UPDATE review_queue_items SET created_at = now() - make_interval(mins => :m) "
                    "WHERE tenant_id = :t"
                ),
                {"m": minutes, "t": tenant},
            )
        await session.commit()
    await agent_flags.set_override(service.FLAG, FlagOverride(tenants_on=frozenset({str(has_it)})))

    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(tasks.investigate, "delay", lambda *args: sent.append(args))
    # Room for one, and the newer item belongs to the tenant without the agent.
    assert await tasks._sweep(1) == {"enqueued": 1}
    assert sent == [(str(has_it), str(wanted))]


# -- the route ---------------------------------------------------------------


async def test_a_reviewer_reads_the_trace_and_another_tenant_cannot(
    sessions: async_sessionmaker[AsyncSession],
    tenants: tuple[uuid.UUID, uuid.UUID],
    app_settings: Settings,
    api_client: AsyncClient,
) -> None:
    ours, theirs = tenants
    _, item_id, neighbour = await unclear_report(sessions, ours)
    url = f"/api/v1/review/queue/{item_id}/investigation"
    head = await reviewer_headers(api_client, app_settings, ours)

    before = await api_client.get(url, headers=head)
    assert before.status_code == 200, before.text
    assert before.json()["status"] == "none"

    await service.investigate_item(tenant_id=ours, item_id=item_id, client=FakeModel())
    body = (await api_client.get(url, headers=head)).json()
    assert body["status"] == "recommended"
    assert body["recommendation"] == "same_problem"
    assert body["cluster_id"] == str(neighbour)
    assert body["reasons"] == ["very_close", "words_match"]
    assert [step["chosen_by"] for step in body["steps"]] == ["rule", "model"]

    other = await reviewer_headers(api_client, app_settings, theirs)
    assert (await api_client.get(url, headers=other)).status_code == 404
    assert (await api_client.get(url)).status_code == 401
