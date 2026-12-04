"""Turning an approved SLA matrix row into three instants.

**Phase 5 already did the hard part and it is worth saying what.**
``control_plane.calendars.resolve_deadline`` walks a working week — windows per
weekday, holiday exceptions, seasonal multipliers, DST handled by building both
ends of every window in the calendar's own zone — and returns the due instant
together with the adjustments that stretched it. This module does not reimplement
any of that. It resolves *which* row and *which* calendar, calls that walk three
times, and assembles the event payload.

**Three times, and the third is the one people would skip.** The response and
resolution deadlines are the two budgets ``SlaEntry`` carries. The third call is
the §27.2 early warning, and it exists because ``escalate_at_fraction`` is a
fraction of *working* time: three-quarters of a 48-hour budget spent across a
weekend, a public holiday and a monsoon multiplier does not land three-quarters
of the way between the start and the deadline. Interpolating between the two
instants would be wrong by however much non-working time happens to fall in the
window — which is largest exactly when the budget is longest and the stakes are
highest.

**Where the clock starts.** The incident's *first* report, not the moment the
work order opened. A citizen's SLA runs from when they told the city; charging
the pipeline's own latency to the department would be both unfair and a perverse
incentive to route slowly. For a cluster that means ``first_reported``, which is
also what makes the deadline stable as later duplicates arrive.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.control_plane.calendars import load_working_week, resolve_deadline
from nemesis.db.models.calendar import BusinessCalendar
from nemesis.observability.logging import get_logger
from nemesis.policy.documents import SlaEntry, SlaMatrix
from nemesis.policy.resolver import resolve_sla_entry

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class SlaPlan:
    """The computed SLA for one work order, in the shape the event needs."""

    response_deadline: datetime
    resolution_deadline: datetime
    escalate_at: datetime
    started_at: datetime
    response_hours: float
    resolution_hours: float
    escalate_at_fraction: float
    calendar_code: str | None
    severity_tier: str | None
    #: Label → multiplier, the multiplier as an exact decimal string.
    adjustments: dict[str, str]

    def payload(self, *, policy_version: str, reason: str = "initial") -> dict[str, object]:
        return {
            "response_deadline": self.response_deadline.isoformat(),
            "resolution_deadline": self.resolution_deadline.isoformat(),
            "escalate_at": self.escalate_at.isoformat(),
            "started_at": self.started_at.isoformat(),
            "response_hours": self.response_hours,
            "resolution_hours": self.resolution_hours,
            "escalate_at_fraction": self.escalate_at_fraction,
            "policy_version": policy_version,
            "calendar_code": self.calendar_code,
            "severity_tier": self.severity_tier,
            "adjustments": dict(self.adjustments),
            "reason": reason,
        }


async def _calendar_id_for(
    session: AsyncSession, *, tenant_id: uuid.UUID, code: str | None
) -> uuid.UUID | None:
    """Resolve an entry's ``calendar_code`` to a row id.

    ``None`` in and ``None`` out means "use the tenant default", which
    ``load_working_week`` understands and which is what almost every entry
    wants. A code naming a calendar that does not exist also returns ``None``
    rather than raising: the policy service validated the code when the document
    was drafted, so this is only reachable by deleting a calendar afterwards, and
    falling back to the tenant default computes a defensible deadline where
    raising would leave the work order with none at all.
    """
    if code is None:
        return None
    found = (
        await session.execute(
            select(BusinessCalendar.id).where(
                BusinessCalendar.tenant_id == tenant_id, BusinessCalendar.code == code
            )
        )
    ).scalar_one_or_none()
    if found is None:
        log.warning(
            "sla_calendar_missing",
            calendar_code=code,
            consequence=(
                "the SLA entry names a calendar that no longer exists; the tenant "
                "default was used so the work order still has a deadline"
            ),
        )
    return found


async def plan(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    matrix: SlaMatrix,
    lineage: tuple[str, ...],
    severity_tier: str | None,
    started_at: datetime,
) -> SlaPlan:
    """Compute the SLA for one incident.

    ``severity_tier`` may be ``None`` — a complaint whose scoring degraded still
    gets an SLA, from the most specific row that does not mention a tier. That is
    the honest behaviour: the work is real whether or not the system managed to
    score it, and leaving it with no deadline would hide it from the one queue
    that would surface the scoring failure.
    """
    entry: SlaEntry = resolve_sla_entry(matrix, lineage=lineage, severity_tier=severity_tier or "")
    calendar_id = await _calendar_id_for(session, tenant_id=tenant_id, code=entry.calendar_code)
    week = await load_working_week(session, tenant_id=tenant_id, calendar_id=calendar_id)

    response = resolve_deadline(
        week=week, start=started_at, budget=timedelta(hours=entry.response_hours)
    )
    resolution = resolve_deadline(
        week=week, start=started_at, budget=timedelta(hours=entry.resolution_hours)
    )
    # The third walk. See the module docstring: the fraction is of working time,
    # so interpolating between the two instants above would be wrong by whatever
    # non-working time falls in the window.
    warning = resolve_deadline(
        week=week,
        start=started_at,
        budget=timedelta(hours=entry.resolution_hours * entry.escalate_at_fraction),
    )

    return SlaPlan(
        response_deadline=response.due_at,
        resolution_deadline=resolution.due_at,
        escalate_at=warning.due_at,
        started_at=started_at,
        response_hours=entry.response_hours,
        resolution_hours=entry.resolution_hours,
        escalate_at_fraction=entry.escalate_at_fraction,
        calendar_code=entry.calendar_code,
        severity_tier=severity_tier,
        # From the resolution walk, which spans the other two, so it is the one
        # that sees every seasonal window the budget crossed. Formatted as a
        # plain decimal string: an exact NUMERIC(6,3) must survive the round trip,
        # and a float would make "1.5x during monsoon" reproduce in an audit as
        # 1.4999999999999998.
        adjustments={label: f"{value:f}" for label, value in resolution.adjustments},
    )


__all__ = ["SlaPlan", "plan"]
