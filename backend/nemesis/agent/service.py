"""Running one investigation, and writing each step to the report's own log.

**The model is never called with a database transaction open.** Each step is
read, committed and closed before the next question is asked, so a slow model
holds no connection and no lock on the report's chain.

**The reviewer never waits for any of this.** Dedup raised the review item
before the agent was asked, and nothing here can take it away. A failed run
adds a line saying the agent could not help, and why.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.agent import model as model_module
from nemesis.agent import registry
from nemesis.agent.contracts import (
    Action,
    AgentFailureError,
    Case,
    Conclusion,
    Step,
    Verdict,
)
from nemesis.agent.machine import Findings, investigate
from nemesis.agent.replay import ABANDONED
from nemesis.config import get_settings
from nemesis.db.models.complaint import Complaint
from nemesis.db.models.event import Event
from nemesis.db.models.trust import ReviewQueueItem
from nemesis.db.session import session_scope
from nemesis.domain.lifecycle import EntityType
from nemesis.events.store import EventStore
from nemesis.flags import get_flags
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.pipeline.integrity import record_system_degradation
from nemesis.policy.resolver import RESOLVER, category_lineage, resolve_dedup_band
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope
from nemesis.trust.review import ReviewReason, get_item

log = get_logger(__name__)

#: The constraint behind the event store's idempotency keys.
_ALREADY_WRITTEN: Final = "pk_event_idempotency"
FLAG: Final = "pipeline_agent_investigation"
COMPLAINT: Final = EntityType.COMPLAINT.value

INVOKED: Final = "investigation_agent_invoked"
EVIDENCE: Final = "investigation_agent_evidence_gathered"
CONCLUDED: Final = "investigation_agent_concluded"

_TEXTS_TIMEOUT_SECONDS: Final = 5.0
#: Incidents whose latest report is read for the final question.
_TEXTS_COMPARED: Final = 3


class _SupersededError(Exception):
    """Another worker already wrote this step, so this run stops writing."""


@dataclass(frozen=True, slots=True)
class RecordedStep:
    step: Step
    duration_ms: int


@dataclass(frozen=True, slots=True)
class Trace:
    """One run, read back from the log."""

    model_id: str
    prompt_version: str
    budget_seconds: float
    started_at: datetime
    case: Case
    steps: tuple[RecordedStep, ...]
    conclusion: Conclusion | None
    texts_compared: int
    finished_at: datetime | None

    def overdue(self, now: datetime) -> bool:
        """Past its budget with no conclusion: its worker is gone."""
        elapsed = (now - self.started_at).total_seconds()
        return self.conclusion is None and elapsed > self.budget_seconds


async def read_trace(
    session: AsyncSession, *, tenant_id: uuid.UUID, complaint_id: uuid.UUID, item_id: uuid.UUID
) -> Trace | None:
    """Every agent event for one review item, in chain order, as a ``Trace``."""
    rows = (
        (
            await session.execute(
                select(Event)
                .where(
                    Event.tenant_id == tenant_id,
                    Event.entity_type == COMPLAINT,
                    Event.entity_id == complaint_id,
                    Event.event_type.in_((INVOKED, EVIDENCE, CONCLUDED)),
                )
                .order_by(Event.sequence)
            )
        )
        .scalars()
        .all()
    )
    return build_trace(
        [
            (row.event_type, dict(row.payload), row.occurred_at)
            for row in rows
            if row.payload.get("review_item_id") == str(item_id)
        ]
    )


def build_trace(events: Sequence[tuple[str, Mapping[str, Any], datetime]]) -> Trace | None:
    invoked: tuple[Mapping[str, Any], datetime] | None = None
    concluded: tuple[Mapping[str, Any], datetime] | None = None
    steps = []
    for event_type, payload, when in events:
        if event_type == INVOKED:
            invoked = (payload, when)
        elif event_type == EVIDENCE:
            body = {k: v for k, v in payload.items() if k in Step.model_fields}
            steps.append(RecordedStep(Step.model_validate(body), int(payload["duration_ms"])))
        elif event_type == CONCLUDED:
            concluded = (payload, when)
    if invoked is None:
        return None
    start, started_at = invoked
    conclusion = None
    if concluded is not None:
        body = {k: v for k, v in concluded[0].items() if k in Conclusion.model_fields}
        conclusion = Conclusion.model_validate(body)
    return Trace(
        model_id=start["model_id"],
        prompt_version=start["prompt_version"],
        budget_seconds=float(start["budget_seconds"]),
        started_at=started_at,
        case=Case.model_validate(start["case"]),
        steps=tuple(steps),
        conclusion=conclusion,
        texts_compared=0 if concluded is None else int(concluded[0]["texts_compared"]),
        finished_at=None if concluded is None else concluded[1],
    )


async def investigate_item(
    *,
    tenant_id: uuid.UUID,
    item_id: uuid.UUID,
    client: model_module.ModelClient | None = None,
    correlation_id: str | None = None,
) -> str:
    """Investigate one review item. Returns what happened, for the task's log."""
    settings = get_settings()
    client = client or model_module.OllamaClient(settings.ollama)
    enabled = await get_flags().is_enabled(FLAG, tenant_id=str(tenant_id))

    with tenant_scope(tenant_id):
        async with session_scope() as session:
            item = await get_item(session, tenant_id=tenant_id, item_id=item_id)
            complaint_id = item.complaint_id
            trace = await read_trace(
                session, tenant_id=tenant_id, complaint_id=complaint_id, item_id=item_id
            )
            startable = (
                enabled
                and trace is None
                and item.status == "open"
                and item.reason == ReviewReason.AMBIGUOUS_DEDUP.value
            )
            case = await _case_for(session, tenant_id=tenant_id, item=item) if startable else None

    run = _Run(
        tenant_id=tenant_id,
        complaint_id=complaint_id,
        item_id=item_id,
        client=client,
        budget_seconds=settings.agent.run_budget_seconds,
        model_timeout_seconds=settings.agent.model_call_timeout_seconds,
        correlation_id=correlation_id,
    )
    if trace is not None:
        if trace.conclusion is not None:
            return "already_concluded"
        if not trace.overdue(datetime.now(tz=UTC)):
            return "in_progress"
    elif case is None:
        return "disabled" if not enabled else "not_applicable"
    try:
        if case is not None:
            return await run.execute(case)
        await run.finish(
            Conclusion(
                outcome="degraded",
                failure_mode=ABANDONED,
                tool_calls_made=0 if trace is None else len(trace.steps),
            )
        )
        return ABANDONED
    except _SupersededError:
        return "in_progress"


async def _case_for(session: AsyncSession, *, tenant_id: uuid.UUID, item: ReviewQueueItem) -> Case:
    category = (
        await session.execute(
            select(Complaint.category).where(
                Complaint.tenant_id == tenant_id, Complaint.id == item.complaint_id
            )
        )
    ).scalar_one()
    thresholds = (await RESOLVER.dedup_thresholds(session, tenant_id=tenant_id)).body
    lineage = (
        await category_lineage(session, tenant_id=tenant_id, category=category)
        if category is not None
        else ()
    )
    band = resolve_dedup_band(thresholds, lineage=lineage)
    evidence = item.evidence
    return Case(
        category=category,
        combined_confidence=evidence.get("combined_confidence"),
        image_similarity=evidence.get("image_similarity"),
        text_similarity=evidence.get("text_similarity"),
        # The thresholds the frozen bundle was judged against, not today's.
        merge_threshold=evidence["merge_threshold"],
        investigate_threshold=evidence["investigate_threshold"],
        radius_meters=band.geo_radius_meters,
        window_hours=band.time_window_hours,
        several_close_matches=bool(evidence.get("ambiguous_between")),
    )


@dataclass(slots=True)
class _Run:
    """The live ``Ports``, plus the writing half."""

    tenant_id: uuid.UUID
    complaint_id: uuid.UUID
    item_id: uuid.UUID
    client: model_module.ModelClient
    budget_seconds: float
    model_timeout_seconds: float
    correlation_id: str | None
    _started: float = field(default_factory=time.monotonic)
    _calls: dict[str, int] = field(default_factory=dict)
    _last_tool_ms: int = 0
    _texts_compared: int = 0
    _dependency: str = metrics.Dependency.OLLAMA.value

    def _remaining(self) -> float:
        return self.budget_seconds - (time.monotonic() - self._started)

    def _model_timeout(self) -> float:
        remaining = self._remaining()
        if remaining <= 0:
            raise AgentFailureError("run_budget_spent", dependency=metrics.Dependency.OLLAMA.value)
        return min(self.model_timeout_seconds, remaining)

    async def execute(self, case: Case) -> str:
        await self._append(
            INVOKED,
            {
                "trigger_reason": ReviewReason.AMBIGUOUS_DEDUP.value,
                "model_id": self.client.model_id,
                "prompt_version": model_module.PROMPT_VERSION,
                "budget_seconds": self.budget_seconds,
                "case": case.model_dump(mode="json"),
            },
            key="invoked",
        )
        conclusion = await investigate(case, self, record=self._record)
        await self.finish(conclusion)
        return conclusion.outcome

    # -- Ports -------------------------------------------------------------

    async def choose(self, findings: Findings, options: Sequence[Action]) -> Action:
        with self._blame():
            return await self._bounded(
                lambda limit: model_module.choose_action(
                    self.client, findings, options, timeout_seconds=limit
                )
            )

    async def run_tool(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        spec = registry.tool(tool)
        calls = self._calls.get(tool, 0)
        self._calls[tool] = calls + 1
        started = time.monotonic()
        try:
            with self._blame():
                return await registry.invoke(
                    spec,
                    registry.ToolContext(self.tenant_id, self.complaint_id),
                    arguments,
                    calls_so_far=calls,
                    remaining_seconds=self._remaining(),
                )
        finally:
            self._last_tool_ms = _ms_since(started)

    async def conclude(self, findings: Findings) -> Verdict:
        with self._blame():
            texts = await self._texts(findings)
            self._texts_compared = len(texts)
            return await self._bounded(
                lambda limit: model_module.conclude(
                    self.client, findings, texts, timeout_seconds=limit
                )
            )

    async def _bounded[T](self, ask: Callable[[float], Awaitable[T]]) -> T:
        """A wall-clock limit around the client's own.

        httpx times each read, not the whole request, so a server trickling
        bytes could otherwise outlast every timeout given to it.
        """
        limit = self._model_timeout()
        try:
            async with asyncio.timeout(limit):
                return await ask(limit)
        except TimeoutError as exc:
            raise AgentFailureError(
                "request_timeout", dependency=metrics.Dependency.OLLAMA.value
            ) from exc

    def _blame(self) -> _Blame:
        return _Blame(self)

    async def _texts(self, findings: Findings) -> dict[str | None, str]:
        """This report's words, and the latest report's from each likely incident."""
        database = metrics.Dependency.DATABASE.value
        cluster_ids = [uuid.UUID(i.cluster_id) for i in findings.ranked()[:_TEXTS_COMPARED]]
        texts: dict[str | None, str] = {}
        try:
            async with asyncio.timeout(max(min(_TEXTS_TIMEOUT_SECONDS, self._remaining()), 0.01)):
                with tenant_scope(self.tenant_id):
                    async with session_scope() as session:
                        await session.execute(text("SET TRANSACTION READ ONLY"))
                        wanted: list[tuple[str | None, uuid.UUID]] = [(None, self.complaint_id)]
                        for cluster_id in cluster_ids:
                            latest = (
                                await session.execute(
                                    select(Complaint.id)
                                    .where(
                                        Complaint.tenant_id == self.tenant_id,
                                        Complaint.cluster_id == cluster_id,
                                    )
                                    .order_by(Complaint.reported_at.desc(), Complaint.id)
                                    .limit(1)
                                )
                            ).scalar_one_or_none()
                            if latest is not None:
                                wanted.append((str(cluster_id), latest))
                        for key, complaint_id in wanted:
                            state = (
                                await replay_entity(
                                    session,
                                    tenant_id=self.tenant_id,
                                    entity_type=COMPLAINT,
                                    entity_id=complaint_id,
                                )
                            ).state
                            words = state.get("description_text") or state.get("transcript")
                            if words:
                                texts[key] = str(words)
        except TimeoutError as exc:
            raise AgentFailureError("texts_timeout", dependency=database) from exc
        except Exception as exc:
            raise AgentFailureError("texts_error", dependency=database, detail=repr(exc)) from exc
        return texts

    # -- writing -----------------------------------------------------------

    async def _record(self, step: Step) -> None:
        await self._append(
            EVIDENCE,
            {**step.model_dump(mode="json"), "duration_ms": self._last_tool_ms},
            key=f"step:{step.step}",
        )

    async def finish(self, conclusion: Conclusion) -> None:
        degraded = conclusion.outcome == "degraded"
        if degraded:
            # First, so a worker that dies between the two leaves a run the
            # sweep will conclude, and never a degradation nobody recorded.
            await self._degrade(conclusion.failure_mode or "unknown")
        await self._append(
            CONCLUDED,
            {
                **conclusion.model_dump(mode="json"),
                "trigger_reason": ReviewReason.AMBIGUOUS_DEDUP.value,
                "texts_compared": self._texts_compared,
                "duration_ms": _ms_since(self._started),
            },
            key="concluded",
        )
        outcome = metrics.StageOutcome.DEGRADED if degraded else metrics.StageOutcome.OK
        metrics.pipeline_stage_duration_seconds.labels(
            stage=metrics.PipelineStage.AGENT_INVESTIGATION.value, outcome=outcome.value
        ).observe(time.monotonic() - self._started)
        log.info(
            "agent_investigation_finished",
            complaint_id=str(self.complaint_id),
            review_item_id=str(self.item_id),
            outcome=conclusion.outcome,
            recommendation=conclusion.recommendation,
            failure_mode=conclusion.failure_mode,
            tool_calls=conclusion.tool_calls_made,
        )

    async def _degrade(self, failure_mode: str) -> None:
        metrics.system_degradation_total.labels(
            dependency=self._dependency, reason=failure_mode
        ).inc()
        try:
            await record_system_degradation(
                component=f"agent.{self._dependency}",
                failure_mode=failure_mode,
                fallback_taken="human_review_without_recommendation",
                correlation_id=self.correlation_id,
            )
        except Exception as exc:
            # The report's own chain still says what happened.
            log.error("system_degradation_record_failed", error_type=type(exc).__name__)

    async def _append(self, event_type: str, payload: Mapping[str, Any], *, key: str) -> None:
        try:
            await self._append_once(event_type, payload, key=key)
        except IntegrityError as exc:
            # The store looks for an earlier delivery before it takes the chain
            # lock, so two workers can both find none. The key then refuses the
            # second, which is the same answer arriving later.
            if _ALREADY_WRITTEN not in str(exc.orig):
                raise
            raise _SupersededError from exc
        metrics.pipeline_events_total.labels(event_type=event_type).inc()

    async def _append_once(self, event_type: str, payload: Mapping[str, Any], *, key: str) -> None:
        with tenant_scope(self.tenant_id):
            async with session_scope() as session:
                event = await EventStore(session).append(
                    entity_id=self.complaint_id,
                    event_type=event_type,
                    payload={"review_item_id": str(self.item_id), **payload},
                    tenant_id=self.tenant_id,
                    correlation_id=self.correlation_id,
                    idempotency_key=f"agent:{self.item_id}:{key}",
                )
                if event.was_redelivery:
                    raise _SupersededError
                projection = await replay_entity(
                    session,
                    tenant_id=self.tenant_id,
                    entity_type=COMPLAINT,
                    entity_id=self.complaint_id,
                )
                await write_projection(session, tenant_id=self.tenant_id, result=projection)
                await outbox.enqueue(session, event)


class _Blame:
    """Remembers which dependency a failure belongs to, for the metric."""

    def __init__(self, run: _Run) -> None:
        self._run = run

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: object, error: BaseException | None, trace: object) -> None:
        if isinstance(error, AgentFailureError):
            self._run._dependency = error.dependency
            log.warning(
                "agent_investigation_failure",
                failure_mode=error.code,
                dependency=error.dependency,
                detail=str(error),
                review_item_id=str(self._run.item_id),
            )


def _ms_since(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))
