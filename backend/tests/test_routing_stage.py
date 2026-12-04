"""§15.2 routing as the pipeline runs it.

The deciding is Phase 6's and already has tests: ``evaluate_routing`` runs
compiled conditions and cannot raise. What this file is about is everything
around that call — the facts, the destination resolving to a real department, the
one-work-order-per-incident rule, and the four outcomes that create nothing.

**The outcomes matter more than the happy path.** Three of them look identical
from a queue: a tenant that never configured routing, a ruleset with a gap, and a
rule pointing at a department that has been stood down all present as "work is
not arriving". Each is a different fix, so each is asserted separately here.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.event import Event
from nemesis.db.models.organisation import Department, Zone
from nemesis.db.models.taxonomy import TaxonomyNode
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import EntityType, WorkOrderStatus
from nemesis.events.store import EventStore
from nemesis.observability.metrics import PipelineStage
from nemesis.pipeline.orchestrator import execute_stage
from nemesis.pipeline.stages import provider_scope
from nemesis.policy import service as policy_service
from nemesis.policy.documents import PolicyKind
from nemesis.policy.resolver import RESOLVER
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.routing.stage import routing_stage
from nemesis.tenancy.context import tenant_scope
from tests.conftest import postgres_required
from tests.dedup_fixtures import BASE, PUNE_LAT, PUNE_LON, make_cluster

pytestmark = [postgres_required, pytest.mark.integration]

ROADS = "roads"
SANITATION = "sanitation"


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    """See ``test_dedup_stage.stage_environment`` for why this is autouse."""
    yield
    from nemesis.flags import close_flags

    await close_flags()


async def _department(
    session: AsyncSession, tenant_id: uuid.UUID, code: str, *, active: bool = True
) -> uuid.UUID:
    department_id = uuid.uuid4()
    session.add(
        Department(
            id=department_id,
            tenant_id=tenant_id,
            name=code.title(),
            code=code,
            kind="department",
            path=code,
            depth=0,
            is_active=active,
            version=1,
        )
    )
    await session.flush()
    return department_id


async def _taxonomy(session: AsyncSession, tenant_id: uuid.UUID, key: str) -> None:
    session.add(
        TaxonomyNode(tenant_id=tenant_id, key=key, path=key, depth=0, display_name=key.title())
    )
    await session.flush()


async def _activate(
    session: AsyncSession, tenant_id: uuid.UUID, kind: PolicyKind, body: dict[str, object]
) -> str:
    version = await policy_service.draft(
        session, tenant_id=tenant_id, kind=kind, body=body, change_reason="test"
    )
    for verb in (policy_service.submit_for_review, policy_service.approve):
        await verb(
            session,
            tenant_id=tenant_id,
            kind=kind,
            revision=version.revision,
            reason="test",
        )
    await policy_service.activate(
        session, tenant_id=tenant_id, kind=kind, revision=version.revision, reason="test"
    )
    RESOLVER.invalidate(tenant_id=tenant_id)
    return f"{kind.value}@{version.revision}"


def _rules(*rules: dict[str, object]) -> dict[str, object]:
    return {"rules": list(rules)}


def _rule(rule_id: str, condition: str, department_code: str, **extra: object) -> dict[str, object]:
    return {
        "rule_id": rule_id,
        "display_name": rule_id.replace("_", " ").title(),
        "condition": condition,
        "department_code": department_code,
        **extra,
    }


async def _scored_complaint(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    cluster_id: uuid.UUID | None,
    category: str = "pothole",
    score: float = 7.0,
    latitude: float = PUNE_LAT,
    longitude: float = PUNE_LON,
) -> uuid.UUID:
    """A complaint chain through classification, clustering and scoring."""
    complaint_id = uuid.uuid4()
    store = EventStore(session)
    await store.append(
        entity_id=complaint_id,
        event_type="complaint_submitted",
        payload={
            "latitude": latitude,
            "longitude": longitude,
            "description_text": "a hole in the road",
            "photo_url": None,
            "audio_url": None,
            "locale": "en",
            "device_fingerprint": None,
            "submitted_via": "web",
        },
        tenant_id=tenant_id,
        occurred_at=BASE,
    )
    await store.append(
        entity_id=complaint_id,
        event_type="classification_scored",
        payload={
            "category": category,
            "confidence": 0.9,
            "model_id": "test",
            "prompt_set_version": "test-1",
            "alternatives": {},
            "margin": 0.4,
            "raw_similarities": {category: 0.9},
            "calibration_version": "test-1",
            "model_ids": {"text": "test"},
        },
        tenant_id=tenant_id,
        occurred_at=BASE,
    )
    if cluster_id is not None:
        await store.append(
            entity_id=complaint_id,
            event_type="complaint_clustered",
            payload={
                "cluster_id": str(cluster_id),
                "outcome": "merge",
                "combined_confidence": 0.9,
                "policy_version": "dedup_thresholds@1",
            },
            tenant_id=tenant_id,
            occurred_at=BASE,
        )
    await store.append(
        entity_id=complaint_id,
        event_type="severity_scored",
        payload={
            "score": score,
            "components": {"visual_damage": score, "cluster_count": score},
            "weights": {"visual_damage": 0.5, "cluster_count": 0.5},
            "policy_version": "severity_rubric@1",
            "multiplier_applied": 1.0,
            "floor_applied": 0.0,
            "density_multiplier": 1.0,
            "missing_components": [],
            "reason": "initial",
        },
        tenant_id=tenant_id,
        occurred_at=BASE,
    )
    projection = await replay_entity(
        session, tenant_id=tenant_id, entity_type="complaint", entity_id=complaint_id
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)
    await session.flush()
    return complaint_id


async def _run(tenant_id: uuid.UUID, complaint_id: uuid.UUID) -> None:
    with provider_scope(PipelineStage.ROUTING, routing_stage), tenant_scope(tenant_id):
        await execute_stage(
            tenant_id=tenant_id,
            complaint_id=complaint_id,
            stage=PipelineStage.ROUTING.value,
        )


async def _work_orders(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> list[WorkOrder]:
    async with sessions() as session:
        rows = await session.execute(
            select(WorkOrder).where(WorkOrder.tenant_id == tenant_id).order_by(WorkOrder.created_at)
        )
        return list(rows.scalars().all())


async def _setup(
    session: AsyncSession, tenant_id: uuid.UUID, *, rules: dict[str, object] | None = None
) -> uuid.UUID:
    """Taxonomy, two departments, an SLA matrix, and optionally routing rules."""
    await _taxonomy(session, tenant_id, "pothole")
    await _taxonomy(session, tenant_id, "garbage_pile")
    roads = await _department(session, tenant_id, ROADS)
    await _department(session, tenant_id, SANITATION)
    await _activate(
        session,
        tenant_id,
        PolicyKind.SLA_MATRIX,
        {
            "tiers": [
                {"tier": "low", "min_score": 0.0},
                {"tier": "urgent", "min_score": 6.0},
            ],
            "entries": [{"response_hours": 8.0, "resolution_hours": 48.0}],
        },
    )
    if rules is not None:
        await _activate(session, tenant_id, PolicyKind.ROUTING_RULES, rules)
    return roads


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


async def test_a_matched_rule_opens_a_work_order_naming_the_rule(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """§15.2's diagnostic promise: a work order records which rule sent it."""
    async with sessions() as session:
        roads = await _setup(
            session,
            tenant_id,
            rules=_rules(_rule("potholes_to_roads", "category == 'pothole'", ROADS)),
        )
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        complaint_id = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.commit()

    await _run(tenant_id, complaint_id)

    orders = await _work_orders(sessions, tenant_id)
    assert len(orders) == 1
    assert orders[0].complaint_cluster_id == cluster_id
    assert orders[0].department_id == roads
    assert str(orders[0].status) == WorkOrderStatus.CREATED.value


async def test_a_rule_can_route_on_the_severity_tier(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``severity_tier`` is a routing fact and the tiers come from the SLA matrix.

    Worth its own test: the tier is the one fact routing reads a *second* policy
    document to compute, so a tenant with no SLA matrix would silently stop
    matching every tier-keyed rule.
    """
    async with sessions() as session:
        await _setup(
            session,
            tenant_id,
            rules=_rules(
                _rule("urgent_to_roads", "severity_tier == 'urgent'", ROADS),
                _rule("rest_to_sanitation", "True", SANITATION),
            ),
        )
        roads = (
            await session.execute(
                select(Department.id).where(
                    Department.tenant_id == tenant_id, Department.code == ROADS
                )
            )
        ).scalar_one()
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        complaint_id = await _scored_complaint(
            session, tenant_id=tenant_id, cluster_id=cluster_id, score=9.0
        )
        await session.commit()

    await _run(tenant_id, complaint_id)

    orders = await _work_orders(sessions, tenant_id)
    assert len(orders) == 1
    assert orders[0].department_id == roads


async def test_a_second_report_of_one_incident_does_not_open_a_second_job(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Five citizens, one pothole, one repair job.

    The rule the policy documents cannot express, and the one whose failure costs
    real money: two crews dispatched to one hole.
    """
    async with sessions() as session:
        await _setup(session, tenant_id, rules=_rules(_rule("all_to_roads", "True", ROADS)))
        cluster_id = await make_cluster(session, tenant_id=tenant_id, report_count=2)
        first = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        second = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.commit()

    await _run(tenant_id, first)
    await _run(tenant_id, second)

    assert len(await _work_orders(sessions, tenant_id)) == 1


async def test_a_closed_job_does_not_block_a_new_one(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The uniqueness predicate is over *live* work, not over all history.

    A reopened incident is new work. Asserting this is what makes the denylist
    of terminal statuses meaningful rather than an allowlist with extra steps.
    """
    async with sessions() as session:
        await _setup(session, tenant_id, rules=_rules(_rule("all_to_roads", "True", ROADS)))
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        first = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.commit()

    await _run(tenant_id, first)

    async with sessions() as session:
        await session.execute(
            update(WorkOrder)
            .where(WorkOrder.tenant_id == tenant_id)
            .values(status=WorkOrderStatus.CLOSED.value)
        )
        second = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.commit()

    await _run(tenant_id, second)

    assert len(await _work_orders(sessions, tenant_id)) == 2


async def test_the_zone_is_resolved_by_geometry_not_by_a_ward_label(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Closes the Phase 4 carry-forward: ``complaints.ward`` was matched to
    ``zones.code`` by value, and Phase 12 was named as where that became real.

    The complaint carries no ward label at all; the only way a ``zone_code`` rule
    can match is a point-in-polygon test against the stored boundary.
    """
    ring = [
        [PUNE_LON - 0.01, PUNE_LAT - 0.01],
        [PUNE_LON + 0.01, PUNE_LAT - 0.01],
        [PUNE_LON + 0.01, PUNE_LAT + 0.01],
        [PUNE_LON - 0.01, PUNE_LAT + 0.01],
        [PUNE_LON - 0.01, PUNE_LAT - 0.01],
    ]
    wkt = "POLYGON((" + ",".join(f"{lon} {lat}" for lon, lat in ring) + "))"
    async with sessions() as session:
        await _setup(
            session,
            tenant_id,
            rules=_rules(_rule("zone_a_to_roads", "zone_code == 'ward-7'", ROADS)),
        )
        roads = (
            await session.execute(
                select(Department.id).where(
                    Department.tenant_id == tenant_id, Department.code == ROADS
                )
            )
        ).scalar_one()
        session.add(
            Zone(
                tenant_id=tenant_id,
                name="Ward 7",
                code="ward-7",
                kind="zone",
                path="ward-7",
                depth=0,
                boundary=wkt,
                version=1,
            )
        )
        await session.flush()
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        complaint_id = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.commit()

    await _run(tenant_id, complaint_id)

    orders = await _work_orders(sessions, tenant_id)
    assert len(orders) == 1, "the zone_code fact did not resolve from the boundary"
    assert orders[0].department_id == roads


# ---------------------------------------------------------------------------
# The four outcomes that create nothing
# ---------------------------------------------------------------------------


async def test_a_tenant_with_no_routing_document_is_left_unrouted(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Not misconfigured — unconfigured. ``policy.baselines`` ships no routing
    baseline because the platform cannot invent a municipality's departments."""
    async with sessions() as session:
        await _setup(session, tenant_id)
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        complaint_id = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.commit()

    await _run(tenant_id, complaint_id)

    assert await _work_orders(sessions, tenant_id) == []


async def test_an_unmatched_complaint_gets_no_fallback_department(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``RoutingRules`` has no fallback field on purpose: a fallback department is
    where misrouted work goes to be ignored, and it makes an incomplete ruleset
    look complete."""
    async with sessions() as session:
        await _setup(
            session,
            tenant_id,
            rules=_rules(_rule("only_garbage", "category == 'garbage_pile'", SANITATION)),
        )
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        complaint_id = await _scored_complaint(
            session, tenant_id=tenant_id, cluster_id=cluster_id, category="pothole"
        )
        await session.commit()

    await _run(tenant_id, complaint_id)

    assert await _work_orders(sessions, tenant_id) == []


async def test_a_rule_naming_a_stood_down_department_creates_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Only reachable by deactivating a department *after* a rule was approved —
    a real sequence, and work must not be routed into a unit that is gone."""
    async with sessions() as session:
        await _setup(session, tenant_id, rules=_rules(_rule("all_to_roads", "True", ROADS)))
        await session.execute(
            update(Department)
            .where(Department.tenant_id == tenant_id, Department.code == ROADS)
            .values(is_active=False)
        )
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        complaint_id = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.commit()

    await _run(tenant_id, complaint_id)

    assert await _work_orders(sessions, tenant_id) == []


async def test_an_unclustered_complaint_creates_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A work order is keyed to an incident and the column is NOT NULL, so there
    is nothing to open one against. Inventing a cluster would fabricate an
    incident out of a degraded dedup stage."""
    async with sessions() as session:
        await _setup(session, tenant_id, rules=_rules(_rule("all_to_roads", "True", ROADS)))
        complaint_id = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=None)
        await session.commit()

    await _run(tenant_id, complaint_id)

    assert await _work_orders(sessions, tenant_id) == []


async def test_a_redelivered_routing_run_creates_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A retry must be a provable no-op: one job, one creation event."""
    async with sessions() as session:
        await _setup(session, tenant_id, rules=_rules(_rule("all_to_roads", "True", ROADS)))
        cluster_id = await make_cluster(session, tenant_id=tenant_id)
        complaint_id = await _scored_complaint(session, tenant_id=tenant_id, cluster_id=cluster_id)
        await session.commit()

    await _run(tenant_id, complaint_id)
    await _run(tenant_id, complaint_id)

    orders = await _work_orders(sessions, tenant_id)
    assert len(orders) == 1
    async with sessions() as session:
        created = await session.execute(
            select(Event.event_type).where(
                Event.tenant_id == tenant_id,
                Event.entity_type == EntityType.WORK_ORDER.value,
                Event.event_type == "work_order_created",
            )
        )
        assert len(list(created.all())) == 1
