"""The wiring and the degraded branches Phase 12 ships but the happy path misses.

Two kinds of thing live here, and both are claims worth asserting rather than
coverage filler.

**Registration is a claim that this process will execute a stage.** Both
`severity_scoring` and `routing` are declared in `pipeline.stages` with
`HALTED_FOR_REVIEW` as their degradation, so a build whose worker never bound a
provider halts every complaint before it is scored or routed — correct behaviour,
and silent. The only thing standing between that and a working pipeline is a
function call in `celery_app`, so the functions get tested and the beat schedule
gets checked against the task registry.

**The degraded branches are the ones that matter in an outage**, and the happy
path never reaches them: a complaint nobody classified, a cluster row that has
gone, a calendar an SLA entry names and that no longer exists. Each has a
deliberate behaviour and a reason, and each is cheap to get wrong in a way no
other test would catch.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from nemesis.config import OsmSettings
from nemesis.observability.metrics import PipelineStage
from nemesis.pipeline.stages import registered_stages
from nemesis.policy.documents import SeverityTier, SlaEntry, SlaMatrix
from nemesis.routing.facts import gather
from nemesis.routing.providers import register_routing_stages
from nemesis.severity.measure import Measurements, measure
from nemesis.severity.providers import register_severity_stages
from nemesis.sla.compute import plan
from tests.conftest import postgres_required
from tests.dedup_fixtures import BASE

BASE_UTC = BASE


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_registering_the_severity_provider_binds_the_declared_stage() -> None:
    register_severity_stages()

    assert PipelineStage.SEVERITY_SCORING.value in registered_stages()


def test_registering_the_routing_provider_binds_the_declared_stage() -> None:
    register_routing_stages()

    assert PipelineStage.ROUTING.value in registered_stages()


def test_registering_twice_is_a_no_op() -> None:
    """Celery's process-init signal can fire more than once in a child that
    reconnects, and a hard failure there would take a worker down for a reason
    unrelated to any complaint."""
    register_severity_stages()
    register_routing_stages()
    first = registered_stages()

    register_severity_stages()
    register_routing_stages()

    assert registered_stages() == first


def test_the_sla_sweep_is_both_registered_and_scheduled() -> None:
    """The pair that `TASK_MODULES` exists to keep together.

    A beat entry naming a task whose module is never imported registers nothing
    and says nothing — `celery inspect registered` reports "empty" and no error
    appears anywhere. That is the failure mode the explicit module list was
    written about, and this is the assertion that would catch it recurring.
    """
    import nemesis.sla.tasks  # noqa: F401  (importing is what registers it)
    from nemesis.worker.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["sweep-sla-escalations"]

    assert entry["task"] in celery_app.tasks
    assert entry["task"] == "nemesis.sla.sweep_escalations"
    # The gate clause is "within one sweep interval", so the interval is part of
    # the promise rather than a tuning knob.
    assert entry["schedule"] == 60.0


def test_the_incident_severity_reconcile_is_both_registered_and_scheduled() -> None:
    """Without it, incidents scored before ADR-0093 read as unscored forever."""
    import nemesis.severity.tasks  # noqa: F401  (importing is what registers it)
    from nemesis.worker.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["reconcile-incident-severity"]

    assert entry["task"] in celery_app.tasks
    assert entry["task"] == "nemesis.severity.reconcile_incidents"


def test_the_osm_warmer_is_both_registered_and_scheduled() -> None:
    """B-12.4's half of the same pair, and the reason it needs its own assertion.

    The warmer is the only thing that ever fills the OSM cache. If its beat entry
    names a task whose module is not imported, nothing registers, nothing errors,
    and the symptom is two §13.1 components that stay absent forever — which is
    indistinguishable from the documented cold-start state. That is precisely the
    failure a backlog row would be closed against while being untrue.
    """
    import nemesis.enrichment.tasks  # noqa: F401  (importing is what registers it)
    from nemesis.worker.celery_app import QUEUE_IO, celery_app

    entry = celery_app.conf.beat_schedule["warm-osm-cache"]

    assert entry["task"] in celery_app.tasks
    assert entry["task"] == "nemesis.enrichment.warm_osm_cache"
    # Not on the ML queue: one outbound HTTP request must never sit behind a
    # worker a citizen's classification is waiting for.
    assert entry["options"]["queue"] == QUEUE_IO


def test_the_sweep_task_returns_a_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Beat task is a clock and a session and nothing else.

    Asserted against a stubbed sweep so this stays a test of the *binding* —
    that the task passes a timezone-aware clock and shapes a result — rather than
    a second, slower copy of `test_sla.py`.
    """
    import nemesis.sla.tasks as tasks_module
    from nemesis.sla.sweep import SweepResult

    seen: dict[str, object] = {}

    async def _fake_sweep(session: object, *, now: datetime, limit: int) -> SweepResult:
        seen["now"] = now
        seen["limit"] = limit
        return SweepResult(scanned=3, escalated=())

    class _Scope:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_: object) -> bool:
            return False

    monkeypatch.setattr(tasks_module, "sweep", _fake_sweep)
    monkeypatch.setattr(tasks_module, "session_scope", lambda: _Scope())

    result = tasks_module.sweep_sla_escalations(limit=7)

    assert result["scanned"] == 3
    assert seen["limit"] == 7
    assert isinstance(seen["now"], datetime)
    assert seen["now"].tzinfo is not None, "the sweep refuses a naive clock"


def test_the_warmer_task_returns_a_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same binding test for B-12.4's warmer, and for the same reason.

    ``test_osm_warm.py`` exercises the sweep itself exhaustively against a real
    database; this is only the Beat shim, which is where the two mistakes a
    stubbed sweep can actually catch live: reading a naive clock, and reporting a
    sweep's outcome under a different name than the one the runbook tells an
    operator to grep for. ``empty`` is in the summary separately from ``fetched``
    because a square with no mapped roads is a *measured* fact, not a fetch
    failure — the runbook's first question is which of the two is happening.
    """
    import nemesis.enrichment.tasks as tasks_module
    from nemesis.enrichment.warm import WarmResult

    seen: dict[str, object] = {}

    async def _fake_sweep(
        session: object, *, settings: OsmSettings, now: datetime, limit: int | None
    ) -> WarmResult:
        seen["now"] = now
        seen["limit"] = limit
        seen["overpass_url"] = settings.overpass_url
        return WarmResult(considered=2, fetched=1, empty=1, skipped_elements=4)

    class _Scope:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_: object) -> bool:
            return False

    monkeypatch.setattr(tasks_module, "sweep", _fake_sweep)
    monkeypatch.setattr(tasks_module, "session_scope", lambda: _Scope())

    result = tasks_module.warm_osm_cache(limit=2)

    assert result["considered"] == 2
    assert result["fetched"] == 1
    assert result["empty"] == 1
    assert result["skipped_elements"] == 4
    assert seen["limit"] == 2
    assert isinstance(seen["now"], datetime)
    assert seen["now"].tzinfo is not None, "a naive clock would misjudge every TTL"
    # The task reads the settings rather than taking them as an argument, so a
    # deployment's `NEMESIS_OSM__OVERPASS_URL` reaches the fetcher. Asserting it
    # is non-empty is enough: asserting the value would pin a default that
    # ADR-0070 says is the wrong one for any real deployment.
    assert seen["overpass_url"]


def test_the_warmer_stays_quiet_when_there_is_nothing_to_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An idle tick logs nothing, and that is deliberate.

    Beat runs this every five minutes forever. A deployment whose cache is fully
    warm would otherwise write 288 identical "swept 0 squares" lines a day, which
    is how a log stops being read — and the two alerts that matter here fire off
    metrics, not off log volume.
    """
    import nemesis.enrichment.tasks as tasks_module
    from nemesis.enrichment.warm import WarmResult

    logged: list[str] = []

    async def _fake_sweep(
        session: object, *, settings: OsmSettings, now: datetime, limit: int | None
    ) -> WarmResult:
        return WarmResult()

    class _Scope:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_: object) -> bool:
            return False

    monkeypatch.setattr(tasks_module, "sweep", _fake_sweep)
    monkeypatch.setattr(tasks_module, "session_scope", lambda: _Scope())
    monkeypatch.setattr(tasks_module.logger, "info", lambda event, **_: logged.append(event))

    result = tasks_module.warm_osm_cache()

    assert result["considered"] == 0
    assert logged == []


# ---------------------------------------------------------------------------
# Severity measurement — the degraded branches
# ---------------------------------------------------------------------------


def test_a_degenerate_report_cap_does_not_divide_by_zero() -> None:
    """A rubric configured with a cap of one makes every complaint identical on
    the cluster component. Degenerate rather than impossible, and the obvious
    formula divides by ``cap - 1``."""
    from nemesis.severity.measure import _cluster_count

    assert _cluster_count(1, cap=1) == 10.0
    assert _cluster_count(0, cap=1) == 0.0


def test_a_naive_cluster_timestamp_yields_no_window() -> None:
    """§12.5's rule declines rather than guessing.

    A naive timestamp would be read in the worker's locale, and for a six-hour
    window the UTC offset is the difference between a rule that fires and one
    that does not — decided by where the container runs.
    """
    from nemesis.severity.measure import _span_hours

    aware = datetime(2026, 5, 1, 9, tzinfo=UTC)
    naive = datetime(2026, 5, 1, 9)  # noqa: DTZ001

    assert _span_hours(naive, aware) is None
    assert _span_hours(aware, naive) is None
    assert _span_hours(None, aware) is None
    assert _span_hours(aware, aware + timedelta(hours=3)) == pytest.approx(3.0)


def test_a_negative_span_is_clamped_to_zero() -> None:
    """A cluster whose last report precedes its first is corrupt, not negative.

    A negative span would compare below any window and silently make the §12.5
    rule fire on nonsense.
    """
    from nemesis.severity.measure import _span_hours

    later = datetime(2026, 5, 2, 9, tzinfo=UTC)
    earlier = datetime(2026, 5, 1, 9, tzinfo=UTC)

    assert _span_hours(later, earlier) == 0.0


@postgres_required
@pytest.mark.integration
async def test_a_complaint_naming_a_missing_cluster_records_the_component_absent(
    migrated_engine: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """A data-integrity problem, not a degraded measurement.

    Scoring it as a single report would be a plausible-looking number for a
    complaint whose cluster has vanished, so the component is recorded as absent
    and the condition is logged loudly.
    """
    sessions = async_sessionmaker(migrated_engine, expire_on_commit=False)
    async with sessions() as session:
        found = await measure(
            session,
            tenant_id=tenant_id,
            state={"cluster_id": uuid.uuid4(), "classification_confidence": 0.8},
            cluster_report_count_cap=10,
            osm_settings=OsmSettings(),
            now=BASE_UTC,
        )

    assert "cluster_count" in found.absent
    assert "cluster_count" not in found.values
    assert found.window_hours_elapsed is None


@postgres_required
@pytest.mark.integration
async def test_an_unclustered_complaint_counts_as_one_report(
    migrated_engine: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """One rather than zero: the report in hand is a report, and a
    ``report_count > 1`` rule evaluating against zero would behave identically to
    one evaluating against one while meaning something different."""
    sessions = async_sessionmaker(migrated_engine, expire_on_commit=False)
    async with sessions() as session:
        found = await measure(
            session,
            tenant_id=tenant_id,
            state={"cluster_id": None, "classification_confidence": 0.5},
            cluster_report_count_cap=10,
            osm_settings=OsmSettings(),
            now=BASE_UTC,
        )

    assert found.report_count == 1
    assert "cluster_count" in found.values
    assert isinstance(found, Measurements)


# ---------------------------------------------------------------------------
# Routing facts — the degraded branches
# ---------------------------------------------------------------------------


@postgres_required
@pytest.mark.integration
async def test_a_complaint_with_no_location_has_no_zone_fact(
    migrated_engine: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """An absent fact compares ``False``, so a rule keyed on ``zone_code``
    cannot match — which is the honest outcome and is logged, because "no rule
    matched" and "the fact the rule needed was unavailable" are different
    problems with different fixes."""
    sessions = async_sessionmaker(migrated_engine, expire_on_commit=False)
    async with sessions() as session:
        inputs = await gather(
            session,
            tenant_id=tenant_id,
            complaint_id=uuid.uuid4(),
            state={"category": "pothole", "latitude": None, "longitude": None},
            lineage=("pothole",),
            sla=None,
        )

    assert inputs.zone_code is None
    assert "zone_code" not in inputs.facts
    # No SLA document means no tiers, so the tier fact is absent rather than a
    # band nobody approved.
    assert inputs.severity_tier is None


# ---------------------------------------------------------------------------
# SLA computation — the degraded branch
# ---------------------------------------------------------------------------


def _matrix() -> SlaMatrix:
    return SlaMatrix(
        tiers=(SeverityTier(tier="low", min_score=0.0),),
        entries=(SlaEntry(response_hours=8.0, resolution_hours=48.0, calendar_code="gone"),),
    )


@postgres_required
@pytest.mark.integration
async def test_an_sla_entry_naming_a_deleted_calendar_falls_back_to_the_default(
    migrated_engine: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Only reachable by deleting a calendar after a matrix was approved.

    Falling back to the tenant default computes a defensible deadline, where
    raising would leave the work order with none at all — and a work order with
    no deadline is invisible to the escalation sweep, which is a worse failure
    than a deadline computed against the wrong working week.
    """
    sessions = async_sessionmaker(migrated_engine, expire_on_commit=False)
    started = datetime(2026, 5, 4, 9, tzinfo=UTC)
    async with sessions() as session:
        computed = await plan(
            session,
            tenant_id=tenant_id,
            matrix=_matrix(),
            lineage=("pothole",),
            severity_tier="low",
            started_at=started,
        )

    # No calendar at all for this tenant means a continuous week, so §27.2's
    # plain durations apply.
    assert computed.resolution_deadline == started + timedelta(hours=48)
    assert computed.response_deadline == started + timedelta(hours=8)
    # The warning is 0.75 of the resolution budget by default.
    assert computed.escalate_at == started + timedelta(hours=36)
    assert computed.calendar_code == "gone"
    assert computed.adjustments == {}
