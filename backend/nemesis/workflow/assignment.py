"""§15.3 assignment — to a person, or to a contractor the system ranked itself.

**The Phase 14 gate clause is "contractor assignment distribution is visible and
auditable, so silent favouritism is detectable", and this module is where that
is won or lost.** Three decisions make it true rather than aspirational:

1. **The rank is computed here, never supplied by the caller.** A client could
   otherwise post ``selection_rank: 1`` beside its favourite firm and the event
   log would record a top pick that the ranking never produced. So the request
   names a contractor; this module ranks the field, finds where that contractor
   came, and writes *that* number. A request for a contractor the ranking
   excluded is refused with the reason.
2. **The ranking is deterministic and reproducible.** Same inputs, same order,
   including the tie-breaks — because §17's favouritism audit asks "was the top
   candidate passed over" and an answer that depends on row order in a result
   set cannot be defended to the contractor who lost the work.
3. **The inputs are recorded with the decision.** The event carries the rank,
   and ``workflow.distribution`` reads the same events back as a share per
   contractor. An assignment with no recorded reason is an assignment nobody
   can audit, which is the §15.3 note in the catalog.

**The weights are a policy document, not constants here.** ``AssignmentPolicy``
is effective-dated, approvable and backtestable like every other tuning knob
(architectural principle 1). A city that wants rating to dominate and a campus
with four maintenance firms and no ratings at all cannot share a formula, and
"0.6" compiled into this file would make that a code change.

**What is honestly missing today.** ``contractors.computed_rating`` is written by
Phase 17 and is ``{}`` for every contractor in every tenant right now. So a
candidate with no rating is ranked on workload alone and the response says
``rating_available: false`` per candidate. The two alternatives were both worse
and are worth naming: substituting 0 permanently buries any firm that has not
worked yet, which is a cartel the system would be enforcing; substituting 1
would float every unrated firm to the top of the list a human is being asked to
trust. Neither is a default — the absence is reported.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Final

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import Complaint
from nemesis.db.models.organisation import Contractor, ContractorCertification, User
from nemesis.db.models.taxonomy import TaxonomyNode
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    WORK_ORDER_TERMINAL_STATUSES,
    AssigneeType,
    EntityType,
    WorkOrderAction,
)
from nemesis.events.store import EventStore
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.policy.documents import AssignmentPolicy
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.workflow import transitions
from nemesis.workflow.errors import AssignmentError, WorkflowValidationError

log = get_logger(__name__)

#: How many candidates a ranking returns by default. A number, not a policy
#: value, because it changes nothing about *who* is chosen — it is the page size
#: of a list, and the full field is always available by asking for more.
DEFAULT_CANDIDATE_LIMIT: Final = 20
MAX_CANDIDATE_LIMIT: Final = 200

#: The key ``contractors.computed_rating`` carries the scalar at, when Phase 17
#: has written one. Named here because this is the only reader, and a reader
#: that guesses at a JSONB key is a reader that silently stops working when the
#: writer lands. §16.1 forbids collapsing a reputation to one star rating in the
#: *product*; this is the one place a ranking needs a number, and it takes it
#: from a declared field rather than inventing an aggregate of its own.
RATING_KEY: Final = "score"


@dataclass(frozen=True, slots=True)
class Candidate:
    """One contractor, ranked, with every input that produced the rank.

    The rationale is carried as text per candidate because this list is shown to
    the officer who has to justify the choice. "Ranked 3rd of 7" is not an
    explanation; "at its workload cap, certification expires in 11 days" is.
    """

    contractor_id: uuid.UUID
    name: str
    registration_id: str
    open_work_orders: int
    at_workload_cap: bool
    certified: bool
    certification_expires_on: date | None
    rating: float | None
    rating_available: bool
    score: float
    rank: int
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AssignmentResult:
    work_order_id: uuid.UUID
    assignee_type: str
    assignee_id: uuid.UUID
    selection_rank: int | None
    candidates_considered: int
    event_sequence: int


async def category_of(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> str | None:
    """The taxonomy key this job is about.

    Read from the cluster's complaints rather than from the work order, which
    carries no category: the incident's category is a property of the reports
    that formed it. The **earliest** complaint decides, so the answer does not
    move when a later duplicate joins the cluster — a certification check whose
    result depends on arrival order would make the same assignment legal one
    minute and improper the next.

    ``None`` when the cluster's complaints were never classified (a degraded
    classifier, §24.2). Callers treat that as "no certification can be proved",
    which denies a certified-only ranking rather than waving it through.
    """
    return (
        await session.execute(
            select(Complaint.category)
            .join(WorkOrder, WorkOrder.complaint_cluster_id == Complaint.cluster_id)
            .where(
                Complaint.tenant_id == tenant_id,
                WorkOrder.tenant_id == tenant_id,
                WorkOrder.id == work_order_id,
                Complaint.category.is_not(None),
            )
            .order_by(Complaint.reported_at)
            .limit(1)
        )
    ).scalar_one_or_none()


def _open_workload_subquery(tenant_id: uuid.UUID) -> Select[tuple[uuid.UUID | None, int]]:
    """Live work orders per contractor.

    ``status NOT IN (terminal)`` rather than a list of open statuses, for the
    reason ``WORK_ORDER_TERMINAL_STATUSES`` states: a status added later must
    count as work until somebody says otherwise, because the failure of the
    other arrangement is a contractor whose queue looks empty.
    """
    return (
        select(
            WorkOrder.assigned_to_id.label("contractor_id"),
            func.count().label("open_count"),
        )
        .where(
            WorkOrder.tenant_id == tenant_id,
            WorkOrder.assigned_to_type == AssigneeType.CONTRACTOR.value,
            WorkOrder.assigned_to_id.is_not(None),
            WorkOrder.status.notin_(WORK_ORDER_TERMINAL_STATUSES),
        )
        .group_by(WorkOrder.assigned_to_id)
    )


def _rating_of(computed: dict[str, object]) -> float | None:
    """The scalar Phase 17 writes, if it is there and usable.

    Defensive about the type rather than trusting the column: ``computed_rating``
    is JSONB written by a later phase, and a string ``"4.5"`` or an out-of-range
    value must not silently become a ranking input. An unusable value is treated
    as no value, which the candidate then reports.
    """
    raw = computed.get(RATING_KEY)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if not 0.0 <= value <= 1.0:
        return None
    return value


def score_candidate(
    *,
    policy: AssignmentPolicy,
    open_work_orders: int,
    rating: float | None,
) -> float:
    """The §15.3 ranking score in [0, 1]. Pure, so it is property-testable.

    Workload is normalised against the policy's cap and clamped, so a contractor
    holding twice the cap scores the same as one holding exactly the cap — both
    are "full", and letting the number keep falling would rank the degrees of
    overload against each other, which is a distinction without a decision.

    **With no rating, the rating weight is redistributed to workload** rather
    than multiplied by a substituted value. The score then means "ranked on what
    is known", and the candidate carries ``rating_available: false`` so the
    officer can see which half of the formula was unavailable.
    """
    capacity = 1.0 - min(open_work_orders / policy.max_open_work_orders, 1.0)
    if rating is None:
        return capacity
    return policy.workload_weight * capacity + policy.rating_weight * rating


async def rank_contractors(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    policy: AssignmentPolicy,
    category: str | None,
    limit: int = DEFAULT_CANDIDATE_LIMIT,
    today: date | None = None,
) -> tuple[Candidate, ...]:
    """The ranked field for one job's category.

    Ordered by score descending, then by fewest open jobs, then by name, then by
    id. Every tie-break is total and none of them is random: the audit question
    is "why was the second-ranked firm chosen", and that has no answer if the
    ranking is not the same ranking tomorrow.
    """
    if not 1 <= limit <= MAX_CANDIDATE_LIMIT:
        raise WorkflowValidationError(
            f"limit must be between 1 and {MAX_CANDIDATE_LIMIT}, not {limit}"
        )
    moment = today or datetime.now(tz=UTC).date()
    workload = _open_workload_subquery(tenant_id).subquery()

    statement = (
        select(Contractor, func.coalesce(workload.c.open_count, 0))
        .outerjoin(workload, workload.c.contractor_id == Contractor.id)
        .where(Contractor.tenant_id == tenant_id)
        .order_by(Contractor.name, Contractor.id)
    )
    rows = (await session.execute(statement)).all()

    certified = await _certified_contractors(
        session, tenant_id=tenant_id, category=category, today=moment
    )

    scored: list[tuple[float, int, str, uuid.UUID, Candidate]] = []
    for contractor, open_count in rows:
        expiry = certified.get(contractor.id, _NOT_CERTIFIED)
        is_certified = expiry is not _NOT_CERTIFIED
        if policy.require_valid_certification and not is_certified:
            continue

        rating = _rating_of(contractor.computed_rating)
        score = score_candidate(policy=policy, open_work_orders=open_count, rating=rating)
        at_cap = open_count >= policy.max_open_work_orders

        notes: list[str] = []
        if at_cap:
            notes.append(
                f"holding {open_count} live job(s), at or above the policy cap of "
                f"{policy.max_open_work_orders}"
            )
        if not is_certified:
            notes.append(
                "no valid certification for this category — the policy permits assigning "
                "anyway, and the absence is recorded"
            )
        if rating is None:
            notes.append("no computed rating yet (Phase 17 writes it); ranked on workload alone")

        candidate = Candidate(
            contractor_id=contractor.id,
            name=contractor.name,
            registration_id=contractor.registration_id,
            open_work_orders=open_count,
            at_workload_cap=at_cap,
            certified=is_certified,
            certification_expires_on=expiry if is_certified else None,
            rating=rating,
            rating_available=rating is not None,
            score=round(score, 6),
            rank=0,
            notes=tuple(notes),
        )
        scored.append((-score, open_count, contractor.name, contractor.id, candidate))

    scored.sort(key=lambda row: (row[0], row[1], row[2], str(row[3])))
    # ``replace`` rather than rebuilding the dataclass: the candidate is frozen
    # and ``slots=True``, so there is no ``__dict__`` to splat, and spelling out
    # every field again would be a second place for one to be forgotten.
    ranked = tuple(
        replace(entry[4], rank=index) for index, entry in enumerate(scored[:limit], start=1)
    )
    return ranked


#: Sentinel distinguishing "certified, with no expiry date" from "not
#: certified". ``None`` already means an open-ended certification in
#: ``ContractorCertification.valid_until``, so a plain ``dict.get`` returning
#: ``None`` would conflate a permanent certification with the absence of one —
#: and the conflation favours the uncertified, which is the wrong direction.
_NOT_CERTIFIED: Final = date.min


async def _certified_contractors(
    session: AsyncSession, *, tenant_id: uuid.UUID, category: str | None, today: date
) -> dict[uuid.UUID, date | None]:
    """Contractor → certification expiry, for those certified for ``category``.

    A certification on an **ancestor** node counts: a firm certified for
    ``roads`` is certified for ``roads/pothole``, which is what a tree means. The
    prefix test uses the separator for the reason ``identity.resources``
    explains — without it a grant on ``roads`` would cover ``roadside_waste``.
    """
    if category is None:
        return {}

    node_path = (
        await session.execute(
            select(TaxonomyNode.path).where(
                TaxonomyNode.tenant_id == tenant_id, TaxonomyNode.key == category
            )
        )
    ).scalar_one_or_none()
    if node_path is None:
        return {}

    ancestors = _path_and_ancestors(node_path)
    rows = (
        await session.execute(
            select(ContractorCertification.contractor_id, ContractorCertification.valid_until)
            .join(TaxonomyNode, TaxonomyNode.id == ContractorCertification.taxonomy_node_id)
            .where(
                ContractorCertification.tenant_id == tenant_id,
                TaxonomyNode.tenant_id == tenant_id,
                TaxonomyNode.path.in_(ancestors),
                or_(
                    ContractorCertification.valid_from.is_(None),
                    ContractorCertification.valid_from <= today,
                ),
                or_(
                    ContractorCertification.valid_until.is_(None),
                    ContractorCertification.valid_until >= today,
                ),
            )
        )
    ).all()

    best: dict[uuid.UUID, date | None] = {}
    for contractor_id, valid_until in rows:
        if contractor_id in best and (best[contractor_id] is None or valid_until is None):
            # An open-ended certification outranks a dated one: the firm is
            # certified for longer, and reporting the nearer expiry would warn
            # about a lapse that cannot happen.
            best[contractor_id] = None
            continue
        current = best.get(contractor_id, _NOT_CERTIFIED)
        if current is _NOT_CERTIFIED or (
            valid_until is not None and current is not None and valid_until > current
        ):
            best[contractor_id] = valid_until
    return best


def _path_and_ancestors(path: str) -> tuple[str, ...]:
    """``'a/b/c'`` → ``('a', 'a/b', 'a/b/c')``."""
    parts = path.split("/")
    return tuple("/".join(parts[: index + 1]) for index in range(len(parts)))


async def assign(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    assignee_type: AssigneeType,
    assignee_id: uuid.UUID,
    policy: AssignmentPolicy,
    actor_id: uuid.UUID | None,
    actor_label: str,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> AssignmentResult:
    """Assign the job, recording the ranking that produced the choice.

    The transition is checked against the same state machine every other move
    uses — assignment is not a side door — and the status lands through the
    projection, not through an ``UPDATE``.
    """
    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    transitions.target_status(WorkOrderAction.ASSIGN, current_status=order.status)
    sla_deadline = order.sla_deadline
    sla_policy_version = order.sla_policy_version
    session.expunge(order)

    selection_rank: int | None = None
    considered = 0
    if assignee_type is AssigneeType.CONTRACTOR:
        category = await category_of(session, tenant_id=tenant_id, work_order_id=work_order_id)
        field = await rank_contractors(
            session,
            tenant_id=tenant_id,
            policy=policy,
            category=category,
            limit=MAX_CANDIDATE_LIMIT,
        )
        considered = len(field)
        match = next((entry for entry in field if entry.contractor_id == assignee_id), None)
        if match is None:
            raise AssignmentError(
                f"contractor {assignee_id} is not among the {considered} candidate(s) the "
                f"§15.3 ranking produced for this job"
                + (
                    " — the effective assignment policy requires a valid certification for "
                    "the incident's category, and this contractor has none"
                    if policy.require_valid_certification
                    else " — it does not exist in this tenant"
                )
            )
        selection_rank = match.rank
    else:
        await _require_assignable_user(session, tenant_id=tenant_id, user_id=assignee_id)

    moment = now or datetime.now(tz=UTC)
    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="work_order_assigned",
        payload={
            "assignee_type": assignee_type.value,
            "assignee_id": str(assignee_id),
            # ``None`` when the incident has no deadline — a tenant that
            # archived its SLA matrix, or a cluster the scorer never reached.
            # v2 of this schema made the field optional for exactly this case;
            # v1 declared it required before anything had ever written one.
            "sla_deadline": sla_deadline.isoformat() if sla_deadline else None,
            "sla_policy_version": sla_policy_version,
            "selection_rank": selection_rank,
        },
        tenant_id=tenant_id,
        actor_id=actor_id,
        correlation_id=correlation_id,
        occurred_at=moment,
    )
    projection = await replay_entity(
        session,
        tenant_id=tenant_id,
        entity_type=EntityType.WORK_ORDER.value,
        entity_id=work_order_id,
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)
    await outbox.enqueue(session, event)

    metrics.work_order_assignments_total.labels(assignee_type=assignee_type.value).inc()
    if selection_rank is not None:
        metrics.contractor_selection_rank.observe(selection_rank)
    log.info(
        "work_order_assigned",
        work_order_id=str(work_order_id),
        assignee_type=assignee_type.value,
        assignee_id=str(assignee_id),
        selection_rank=selection_rank,
        candidates_considered=considered,
        actor=actor_label,
    )
    return AssignmentResult(
        work_order_id=work_order_id,
        assignee_type=assignee_type.value,
        assignee_id=assignee_id,
        selection_rank=selection_rank,
        candidates_considered=considered,
        event_sequence=event.sequence,
    )


async def _require_assignable_user(
    session: AsyncSession, *, tenant_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """Staff assignment target must be an active user of this tenant.

    No permission check on the *assignee*, deliberately. Whether a crew member
    may read the job is Phase 13's question and is answered by their grants when
    they open it; refusing to assign work to somebody whose grants are not yet
    right would mean a department could not dispatch on the day a new hire
    starts.
    """
    found = (
        await session.execute(
            select(User.id).where(
                User.tenant_id == tenant_id,
                User.id == user_id,
                User.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if found is None:
        raise AssignmentError(
            f"no active user {user_id} in this tenant to assign the job to. A deactivated "
            f"account cannot hold live work, because nothing would ever surface it again."
        )


__all__ = [
    "DEFAULT_CANDIDATE_LIMIT",
    "MAX_CANDIDATE_LIMIT",
    "RATING_KEY",
    "AssignmentResult",
    "Candidate",
    "assign",
    "category_of",
    "rank_contractors",
    "score_candidate",
]
