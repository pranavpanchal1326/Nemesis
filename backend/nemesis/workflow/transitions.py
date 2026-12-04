"""The work-order state machine, executed — §15.1's workflow spine.

**The Phase 14 gate clause is "every workflow transition is an event; no status
is directly editable", and this module is one half of that.** Every move a human
can make on a work order arrives here, is checked against
``domain.lifecycle.WORK_ORDER_TRANSITIONS``, and becomes an appended
``work_order_transitioned`` event. The status column is then written by
``projections.writer`` from the replayed log, exactly as it is for every other
projected field.

The other half is ``scripts/check_work_order_status.py``, which walks the AST of
every backend module and fails the build if anything but the projection writer
assigns ``WorkOrder.status`` or names it in an ``UPDATE``. Without that check
this module would be a convention; with it, the only path from one status to the
next is the log.

**Why one generic transition event rather than one event per action.** The
alternative — ``work_order_started``, ``work_order_returned``,
``work_order_closed_by_officer`` — was considered and rejected. Each would need
a registered schema, a projector, an upcaster path and a row in the §E27 audit
table, and every one of them would carry the same three fields. The action is
*data about* the transition, not a different kind of fact, and a single event
type with a validated ``action`` keeps the state machine readable in one place
instead of spread across seven payload classes.

The deliberate exception is ``assign``: ``work_order_assigned`` already exists,
has carried the §15.3 ranking inputs since the catalog was written, and is bound
by the frontend's evidence trail. Assignment therefore stays its own event and
``workflow.assignment`` owns it — this module refuses the action rather than
duplicating it, so there is never a second way to assign.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.closure.reports import record_complaint_closure
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import (
    CLOSURE_GATED_ACTIONS,
    WORK_ORDER_TRANSITIONS,
    EntityType,
    WorkOrderAction,
    closure_verification_passed,
)
from nemesis.events.store import EventStore
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.workflow.errors import (
    IllegalTransitionError,
    WorkflowConflictError,
    WorkflowValidationError,
    WorkOrderNotFoundError,
)

log = get_logger(__name__)

#: ``assign`` is reachable only through ``workflow.assignment``. See the module
#: docstring: it has its own event, and two ways to assign would mean two
#: different payloads describing one decision.
ACTIONS_OWNED_ELSEWHERE: frozenset[WorkOrderAction] = frozenset({WorkOrderAction.ASSIGN})

#: Actions a caller must explain. Not "the destructive ones" — the ones where a
#: later reader's first question is *why*. Closing a job and returning it to a
#: crew are both ordinary; doing either without a sentence makes the evidence
#: trail a list of state changes with no story, which is the §6.1 objection.
ACTIONS_REQUIRING_REASON: frozenset[WorkOrderAction] = frozenset(
    {
        WorkOrderAction.RETURN_FOR_REWORK,
        WorkOrderAction.DISPUTE,
        WorkOrderAction.REOPEN,
    }
)

MAX_REASON_LENGTH = 2000

#: Phase 15. Actions whose effect on a *report* has to be recorded, and the
#: ``complaint_closure_recorded`` outcome each produces.
#:
#: **``close`` is ``closed_by_department`` and not ``confirmed``**, which is the
#: §44 distinction appearing where it is easiest to lose: a department closing a
#: job itself is neither a citizen confirmation nor an expired window, and
#: mapping it onto either would make a third kind of closure invisible to every
#: reader. ``events.catalog.COMPLAINT_CLOSURE_OUTCOMES`` holds the mapping to a
#: status and the argument.
#:
#: The other four actions are absent on purpose. ``assign``, ``start`` and
#: ``submit_for_verification`` move work inside a department and say nothing to
#: a citizen that the work order's own status does not; ``dispute`` and the
#: citizen's confirmation are appended by ``closure.confirmation``, which has
#: the reporter's answer in hand and records *which* citizen said what.
#: ``return_for_rework`` is deliberately silent too: a report that says
#: "resolved" because the photographs passed, and then goes quiet while a crew
#: is sent back, is honest — the closure was recorded and nothing has
#: un-recorded it, and telling forty citizens their repair was un-fixed every
#: time a supervisor rejects a photograph would be noise about an internal step.
COMPLAINT_OUTCOME_FOR_ACTION: dict[WorkOrderAction, str] = {
    WorkOrderAction.CLOSE: "closed_by_department",
    WorkOrderAction.REOPEN: "reopened",
}


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """What happened, for the handler to render and the log to have recorded."""

    work_order_id: uuid.UUID
    action: str
    from_status: str
    to_status: str
    occurred_at: datetime
    event_sequence: int


async def load(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> WorkOrder:
    """One work order, or ``WorkOrderNotFoundError``.

    Tenant predicate in the statement rather than relying on the context var:
    ``tenancy.guard`` requires it, and a primary key is not a tenant boundary.
    """
    row = (
        await session.execute(
            select(WorkOrder).where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise WorkOrderNotFoundError(
            f"no work order {work_order_id} in this tenant. A row belonging to another "
            f"tenant reports the same way, deliberately — a 404 that differs from a 403 "
            f"tells a caller their guess was right."
        )
    return row


def target_status(action: WorkOrderAction, *, current_status: str) -> str:
    """The status ``action`` produces from ``current_status``, or raise.

    Pure, so the kanban can ask "which buttons should this card show" with the
    same function that refuses the request — a UI that offers a move the API
    will reject is a UI that teaches its users not to trust it.

    This is the legality check alone. ``check`` adds the routing rule that
    assignment is taken elsewhere; ``workflow.assignment`` wants the legality
    without that rule, because it *is* the elsewhere.
    """
    try:
        legal_from, result = WORK_ORDER_TRANSITIONS[action]
    except KeyError:  # pragma: no cover - the enum makes this unreachable
        raise WorkflowValidationError(f"unknown work order action {action!r}") from None
    if current_status not in legal_from:
        raise IllegalTransitionError(
            action=action.value, current=current_status, legal_from=legal_from
        )
    return result


def check(action: WorkOrderAction, *, current_status: str) -> str:
    """``target_status``, plus the rule that assignment is not taken here."""
    if action in ACTIONS_OWNED_ELSEWHERE:
        raise WorkflowValidationError(
            f"{action.value!r} is not taken through the transition route; it has its own "
            f"event and its own endpoint (POST /work-orders/{{id}}/assignment), because "
            f"§15.3 requires the ranking inputs to be recorded with the decision."
        )
    return target_status(action, current_status=current_status)


def available(current_status: str) -> tuple[str, ...]:
    """The actions legal from ``current_status``, for a client to render.

    Includes ``assign`` when it is legal, even though this module refuses it:
    the question being answered is "what can be done to this job", and an answer
    that omitted assignment because of an internal routing decision would be
    wrong about the domain in order to be right about the code layout.
    """
    return tuple(
        sorted(
            action.value
            for action, (legal_from, _) in WORK_ORDER_TRANSITIONS.items()
            if current_status in legal_from
        )
    )


async def transition(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    action: WorkOrderAction,
    actor_id: uuid.UUID | None,
    actor_label: str,
    reason: str | None = None,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> TransitionResult:
    """Append the transition and materialise what it implies.

    Everything in the caller's transaction — the event, the projection, the
    outbox row — because §9.1 requires the state change and its event to commit
    together, and a kanban card that moved without an event is a status somebody
    edited.

    **Not idempotent by key, and that is the honest shape.** ``start`` twice is
    an illegal transition the second time (``in_progress`` is not in its ``from``
    set), so the state machine already rejects the duplicate; an idempotency key
    derived from the action would instead make the second call *succeed
    silently*, which is a worse answer for a double-clicked button because the
    operator learns nothing. A caller that genuinely needs replay safety across
    a network retry sends the same ``correlation_id`` and reads the 409.
    """
    cleaned = (reason or "").strip()
    if action in ACTIONS_REQUIRING_REASON and not cleaned:
        raise WorkflowValidationError(
            f"{action.value!r} requires a reason. This transition is the one a citizen, "
            f"a contractor or an auditor asks about later, and §6.1's rule is prove, "
            f"don't log — a state change with no stated cause cannot be answered."
        )
    if len(cleaned) > MAX_REASON_LENGTH:
        raise WorkflowValidationError(
            f"reason is {len(cleaned)} characters; the limit is {MAX_REASON_LENGTH}"
        )

    order = await load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    from_status = order.status
    cluster_id = order.complaint_cluster_id
    to_status = check(action, current_status=from_status)

    # Phase 15's gate clause, enforced in the state machine. See
    # `domain.lifecycle.CLOSURE_GATED_ACTIONS` on why `close` and nothing else,
    # and `closure_verification_passed` on why the predicate is a function
    # shared with `closure.verification` rather than a condition written twice.
    #
    # Read from the projected columns, which is safe for exactly one reason:
    # they are written only by `projections.writer`, which
    # `scripts/check_closure_verification.py` enforces the same way
    # `check_work_order_status.py` enforces it for `status`.
    if action.value in CLOSURE_GATED_ACTIONS and not closure_verification_passed(
        ssim_passed=order.ssim_passed, perceptual_hash_matched=order.perceptual_hash_matched
    ):
        raise WorkflowConflictError(
            f"work order {work_order_id} cannot be closed: "
            + (
                "no before/after verification has been recorded for it. §21.2's rule is "
                "that a closure is admitted by a structural comparison of the two "
                "photographs, not by a department asserting one — submit the pair for "
                "verification first."
                if order.ssim_passed is None
                else (
                    "its recorded verification did not pass"
                    + (
                        " — the after photograph is the before photograph"
                        if order.perceptual_hash_matched
                        else f" (score {order.ssim_score}, threshold {order.ssim_threshold})"
                    )
                    + ". Re-photograph the completed work and verify again."
                )
            )
            + " This is the Phase 15 gate clause and there is no override: the status "
            "column is written from the log by one projector."
        )

    # Read out of the ORM instance before the projection write replaces the row
    # underneath it, and drop it from the identity map for the reason
    # `trust.review.decide` gives: a stale instance handed to the next `load` in
    # this session would still report the old status.
    session.expunge(order)

    moment = now or datetime.now(tz=UTC)
    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="work_order_transitioned",
        payload={
            "from_status": from_status,
            "to_status": to_status,
            "action": action.value,
            "reason": cleaned or None,
            "actor_id": str(actor_id) if actor_id else None,
            "actor_label": actor_label,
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

    # Phase 15. Two of these actions change what a *citizen* sees, so they are
    # recorded on each report's own chain as well as on the job's — the
    # chain-per-entity rule `events.catalog` states at
    # `complaint_closure_recorded`. Done here rather than in the API or in the
    # closure package because there is more than one route to a closed job and a
    # route that forgot would leave forty reports saying "resolved" about work
    # the department closed weeks ago.
    outcome = COMPLAINT_OUTCOME_FOR_ACTION.get(action)
    if outcome is not None:
        await record_complaint_closure(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            work_order_id=work_order_id,
            outcome=outcome,
            actor_id=actor_id,
            correlation_id=correlation_id,
            now=moment,
        )

    metrics.work_order_transitions_total.labels(action=action.value, to_status=to_status).inc()
    log.info(
        "work_order_transitioned",
        work_order_id=str(work_order_id),
        action=action.value,
        from_status=from_status,
        to_status=to_status,
        actor=actor_label,
    )
    return TransitionResult(
        work_order_id=work_order_id,
        action=action.value,
        from_status=from_status,
        to_status=to_status,
        occurred_at=moment,
        event_sequence=event.sequence,
    )


__all__ = [
    "ACTIONS_OWNED_ELSEWHERE",
    "ACTIONS_REQUIRING_REASON",
    "MAX_REASON_LENGTH",
    "TransitionResult",
    "available",
    "check",
    "load",
    "target_status",
    "transition",
]
