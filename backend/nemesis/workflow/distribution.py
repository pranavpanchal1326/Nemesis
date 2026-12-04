"""Who gets the work — the §15.3/§17 favouritism surface, read from the log.

**The Phase 14 gate clause is "contractor assignment distribution is visible and
auditable, so silent favouritism is detectable", and this module is the
"visible" half.** ``workflow.assignment`` makes each decision auditable by
recording the rank it was made at; this reads every one of those decisions back
and answers the three questions an auditor actually asks:

1. **What share does each firm hold?** One firm with 80% of a ward's work may be
   the only certified bidder or may be somebody's brother-in-law, and the number
   does not say which — but nobody can ask the question without it.
2. **How concentrated is the market overall?** Reported as a
   Herfindahl-Hirschman index, which is the measure competition regulators
   already use, so the threshold in the assignment policy can be argued about in
   language that exists outside this product.
3. **How often was the top-ranked candidate passed over?** This is the signal
   that distinguishes concentration from favouritism. A firm with 80% that was
   ranked first every time is a thin market; a firm with 30% that was ranked
   fourth every time is a pattern.

**Read from the event log, not from ``work_orders.assigned_to_id``.** The
current-state column holds only the *latest* assignee, so a job reassigned away
from a firm would vanish from its history — and "the reassignments are where the
pattern is" is exactly the objection an audit has to survive. The log has every
assignment that ever happened, which is the whole reason it exists.

**No accusation is made here, and that is §6.5.** The report is a measurement
with its inputs attached. Phase 17 owns ``anomaly_flagged``, the contractor's
view of their own record, and the appeal path that has to ship in the same phase
as any finding against them.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import Float, Integer, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.event import Event
from nemesis.db.models.organisation import Contractor
from nemesis.domain.lifecycle import AssigneeType
from nemesis.workflow.errors import WorkflowValidationError

#: The event every assignment appends. Named once; a typo here would produce an
#: empty report that looks like a clean one, which is the worst failure an audit
#: surface has.
ASSIGNMENT_EVENT: Final = "work_order_assigned"

MAX_WINDOW_DAYS: Final = 1095


@dataclass(frozen=True, slots=True)
class ContractorShare:
    """One firm's share of the window, and how it was ranked when it won."""

    contractor_id: uuid.UUID
    #: ``None`` when the contractor row has been deleted since. Reported rather
    #: than filtered: dropping the row would silently reduce the denominator and
    #: flatter the remaining shares.
    name: str | None
    assignments: int
    share: float
    #: Mean rank at the moment of assignment. 1.0 means this firm was the
    #: ranking's own top choice every time; a number far above 1 means somebody
    #: reached past the top of the list to pick it.
    mean_selection_rank: float | None
    times_ranked_first: int
    times_passed_over_top_candidate: int


@dataclass(frozen=True, slots=True)
class DistributionReport:
    window_days: int
    since: datetime
    total_assignments: int
    contractor_assignments: int
    staff_assignments: int
    shares: tuple[ContractorShare, ...]
    #: Herfindahl-Hirschman index over contractor shares, 0 to 1. ``None`` when
    #: there were no contractor assignments in the window — distinct from 0,
    #: which would claim a perfectly competitive market nobody observed.
    concentration_index: float | None
    concentration_threshold: float
    #: True when the index is at or above the threshold the tenant's assignment
    #: policy set. A flag, not a judgement — see the module docstring.
    concentration_warning: bool
    #: Share of contractor assignments where the ranking's top candidate was not
    #: the firm chosen. ``None`` when no assignment in the window recorded a
    #: rank at all, which is the honest answer for a tenant that assigns only to
    #: staff.
    passed_over_fraction: float | None


async def report(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    window_days: int,
    concentration_threshold: float,
    now: datetime,
) -> DistributionReport:
    """Build the distribution report for one window.

    Takes its clock as an argument, like ``sla.sweep``: a report whose window
    depends on an implicit ``now()`` cannot be tested against a fixture, and an
    audit surface that is only checked by hand is an audit surface nobody trusts.
    """
    if not 1 <= window_days <= MAX_WINDOW_DAYS:
        raise WorkflowValidationError(
            f"window_days must be between 1 and {MAX_WINDOW_DAYS}, not {window_days}"
        )
    since = now - timedelta(days=window_days)

    assignee_type = Event.payload["assignee_type"].astext
    assignee_id = Event.payload["assignee_id"].astext
    rank = cast(Event.payload["selection_rank"].astext, Integer)

    rows = (
        await session.execute(
            select(
                assignee_id.label("assignee_id"),
                func.count().label("assignments"),
                func.avg(cast(rank, Float)).label("mean_rank"),
                func.count(rank).filter(rank == 1).label("ranked_first"),
                func.count(rank).label("ranked_at_all"),
            )
            .where(
                Event.tenant_id == tenant_id,
                Event.event_type == ASSIGNMENT_EVENT,
                Event.occurred_at >= since,
                assignee_type == AssigneeType.CONTRACTOR.value,
            )
            .group_by(assignee_id)
        )
    ).all()

    staff_total = (
        await session.execute(
            select(func.count())
            .select_from(Event)
            .where(
                Event.tenant_id == tenant_id,
                Event.event_type == ASSIGNMENT_EVENT,
                Event.occurred_at >= since,
                assignee_type == AssigneeType.STAFF.value,
            )
        )
    ).scalar_one()

    contractor_total = sum(int(row.assignments) for row in rows)
    names = await _contractor_names(session, tenant_id=tenant_id)

    shares: list[ContractorShare] = []
    ranked_at_all = 0
    ranked_first_total = 0
    for row in rows:
        count = int(row.assignments)
        with_rank = int(row.ranked_at_all)
        first = int(row.ranked_first)
        ranked_at_all += with_rank
        ranked_first_total += first
        identifier = _as_uuid(row.assignee_id)
        if identifier is None:
            # A payload whose assignee_id is not a UUID cannot have been written
            # by this system — the event schema validates it. Skipping it would
            # hide a corrupt row from the one report that would notice.
            raise WorkflowValidationError(
                f"an assignment event in this tenant carries a non-UUID assignee_id "
                f"({row.assignee_id!r}); the distribution report cannot be trusted until "
                f"somebody looks at it"
            )
        shares.append(
            ContractorShare(
                contractor_id=identifier,
                name=names.get(identifier),
                assignments=count,
                share=round(count / contractor_total, 6) if contractor_total else 0.0,
                mean_selection_rank=(
                    round(float(row.mean_rank), 3) if row.mean_rank is not None else None
                ),
                times_ranked_first=first,
                times_passed_over_top_candidate=with_rank - first,
            )
        )

    shares.sort(key=lambda entry: (-entry.assignments, entry.name or "", str(entry.contractor_id)))
    index = round(sum(entry.share**2 for entry in shares), 6) if contractor_total else None
    return DistributionReport(
        window_days=window_days,
        since=since,
        total_assignments=contractor_total + int(staff_total),
        contractor_assignments=contractor_total,
        staff_assignments=int(staff_total),
        shares=tuple(shares),
        concentration_index=index,
        concentration_threshold=concentration_threshold,
        concentration_warning=index is not None and index >= concentration_threshold,
        passed_over_fraction=(
            round((ranked_at_all - ranked_first_total) / ranked_at_all, 6)
            if ranked_at_all
            else None
        ),
    )


async def _contractor_names(session: AsyncSession, *, tenant_id: uuid.UUID) -> dict[uuid.UUID, str]:
    rows = (
        await session.execute(
            select(Contractor.id, Contractor.name).where(Contractor.tenant_id == tenant_id)
        )
    ).all()
    # Indexed rather than unpacked: ``dict(rows)`` is untypeable (a ``Row`` is a
    # tuple at runtime and a heterogeneous sequence to the checker) and
    # ``{k: v for k, v in rows}`` is the comprehension ruff rightly rejects.
    return {row[0]: row[1] for row in rows}


def _as_uuid(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


__all__ = [
    "ASSIGNMENT_EVENT",
    "MAX_WINDOW_DAYS",
    "ContractorShare",
    "DistributionReport",
    "report",
]
