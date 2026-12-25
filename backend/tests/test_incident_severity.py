"""An incident's severity follows its reports' scores (ADR-0093).

Nothing used to set ``complaint_clusters.current_severity``, so every job on the
board read as unscored and the severity sort did nothing. The queue's own tests
passed throughout, because their fixture writes the column by hand. These go
through the scoring stage and the event log instead.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.event import Event
from nemesis.db.models.work_order import WorkOrder
from nemesis.dedup.merge import revert
from nemesis.domain.lifecycle import EntityType
from nemesis.events.store import EventStore
from nemesis.observability.metrics import PipelineStage
from nemesis.pipeline.orchestrator import execute_stage
from nemesis.pipeline.stages import provider_scope
from nemesis.projections import ProjectionEvent, project
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import rebuild_tenant, write_projection
from nemesis.severity.incident import reconcile
from nemesis.severity.stage import severity_scoring_stage
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import queue
from tests.conftest import postgres_required
from tests.dedup_fixtures import (
    BASE,
    PUNE_LAT,
    PUNE_LON,
    make_cluster,
    make_incident_chain,
    make_member,
)

pytestmark = [postgres_required, pytest.mark.integration]

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> Sessions:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    """Point the app's global engine at the test database."""
    yield
    from nemesis.flags import close_flags

    await close_flags()


async def _project(
    session: AsyncSession, tenant_id: uuid.UUID, kind: EntityType, entity_id: uuid.UUID
) -> None:
    result = await replay_entity(
        session, tenant_id=tenant_id, entity_type=kind.value, entity_id=entity_id
    )
    await write_projection(session, tenant_id=tenant_id, result=result)


async def _incident(
    sessions: Sessions, tenant_id: uuid.UUID, *confidences: float
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """An incident with one classified, unscored report per confidence, and a job."""
    cluster_id, order_id = uuid.uuid4(), uuid.uuid4()
    reports = [uuid.uuid4() for _ in confidences]
    async with sessions() as session:
        store = EventStore(session)
        await make_incident_chain(
            session, tenant_id=tenant_id, cluster_id=cluster_id, members=reports
        )
        for report, confidence in zip(reports, confidences, strict=True):
            for event_type, payload in (
                (
                    "complaint_submitted",
                    {"latitude": PUNE_LAT, "longitude": PUNE_LON, "description_text": "a hole"},
                ),
                (
                    "classification_scored",
                    {
                        "category": "pothole",
                        "confidence": confidence,
                        "model_id": "test-text-encoder",
                        "prompt_set_version": "test-1",
                        "alternatives": {},
                        "margin": 0.4,
                        "raw_similarities": {"pothole": confidence},
                        "calibration_version": "test-calibration-1",
                        "model_ids": {"text": "test-text-encoder"},
                    },
                ),
                (
                    "complaint_clustered",
                    {
                        "cluster_id": str(cluster_id),
                        "outcome": "merge",
                        "combined_confidence": 0.9,
                        "policy_version": "dedup_thresholds@1",
                    },
                ),
            ):
                await store.append(
                    entity_id=report,
                    event_type=event_type,
                    payload=payload,
                    tenant_id=tenant_id,
                    occurred_at=BASE,
                )
            await _project(session, tenant_id, EntityType.COMPLAINT, report)
        await store.append(
            entity_id=order_id,
            event_type="work_order_created",
            payload={"cluster_id": str(cluster_id), "routing_rule_id": "test_rule"},
            tenant_id=tenant_id,
            occurred_at=BASE,
        )
        await _project(session, tenant_id, EntityType.WORK_ORDER, order_id)
        await session.commit()
    return cluster_id, reports


async def _score(tenant_id: uuid.UUID, *reports: uuid.UUID) -> None:
    for report in reports:
        with (
            provider_scope(PipelineStage.SEVERITY_SCORING, severity_scoring_stage),
            tenant_scope(tenant_id),
        ):
            await execute_stage(
                tenant_id=tenant_id,
                complaint_id=report,
                stage=PipelineStage.SEVERITY_SCORING.value,
            )


async def _score_the_old_way(
    sessions: Sessions, tenant_id: uuid.UUID, report: uuid.UUID, score: float
) -> None:
    """A score on the report's chain only, as every release before ADR-0093 left it."""
    async with sessions() as session:
        await EventStore(session).append(
            entity_id=report,
            event_type="severity_scored",
            payload={
                "score": score,
                "components": {"visual_damage": score},
                "weights": {"visual_damage": 1.0},
                "policy_version": "severity_rubric@1",
            },
            tenant_id=tenant_id,
            occurred_at=BASE,
        )
        await _project(session, tenant_id, EntityType.COMPLAINT, report)
        await session.commit()


async def _scores(sessions: Sessions, tenant_id: uuid.UUID) -> dict[uuid.UUID, float | None]:
    async with sessions() as session:
        rows = await session.execute(
            select(Complaint.id, Complaint.severity_score).where(Complaint.tenant_id == tenant_id)
        )
        return {row[0]: row[1] for row in rows}


async def _severities(sessions: Sessions, tenant_id: uuid.UUID) -> dict[uuid.UUID, float | None]:
    async with sessions() as session:
        rows = await session.execute(
            select(ComplaintCluster.id, ComplaintCluster.current_severity).where(
                ComplaintCluster.tenant_id == tenant_id
            )
        )
        return {row[0]: row[1] for row in rows}


async def _chain(sessions: Sessions, tenant_id: uuid.UUID, entity_id: uuid.UUID) -> list[str]:
    async with sessions() as session:
        rows = await session.execute(
            select(Event.event_type)
            .where(Event.tenant_id == tenant_id, Event.entity_id == entity_id)
            .order_by(Event.sequence)
        )
        return list(rows.scalars())


async def _reconcile(sessions: Sessions) -> tuple[int, int]:
    async with sessions() as session:
        result = await reconcile(session, now=BASE + timedelta(hours=1))
        await session.commit()
    return result.considered, result.recorded


async def _rebuild_from_nothing(sessions: Sessions, tenant_id: uuid.UUID) -> None:
    async with sessions() as session:
        with tenant_scope(tenant_id):
            for model in (WorkOrder, Complaint, ComplaintCluster):
                await session.execute(delete(model).where(model.tenant_id == tenant_id))
            # Clusters first: a report's row has a foreign key to its incident.
            clusters = await session.execute(
                select(Event.entity_id)
                .where(
                    Event.tenant_id == tenant_id,
                    Event.entity_type == EntityType.COMPLAINT_CLUSTER.value,
                )
                .distinct()
            )
            for cluster_id in clusters.scalars().all():
                await _project(session, tenant_id, EntityType.COMPLAINT_CLUSTER, cluster_id)
            await rebuild_tenant(session, tenant_id=tenant_id)
        await session.commit()


async def test_a_scored_reports_job_shows_its_severity_and_sorts_by_it(
    sessions: Sessions, tenant_id: uuid.UUID
) -> None:
    mild, (mild_report,) = await _incident(sessions, tenant_id, 0.2)
    severe, (severe_report,) = await _incident(sessions, tenant_id, 0.95)
    unscored, _ = await _incident(sessions, tenant_id, 0.5)
    await _score(tenant_id, mild_report, severe_report)

    async with sessions() as session:
        rows, _total = await queue.list_queue(
            session, tenant_id=tenant_id, sort=queue.SORT_SEVERITY
        )

    scores = await _scores(sessions, tenant_id)
    assert [(row.cluster_id, row.severity) for row in rows] == [
        (severe, scores[severe_report]),
        (mild, scores[mild_report]),
        (unscored, None),
    ]
    assert scores[severe_report] != scores[mild_report]


@pytest.mark.parametrize("confidences", [(0.95, 0.2), (0.2, 0.95)])
async def test_an_incident_is_as_severe_as_its_worst_report_in_either_order(
    sessions: Sessions, tenant_id: uuid.UUID, confidences: tuple[float, float]
) -> None:
    cluster_id, reports = await _incident(sessions, tenant_id, *confidences)
    await _score(tenant_id, *reports)

    scores = [score for score in (await _scores(sessions, tenant_id)).values() if score is not None]
    assert len(set(scores)) == 2
    assert (await _severities(sessions, tenant_id))[cluster_id] == max(scores)


async def test_a_redelivered_scoring_leaves_the_incidents_chain_alone(
    sessions: Sessions, tenant_id: uuid.UUID
) -> None:
    cluster_id, (report,) = await _incident(sessions, tenant_id, 0.9)
    await _score(tenant_id, report)
    before = await _chain(sessions, tenant_id, cluster_id)
    await _score(tenant_id, report)

    assert before == ["cluster_created", "cluster_severity_recorded"]
    assert await _chain(sessions, tenant_id, cluster_id) == before


async def test_a_rebuild_from_the_log_gives_the_same_severity(
    sessions: Sessions, tenant_id: uuid.UUID
) -> None:
    cluster_id, reports = await _incident(sessions, tenant_id, 0.95, 0.2)
    await _score(tenant_id, *reports)
    before = await _severities(sessions, tenant_id)
    assert before[cluster_id] is not None

    await _rebuild_from_nothing(sessions, tenant_id)

    assert await _severities(sessions, tenant_id) == before


async def test_undoing_a_merge_gives_each_incident_its_own_reports_severity(
    sessions: Sessions, tenant_id: uuid.UUID
) -> None:
    cluster_id, (mild, severe) = await _incident(sessions, tenant_id, 0.2, 0.95)
    await _score(tenant_id, mild, severe)
    replacement = uuid.uuid4()

    async with sessions() as session:
        emitted = await revert(
            session,
            tenant_id=tenant_id,
            complaint_id=severe,
            reason="two different potholes",
            reverted_by=None,
            new_cluster_id=replacement,
        )
        for event in emitted:
            await EventStore(session).append(
                entity_id=event.entity_id,
                event_type=event.event_type,
                payload=dict(event.payload),
                tenant_id=tenant_id,
            )
            await _project(session, tenant_id, event.entity_type, event.entity_id)
        await session.commit()

    scores = await _scores(sessions, tenant_id)
    assert await _severities(sessions, tenant_id) == {
        cluster_id: scores[mild],
        replacement: scores[severe],
    }


async def test_incidents_scored_before_the_event_existed_are_repaired_once(
    sessions: Sessions, tenant_id: uuid.UUID
) -> None:
    cluster_id, (mild, severe) = await _incident(sessions, tenant_id, 0.5, 0.5)
    await _score_the_old_way(sessions, tenant_id, mild, 3.25)
    await _score_the_old_way(sessions, tenant_id, severe, 8.1)
    assert (await _severities(sessions, tenant_id))[cluster_id] is None

    assert await _reconcile(sessions) == (2, 2)
    assert (await _severities(sessions, tenant_id))[cluster_id] == 8.1
    assert await _reconcile(sessions) == (0, 0)

    # Repaired in the log and not only in the row.
    await _rebuild_from_nothing(sessions, tenant_id)
    assert (await _severities(sessions, tenant_id))[cluster_id] == 8.1


async def test_the_repair_skips_an_incident_that_has_no_chain(
    sessions: Sessions, tenant_id: uuid.UUID
) -> None:
    """Sandbox tenants hold rows with no events. One must not stop the sweep."""
    async with sessions() as session:
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        report = await make_member(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.execute(
            update(Complaint)
            .where(Complaint.tenant_id == tenant_id, Complaint.id == report)
            .values(severity_score=7.0, severity_policy_version="severity_rubric@1")
        )
        await session.commit()

    assert await _reconcile(sessions) == (0, 0)
    assert await _chain(sessions, tenant_id, cluster_id) == []


def test_a_score_from_a_report_that_is_not_a_member_is_ignored() -> None:
    member, stranger = str(uuid.uuid4()), str(uuid.uuid4())
    recorded = {"policy_version": "severity_rubric@1"}
    payloads = [
        ("cluster_created", {"seed_complaint_id": member, "latitude": 1.0, "longitude": 2.0}),
        ("cluster_severity_recorded", {"complaint_id": member, "score": 4.0, **recorded}),
        ("cluster_severity_recorded", {"complaint_id": stranger, "score": 9.0, **recorded}),
    ]
    state = project(
        EntityType.COMPLAINT_CLUSTER.value,
        [
            ProjectionEvent(
                event_type=event_type,
                version=1,
                sequence=sequence,
                occurred_at="2026-05-01T09:00:00.000000Z",
                payload=payload,
            )
            for sequence, (event_type, payload) in enumerate(payloads, start=1)
        ],
    )
    assert state["current_severity"] == 4.0
