"""The severity stage as the pipeline runs it, and Phase 12's second gate clause.

``test_severity_score`` pins the arithmetic without a database. This file is
about the seam: that a score becomes an event and a projection in one
transaction, that a redelivered task is a provable no-op, that §12.5's re-score
is a *second* event rather than an edit of the first, and — the gate clause —
that **activating a new rubric never changes a score already recorded.**

That last one is the property event sourcing is supposed to buy and the one
nothing else in the suite would catch. A projector that re-derived severity from
today's rubric instead of from the event would pass every other test here and
silently rewrite history the first time an operator retuned a weight.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.event import Event
from nemesis.db.models.taxonomy import TaxonomyNode
from nemesis.domain.lifecycle import ComplaintStatus, EntityType
from nemesis.events.store import EventStore
from nemesis.observability.metrics import PipelineStage
from nemesis.pipeline.orchestrator import execute_stage
from nemesis.pipeline.stages import provider_scope
from nemesis.policy import service as policy_service
from nemesis.policy.documents import PolicyKind
from nemesis.policy.resolver import RESOLVER
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.severity.rescore import MIN_DENSITY_THRESHOLD
from nemesis.severity.rescore import sweep as rescore_sweep
from nemesis.severity.score import reproduce, reproduces
from nemesis.severity.stage import severity_scoring_stage
from nemesis.tenancy.context import tenant_scope
from tests.conftest import postgres_required
from tests.dedup_fixtures import BASE, PUNE_LAT, PUNE_LON, make_incident_chain

pytestmark = [postgres_required, pytest.mark.integration]


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    """Point the app's global engine at the test database. See
    ``test_dedup_stage.stage_environment`` for why this is autouse."""
    yield
    from nemesis.flags import close_flags

    await close_flags()


def _rubric_body(*, visual: float) -> dict[str, object]:
    """A two-component rubric whose weights sum to one.

    Deliberately not the baseline's four components: a test that retunes the
    baseline shape could pass by coincidence if a component were renamed, and
    the point here is that *a* rubric change does not touch *an* old score.
    """
    return {
        "components": [
            {
                "key": "visual_damage",
                "display_name": "Visual damage",
                "weight": visual,
                "description": "How severe the defect looks.",
            },
            {
                "key": "cluster_count",
                "display_name": "How many people reported it",
                "weight": round(1.0 - visual, 6),
                "description": "Independent reports of the same incident.",
            },
        ]
    }


async def _taxonomy(session: AsyncSession, tenant_id: uuid.UUID, key: str) -> None:
    session.add(
        TaxonomyNode(
            tenant_id=tenant_id,
            key=key,
            path=key,
            depth=0,
            display_name=key.title(),
        )
    )
    await session.flush()


async def _activate(session: AsyncSession, tenant_id: uuid.UUID, body: dict[str, object]) -> str:
    """Draft, submit, approve, activate — the whole walk, as an operator would."""
    version = await policy_service.draft(
        session,
        tenant_id=tenant_id,
        kind=PolicyKind.SEVERITY_RUBRIC,
        body=body,
        change_reason="test retune",
    )
    for verb in (policy_service.submit_for_review, policy_service.approve):
        await verb(
            session,
            tenant_id=tenant_id,
            kind=PolicyKind.SEVERITY_RUBRIC,
            revision=version.revision,
            reason="test retune",
        )
    await policy_service.activate(
        session,
        tenant_id=tenant_id,
        kind=PolicyKind.SEVERITY_RUBRIC,
        revision=version.revision,
        reason="test retune",
    )
    RESOLVER.invalidate(tenant_id=tenant_id)
    return f"{PolicyKind.SEVERITY_RUBRIC.value}@{version.revision}"


async def _submit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    confidence: float | None = 0.9,
    category: str = "pothole",
    cluster_id: uuid.UUID | None = None,
    report_count: int = 1,
    first_reported: datetime | None = None,
    last_reported: datetime | None = None,
) -> uuid.UUID:
    """A complaint chain through classification, projected, optionally clustered."""
    complaint_id = uuid.uuid4()
    store = EventStore(session)
    await store.append(
        entity_id=complaint_id,
        event_type="complaint_submitted",
        payload={
            "latitude": PUNE_LAT,
            "longitude": PUNE_LON,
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
    if confidence is not None:
        await store.append(
            entity_id=complaint_id,
            event_type="classification_scored",
            payload={
                "category": category,
                "confidence": confidence,
                "model_id": "test-text-encoder",
                "prompt_set_version": "test-1",
                "alternatives": {},
                "margin": 0.4,
                "raw_similarities": {category: confidence},
                "calibration_version": "test-calibration-1",
                "model_ids": {"text": "test-text-encoder"},
            },
            tenant_id=tenant_id,
            occurred_at=BASE,
        )

    if cluster_id is not None:
        # An incident with a real chain, because scoring appends to it
        # (ADR-0093) and the row is projected from it.
        await make_incident_chain(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            members=[complaint_id, *(uuid.uuid4() for _ in range(report_count - 1))],
            first_reported=first_reported or BASE,
            last_reported=last_reported or BASE,
        )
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

    projection = await replay_entity(
        session, tenant_id=tenant_id, entity_type="complaint", entity_id=complaint_id
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)
    await session.flush()
    return complaint_id


async def _run(tenant_id: uuid.UUID, complaint_id: uuid.UUID) -> None:
    with (
        provider_scope(PipelineStage.SEVERITY_SCORING, severity_scoring_stage),
        tenant_scope(tenant_id),
    ):
        await execute_stage(
            tenant_id=tenant_id,
            complaint_id=complaint_id,
            stage=PipelineStage.SEVERITY_SCORING.value,
        )


async def _complaint(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, complaint_id: uuid.UUID
) -> Complaint:
    async with sessions() as session:
        return (
            await session.execute(
                select(Complaint).where(
                    Complaint.tenant_id == tenant_id, Complaint.id == complaint_id
                )
            )
        ).scalar_one()


async def _events(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, complaint_id: uuid.UUID
) -> list[str]:
    async with sessions() as session:
        rows = await session.execute(
            select(Event.event_type)
            .where(
                Event.tenant_id == tenant_id,
                Event.entity_id == complaint_id,
                Event.entity_type == EntityType.COMPLAINT.value,
            )
            .order_by(Event.sequence)
        )
        return [str(row[0]) for row in rows.all()]


# ---------------------------------------------------------------------------
# The stage runs
# ---------------------------------------------------------------------------


async def test_a_scored_complaint_records_a_reproducible_breakdown(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The end-to-end form of gate clause 1: what lands in the column adds up."""
    async with sessions() as session:
        complaint_id = await _submit(session, tenant_id=tenant_id)
        await session.commit()

    await _run(tenant_id, complaint_id)

    row = await _complaint(sessions, tenant_id, complaint_id)
    assert row.severity_score is not None
    assert row.severity_policy_version
    breakdown = row.severity_breakdown
    assert isinstance(breakdown, dict)
    assert reproduces(breakdown), f"{breakdown} does not reproduce {row.severity_score}"
    assert reproduce(breakdown) == pytest.approx(row.severity_score)
    assert str(row.status) == ComplaintStatus.SCORED.value
    assert "severity_scored" in await _events(sessions, tenant_id, complaint_id)


async def test_the_breakdown_names_the_components_nothing_could_measure(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Two of §13.1's four need OSM, and this complaint is in an uncached square.

    **The assertion did not change when B-12.4 landed, and that is the point.**
    Before the enrichment existed, `road_class` and `poi_proximity` were absent
    on every score always; now they are absent because no tile covers this
    report — the test database has an empty cache, which is exactly the
    cold-start state of a new deployment. §24.2 requires that path to be real
    shipped behaviour rather than a branch nobody runs, and this is the test
    that keeps it so.

    The score is still published, and the breakdown has to say which half of it
    was defaulted, because a defaulted 5.0 and a measured 5.0 are the same
    float. `tests/test_osm_enrichment.py` covers the measured side.
    """
    async with sessions() as session:
        complaint_id = await _submit(session, tenant_id=tenant_id)
        await session.commit()

    await _run(tenant_id, complaint_id)

    breakdown = (await _complaint(sessions, tenant_id, complaint_id)).severity_breakdown
    assert isinstance(breakdown, dict)
    assert set(breakdown["missing_components"]) == {"road_class", "poi_proximity"}


async def test_an_unclassified_complaint_still_scores_and_says_so(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A report with no classification confidence has no visual measurement.

    It must not score as zero — zero is the *least severe* reading on a 0-10
    scale, and a report nobody could classify is not thereby a mild one.
    """
    async with sessions() as session:
        complaint_id = await _submit(session, tenant_id=tenant_id, confidence=None)
        await session.commit()

    await _run(tenant_id, complaint_id)

    breakdown = (await _complaint(sessions, tenant_id, complaint_id)).severity_breakdown
    assert isinstance(breakdown, dict)
    assert "visual_damage" in breakdown["missing_components"]
    assert breakdown["components"]["visual_damage"] > 0.0


async def test_a_redelivered_stage_emits_nothing(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A retry must be a provable no-op, not a second identical score."""
    async with sessions() as session:
        complaint_id = await _submit(session, tenant_id=tenant_id)
        await session.commit()

    await _run(tenant_id, complaint_id)
    first = await _events(sessions, tenant_id, complaint_id)
    await _run(tenant_id, complaint_id)

    assert await _events(sessions, tenant_id, complaint_id) == first


# ---------------------------------------------------------------------------
# Gate clause 2 — a policy change never mutates a recorded score
# ---------------------------------------------------------------------------


async def test_activating_a_new_rubric_does_not_change_an_existing_score(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**Phase 12 gate clause 2.**

    Score a complaint, retune the rubric through the whole approval lifecycle,
    then re-read and *replay* the complaint. Both must still show the original
    score, the original breakdown and the original policy version — the second
    is what catches a projector that re-derives severity from today's document
    rather than from the event that recorded it.
    """
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        before_stamp = await _activate(session, tenant_id, _rubric_body(visual=0.9))
        complaint_id = await _submit(session, tenant_id=tenant_id)
        await session.commit()

    await _run(tenant_id, complaint_id)
    scored = await _complaint(sessions, tenant_id, complaint_id)
    original_score = scored.severity_score
    original_breakdown = dict(scored.severity_breakdown or {})
    assert scored.severity_policy_version == before_stamp

    async with sessions() as session:
        after_stamp = await _activate(session, tenant_id, _rubric_body(visual=0.1))
        await session.commit()
    assert after_stamp != before_stamp

    # The projection is untouched...
    again = await _complaint(sessions, tenant_id, complaint_id)
    assert again.severity_score == original_score
    assert again.severity_breakdown == original_breakdown
    assert again.severity_policy_version == before_stamp

    # ...and so is the state a full replay derives, which is the stronger claim:
    # the score lives in the log, not in a column somebody could refresh.
    async with sessions() as session:
        # `tenant_scope` is a *sync* context manager, so it cannot share the
        # `async with` above.
        with tenant_scope(tenant_id):
            replayed = await replay_entity(
                session, tenant_id=tenant_id, entity_type="complaint", entity_id=complaint_id
            )
    assert replayed.state["severity_score"] == original_score
    assert replayed.state["severity_policy_version"] == before_stamp
    assert reproduces(replayed.state["severity_breakdown"])


async def test_a_retune_changes_the_next_complaint_and_only_the_next(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The other half of clause 2, which an immutability test alone would pass
    trivially if scoring had simply stopped working.

    A rubric that weights visual damage at 0.9 and one that weights it at 0.1
    must score the *same measurements* differently — otherwise the first test
    above proves only that nothing changes ever.
    """
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        await _activate(session, tenant_id, _rubric_body(visual=0.9))
        first_id = await _submit(session, tenant_id=tenant_id, confidence=1.0)
        await session.commit()
    await _run(tenant_id, first_id)

    async with sessions() as session:
        await _activate(session, tenant_id, _rubric_body(visual=0.1))
        second_id = await _submit(session, tenant_id=tenant_id, confidence=1.0)
        await session.commit()
    await _run(tenant_id, second_id)

    first = await _complaint(sessions, tenant_id, first_id)
    second = await _complaint(sessions, tenant_id, second_id)

    assert first.severity_score != second.severity_score
    assert first.severity_policy_version != second.severity_policy_version


# ---------------------------------------------------------------------------
# §12.5 — the re-score is a rule, and it is a second event
# ---------------------------------------------------------------------------


async def test_a_complaint_entering_a_dense_cluster_is_escalated_by_the_rule(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """§12.5's rule, firing at scoring time.

    A report that lands in a cluster already holding five reports inside the
    window is escalated on its *first* score — the defect is densely reported
    whether or not this particular report is what crossed the threshold. The
    event therefore carries ``density_multiplier`` above one with
    ``reason="initial"``, and the two fields mean different things: one says the
    rule applied, the other says why the scoring ran.
    """
    cluster_id = uuid.uuid4()
    body = _rubric_body(visual=0.5)
    body["cluster_density"] = {
        "report_count_threshold": 3,
        "window_hours": 6,
        "multiplier": 1.5,
        "enabled": True,
    }
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        await _activate(session, tenant_id, body)
        dense = await _submit(
            session,
            tenant_id=tenant_id,
            confidence=0.4,
            cluster_id=cluster_id,
            report_count=5,
            first_reported=BASE,
            last_reported=BASE + timedelta(hours=2),
        )
        await session.commit()

    await _run(tenant_id, dense)

    row = await _complaint(sessions, tenant_id, dense)
    breakdown = row.severity_breakdown
    assert isinstance(breakdown, dict)
    assert breakdown["density_multiplier"] == pytest.approx(1.5)
    assert breakdown["reason"] == "initial"
    assert reproduces(breakdown)


async def test_a_slow_cluster_is_not_escalated(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Five reports over three weeks is a trickle, not density.

    Same report count, same rule, same rubric — only the span differs, and it is
    the span that decides. Paired with the test above this is the whole rule.
    """
    cluster_id = uuid.uuid4()
    body = _rubric_body(visual=0.5)
    body["cluster_density"] = {
        "report_count_threshold": 3,
        "window_hours": 6,
        "multiplier": 1.5,
        "enabled": True,
    }
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        await _activate(session, tenant_id, body)
        slow = await _submit(
            session,
            tenant_id=tenant_id,
            confidence=0.4,
            cluster_id=cluster_id,
            report_count=5,
            first_reported=BASE,
            last_reported=BASE + timedelta(days=21),
        )
        await session.commit()

    await _run(tenant_id, slow)

    breakdown = (await _complaint(sessions, tenant_id, slow)).severity_breakdown
    assert isinstance(breakdown, dict)
    assert breakdown["density_multiplier"] == pytest.approx(1.0)
    assert reproduces(breakdown)


async def test_the_stage_itself_still_cannot_rescore_on_a_second_run(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The orchestrator's rule, pinned — not a gap any more.

    §12.5's re-score used to be impossible for want of a trigger, and this test
    recorded that. The trigger now exists (`severity.rescore`, B-12.10), so what
    is left to assert here is the *constraint it was built around*: the
    orchestrator keys idempotency on ``pipeline:{stage}:{complaint_id}``, so
    running the severity stage twice is still a provable no-op. That is why the
    re-score is a sweep with its own key rather than a second stage run, and if
    this assertion ever starts failing the sweep's design needs revisiting.
    """
    cluster_id = uuid.uuid4()
    body = _rubric_body(visual=0.5)
    body["cluster_density"] = {
        "report_count_threshold": 3,
        "window_hours": 6,
        "multiplier": 1.5,
        "enabled": True,
    }
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        await _activate(session, tenant_id, body)
        complaint_id = await _submit(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            report_count=1,
            first_reported=BASE,
            last_reported=BASE,
        )
        await session.commit()

    await _run(tenant_id, complaint_id)
    first = await _events(sessions, tenant_id, complaint_id)

    # The cluster becomes dense after the fact, exactly as §12.5 describes.
    async with sessions() as session:
        await session.execute(
            update(ComplaintCluster)
            .where(ComplaintCluster.tenant_id == tenant_id, ComplaintCluster.id == cluster_id)
            .values(report_count=9, last_reported=BASE + timedelta(hours=1))
        )
        await session.commit()

    await _run(tenant_id, complaint_id)

    assert await _events(sessions, tenant_id, complaint_id) == first, (
        "the severity stage appended a second score; the orchestrator's "
        "idempotency rule is what severity.rescore exists to work around"
    )


async def test_the_rescore_sweep_escalates_a_cluster_that_turned_dense(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**B-12.10.** The case the stage cannot reach, reached by the sweep.

    A complaint is scored while its cluster holds one report. Four more arrive.
    §12.5 says that report should now be escalated, and this is the trigger that
    does it — a second ``severity_scored`` on the same chain, carrying
    ``reason="cluster_density"``, appended by a key of the sweep's own.
    """
    cluster_id = uuid.uuid4()
    body = _rubric_body(visual=0.5)
    body["cluster_density"] = {
        "report_count_threshold": 3,
        "window_hours": 6,
        "multiplier": 1.5,
        "enabled": True,
    }
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        await _activate(session, tenant_id, body)
        complaint_id = await _submit(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            report_count=1,
            first_reported=BASE,
            last_reported=BASE,
        )
        await session.commit()

    await _run(tenant_id, complaint_id)
    initial = await _complaint(sessions, tenant_id, complaint_id)
    assert (initial.severity_breakdown or {})["density_multiplier"] == pytest.approx(1.0)

    async with sessions() as session:
        await session.execute(
            update(ComplaintCluster)
            .where(ComplaintCluster.tenant_id == tenant_id, ComplaintCluster.id == cluster_id)
            .values(report_count=5, last_reported=BASE + timedelta(hours=2))
        )
        await session.commit()

    async with sessions() as session:
        result = await rescore_sweep(session, now=BASE + timedelta(hours=3))
        await session.commit()

    assert len(result.rescored) == 1
    moved = result.rescored[0]
    assert moved.complaint_id == complaint_id
    assert moved.after > moved.before

    after = await _complaint(sessions, tenant_id, complaint_id)
    breakdown = after.severity_breakdown
    assert isinstance(breakdown, dict)
    assert breakdown["reason"] == "cluster_density"
    assert breakdown["density_multiplier"] == pytest.approx(1.5)
    assert reproduces(breakdown)
    # The incident follows its report (ADR-0093), in the same transaction.
    async with sessions() as session:
        incident = (
            await session.execute(
                select(ComplaintCluster.current_severity).where(
                    ComplaintCluster.tenant_id == tenant_id, ComplaintCluster.id == cluster_id
                )
            )
        ).scalar_one()
    assert incident == moved.after
    # Append-only: two scores on the chain, not one edited one.
    assert (await _events(sessions, tenant_id, complaint_id)).count("severity_scored") == 2


async def test_the_rescore_sweep_escalates_each_complaint_once(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """One density re-score per complaint, ever.

    The multiplier is a step rather than a function of the count, so crossing the
    threshold again at six reports changes nothing about the score — and a key
    carrying the count would append a stream of identical events as the cluster
    grew. The idempotency key is the guard, so this holds even though the cluster
    keeps growing between sweeps.
    """
    cluster_id = uuid.uuid4()
    body = _rubric_body(visual=0.5)
    body["cluster_density"] = {
        "report_count_threshold": 3,
        "window_hours": 6,
        "multiplier": 1.5,
        "enabled": True,
    }
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        await _activate(session, tenant_id, body)
        complaint_id = await _submit(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            report_count=5,
            first_reported=BASE,
            last_reported=BASE + timedelta(hours=1),
        )
        await session.commit()

    # Scored while already dense, so the initial score carries the multiplier.
    await _run(tenant_id, complaint_id)

    async with sessions() as session:
        first = await rescore_sweep(session, now=BASE + timedelta(hours=2))
        await session.commit()
    async with sessions() as session:
        await session.execute(
            update(ComplaintCluster)
            .where(ComplaintCluster.tenant_id == tenant_id, ComplaintCluster.id == cluster_id)
            .values(report_count=9)
        )
        await session.commit()
    async with sessions() as session:
        second = await rescore_sweep(session, now=BASE + timedelta(hours=3))
        await session.commit()

    assert first.rescored == ()
    assert second.rescored == ()
    assert (await _events(sessions, tenant_id, complaint_id)).count("severity_scored") == 1


async def test_the_rescore_sweep_skips_a_tenant_with_the_rule_switched_off(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Off by default, because the rule changes scores already shown to citizens.

    Counted as skipped rather than silently passed over, so a sweep that does
    nothing can be told apart from a sweep that found nothing.
    """
    cluster_id = uuid.uuid4()
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        # No `cluster_density` key at all: the document default is disabled.
        await _activate(session, tenant_id, _rubric_body(visual=0.5))
        complaint_id = await _submit(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            report_count=9,
            first_reported=BASE,
            last_reported=BASE + timedelta(hours=1),
        )
        await session.commit()

    await _run(tenant_id, complaint_id)

    async with sessions() as session:
        result = await rescore_sweep(session, now=BASE + timedelta(hours=2))
        await session.commit()

    assert result.rescored == ()
    assert result.tenants_skipped >= 1


async def test_the_rescore_sweep_does_not_escalate_a_slow_trickle(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The count crossed but the window did not.

    Five reports over three weeks is a trickle, and the sweep's candidate query
    filters on count alone — so this is the case where the scoring rule, not the
    query, has to decline. Without it the sweep would escalate every large
    cluster regardless of §12.5's window.
    """
    cluster_id = uuid.uuid4()
    body = _rubric_body(visual=0.5)
    body["cluster_density"] = {
        "report_count_threshold": 3,
        "window_hours": 6,
        "multiplier": 1.5,
        "enabled": True,
    }
    async with sessions() as session:
        await _taxonomy(session, tenant_id, "pothole")
        await _activate(session, tenant_id, body)
        complaint_id = await _submit(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            report_count=1,
            first_reported=BASE,
            last_reported=BASE,
        )
        await session.commit()

    await _run(tenant_id, complaint_id)

    async with sessions() as session:
        await session.execute(
            update(ComplaintCluster)
            .where(ComplaintCluster.tenant_id == tenant_id, ComplaintCluster.id == cluster_id)
            .values(report_count=5, last_reported=BASE + timedelta(days=21))
        )
        await session.commit()

    async with sessions() as session:
        result = await rescore_sweep(session, now=BASE + timedelta(days=22))
        await session.commit()

    assert result.considered >= 1, "the candidate query should have offered this complaint"
    assert result.rescored == (), "the window rule should have declined it"


async def test_the_rescore_sweep_refuses_a_naive_clock(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    async with sessions() as session:
        with pytest.raises(ValueError, match="timezone-aware"):
            await rescore_sweep(session, now=datetime(2026, 5, 4, 9, 0))  # noqa: DTZ001


def test_the_density_threshold_floor_matches_the_policy_model() -> None:
    """The sweep excludes tenants below this floor before resolving any policy.

    It is written down rather than introspected off the Pydantic constraint, so
    this is the assertion that keeps the two honest: if ``ClusterDensityRule``
    ever permits a threshold of one, the floor is wrong and the sweep would skip
    tenants that could legitimately fire the rule.
    """
    from nemesis.policy.documents import ClusterDensityRule

    with pytest.raises(ValidationError):
        ClusterDensityRule(report_count_threshold=MIN_DENSITY_THRESHOLD - 1)
    assert ClusterDensityRule(report_count_threshold=MIN_DENSITY_THRESHOLD)
