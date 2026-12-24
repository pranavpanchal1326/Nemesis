"""Lifecycle states — the one enumeration that is deliberately *not* tenant data.

The program plan is emphatic that anything a customer could plausibly want
different must be configuration, and the critique log's first defect is a
hardcoded domain model. So an enum in source needs a justification, not a
convention.

The line drawn here: **what a complaint is about is tenant data; what stage it
has reached is platform structure.** A campus renames "pothole" to "elevator
fault" and adds fifteen categories of its own — that is Phase 5 taxonomy, and
nothing in this file constrains it. But "verified", "clustered", "scored",
"pending_verification" are the stages of the pipeline this product *is*. Each
one has code that runs at it, an event that produces it, and a projector that
applies it. A tenant cannot add a stage without new code, so pretending the set
is configurable would be a lie told in JSON.

The consequence is accepted honestly: adding a state is a migration plus an
upcaster, which is the correct cost for changing the shape of the pipeline.

These are ``StrEnum``, so they compare equal to the strings stored in the
database and serialise into event payloads without a conversion step that
somebody would eventually forget on one code path.
"""

from __future__ import annotations

from enum import StrEnum


class ComplaintStatus(StrEnum):
    """§9.2 complaint lifecycle."""

    SUBMITTED = "submitted"
    VERIFYING = "verifying"
    CLASSIFIED = "classified"
    #: Reached when the classifier is unavailable (§24.2). A degraded pipeline
    #: parks the report for human review; it never drops it, and it never
    #: guesses a category that would then be indistinguishable from a confident
    #: one downstream.
    PENDING_CLASSIFICATION = "pending_classification"
    CLUSTERED = "clustered"
    SCORED = "scored"
    ROUTED = "routed"
    IN_PROGRESS = "in_progress"
    PENDING_VERIFICATION = "pending_verification"
    RESOLVED = "resolved"
    CLOSED = "closed"
    DISPUTED = "disputed"
    FLAGGED = "flagged"


class WorkOrderStatus(StrEnum):
    """§9.2 work order lifecycle."""

    CREATED = "created"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    PENDING_VERIFICATION = "pending_verification"
    CLOSED = "closed"
    DISPUTED = "disputed"


#: Work-order statuses that mean the job is finished. Everything else is live work.
#:
#: **Expressed as the terminal set rather than the open set, deliberately.** An
#: allowlist of open statuses silently excludes any status added later, and the
#: consequences of excluding one are concrete: Phase 12's routing would open a
#: *second* work order for an incident that already has a live job — duplicated
#: dispatch, two crews, one pothole — and the §27.2 sweep would stop escalating
#: it. A denylist fails the other way: a new status counts as open until somebody
#: says otherwise, which at worst delays creating a job an operator can see is
#: missing.
#:
#: **Here rather than in `routing`, because two packages need it and the cycle is
#: real.** `routing.work_orders` asks "does this incident already have a live
#: job" and `sla.sweep` asks "is this job still worth escalating"; routing also
#: imports `sla.compute` to assign a deadline. With the constant in `routing`
#: that closed a genuine import cycle — caught at collection time by the test
#: suite. Which statuses are terminal is a fact about the lifecycle, not about
#: either caller.
WORK_ORDER_TERMINAL_STATUSES: tuple[str, ...] = (WorkOrderStatus.CLOSED.value,)


#: Work-order actions that §21.2's verification gates — Phase 15.
#:
#: **``close`` and nothing else, and the absences are the argument.**
#: ``dispute`` is not gated, because a citizen disputing an unverified closure
#: is exactly the case §3.1 step 4 is about and refusing it would restore the
#: thing the product exists to remove. ``return_for_rework`` is not gated,
#: because sending a job back is what a supervisor does when the evidence is
#: *bad*. ``submit_for_verification`` is not gated, because it is what triggers
#: the verification — §21.2's order is "department marks the work resolved →
#: triggers request for before/after photo pair", and gating the trigger on its
#: own result is a loop with no entrance.
#:
#: Here rather than in ``nemesis.closure`` because ``workflow.transitions``
#: enforces it and must not import an application package that imports it back.
CLOSURE_GATED_ACTIONS: frozenset[str] = frozenset({"close"})


def closure_verification_passed(
    *, ssim_passed: bool | None, perceptual_hash_matched: bool | None
) -> bool:
    """Whether a work order's recorded §21.2 verification admits a closure.

    **One definition, two enforcement points, and that is why it is a function
    here rather than a condition written twice.** ``workflow.transitions``
    refuses the ``close`` action with it and
    ``closure.verification.require_verified`` refuses a confirmation request
    with it. Two hand-written conditions would eventually disagree, and the one
    that disagreed in the permissive direction would be the Phase 15 gate clause
    quietly ceasing to hold on one of the two paths to a closed job.

    ``None`` for ``ssim_passed`` means no verification has been attempted, which
    is a different refusal from one that was attempted and failed — the callers
    say which, because "you have not submitted photographs" and "your
    photographs did not show a repair" send a crew to different places.

    Both signals, and the hash check is not redundant: a resubmitted photograph
    is currently recorded with ``passed: false`` as well, so ``ssim_passed``
    alone would be sufficient *today*. Reading both means a future payload that
    recorded a passing score alongside a hash match could not reach a closed
    job through either path.
    """
    return ssim_passed is True and perceptual_hash_matched is not True


class EntityType(StrEnum):
    """What an event's ``entity_id`` refers to.

    A closed set because the hash chain is per entity: a value not listed here
    has no chain head table row, no projector, and no verification path, so
    accepting one would create history nobody can verify.
    """

    COMPLAINT = "complaint"
    COMPLAINT_CLUSTER = "complaint_cluster"
    WORK_ORDER = "work_order"
    CONTRACTOR = "contractor"
    BUDGET = "budget"
    ADMIN_ACTION = "admin_action"
    TENANT = "tenant"
    #: Degradations and integrity findings belong to the deployment, not to any
    #: complaint. Giving them their own chain keeps a noisy dependency outage
    #: from interleaving into the history of an unrelated citizen report.
    SYSTEM = "system"


class DegradationFallback(StrEnum):
    """What a pipeline stage did instead of its job (§24.2).

    Here rather than in ``nemesis.pipeline`` because a *projector* branches on
    it, and the projection layer must not depend on the orchestration layer —
    the dependency direction is domain ← projections ← pipeline, and a projector
    that imported a Celery module would drag the broker into replay.

    Each member is a distinct operational outcome, not a severity ranking:

    ``PENDING_CLASSIFICATION``
        §24.2 by name. The classifier is unavailable, so the report is parked
        for manual review with a status that says so. It is never lost and it
        never receives a guessed category, which downstream would be
        indistinguishable from a confident one.
    ``HALTED_FOR_REVIEW``
        A stage that cannot be skipped failed — the safety fail-safe being the
        one that matters. Proceeding would mean scoring a report the danger
        check never saw, so the pipeline stops and a human is the next step.
    ``SKIPPED_STAGE``
        The stage is optional and its absence only reduces information. EXIF
        cross-check is the example: §11.1 already treats absent EXIF as reduced
        trust rather than as a rejection, so an unavailable checker lands in
        the same place the missing-metadata case already does.
    """

    PENDING_CLASSIFICATION = "pending_classification"
    HALTED_FOR_REVIEW = "halted_for_review"
    SKIPPED_STAGE = "skipped_stage"


class AssigneeType(StrEnum):
    STAFF = "staff"
    CONTRACTOR = "contractor"


class MilestoneStage(StrEnum):
    START = "start"
    MID = "mid"
    COMPLETE = "complete"


class EvidenceUploadState(StrEnum):
    """What became of a crew's photograph between the phone and the job (ADR-0083)."""

    PENDING = "pending"
    RECORDED = "recorded"
    REFUSED = "refused"


class EvidenceRefusal(StrEnum):
    """Why a photograph did not become evidence. A key; the browser owns the words."""

    #: The file is not a picture the redactor can read. Taking it again helps.
    UNREADABLE = "unreadable"
    #: The job left the statuses evidence is recorded in while this waited.
    JOB_MOVED_ON = "job_moved_on"
    #: No worker processed it within the time the sweep allows.
    NOT_PROCESSED = "not_processed"


class NotificationChannel(StrEnum):
    """§21.1's fallback chain, as a closed set.

    Closed for the reason ``MilestoneStage`` is closed and a taxonomy key is
    not: a channel is a *transport this deployment implements*, with a provider
    in ``closure.notifications`` behind it. Accepting an arbitrary string would
    let a tenant configure a chain whose first two hops silently do nothing,
    which is worse than refusing the configuration.

    Here rather than in ``policy.documents`` because both a policy body and an
    ORM model name it, and ``db.models`` must not import the policy layer — the
    dependency order is domain ← db.models ← policy.

    ``SMS`` is registered and **deliberately not implemented**: §21.1 marks it
    ROADMAP and this phase ships no gateway. It is in the set so that the chain
    a tenant configures is the chain the blueprint describes, and so its absence
    surfaces as a recorded ``unavailable`` attempt on the delivery record rather
    than as a channel nobody can name.
    """

    PUSH = "push"
    SMS = "sms"
    IN_APP = "in_app"


class ClosureOutcome(StrEnum):
    """What a citizen did with a verified closure, or what silence did (§21.2).

    **``AUTO_CONFIRMED`` is a member rather than a boolean on ``CONFIRMED``**,
    because §44 requires the two to stay distinguishable in the API, the UI and
    the contractor's computed rating — and a distinction carried by a nullable
    flag beside a status is a distinction one ``WHERE outcome = 'confirmed'``
    away from being lost. The event payload carries ``auto_confirmed``
    explicitly for the same reason; this is the projection of it.

    ``SUPERSEDED`` is what a window becomes when the work order is verified
    again — a returned-for-rework job that comes back produces a second
    confirmation request, and the first must stop being answerable without
    being deleted, because *"the citizen was asked and the question was
    withdrawn"* is a fact about the city's conduct.
    """

    PENDING = "pending"
    CONFIRMED = "confirmed"
    AUTO_CONFIRMED = "auto_confirmed"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"


#: Outcomes that mean the citizen has been answered and the window is over.
#: The *terminal* set, for the reason ``WORK_ORDER_TERMINAL_STATUSES`` is
#: expressed that way: the auto-confirm sweep selects the complement, and a new
#: outcome that the sweep kept re-answering would mean a citizen receiving the
#: same question forever.
CLOSURE_TERMINAL_OUTCOMES: tuple[str, ...] = (
    ClosureOutcome.CONFIRMED.value,
    ClosureOutcome.AUTO_CONFIRMED.value,
    ClosureOutcome.DISPUTED.value,
    ClosureOutcome.SUPERSEDED.value,
)


class NotificationState(StrEnum):
    """How far down §21.1's chain a notification got.

    ``EXHAUSTED`` is not an error state the pipeline reacts to. §21.1's
    requirement is that *a notification failure never blocks a work order*, so
    the chain ending with nothing delivered is recorded, counted, and otherwise
    ignored by the closure path — which is exactly what the Phase 15 gate
    checks by breaking every channel and closing a job anyway.
    """

    PENDING = "pending"
    DELIVERED = "delivered"
    EXHAUSTED = "exhausted"


class WorkOrderAction(StrEnum):
    """What a human (or Phase 15's closure loop) can *do* to a work order.

    **The action vocabulary is separate from the status vocabulary, and that
    separation is the point.** A status answers "where is this job"; an action
    answers "what was decided". Two different actions can land on the same
    status — ``return_for_rework`` and ``reopen`` both produce ``in_progress``
    — and collapsing them would make the log unable to distinguish a supervisor
    rejecting the evidence from a citizen's dispute being upheld. Those are the
    same column and very different facts about a department.

    Here rather than in ``nemesis.workflow`` for the reason
    ``WORK_ORDER_TERMINAL_STATUSES`` gives: ``events.catalog`` validates a
    transition payload against this vocabulary and must not import an
    application package, and ``projections.handlers`` applies the resulting
    status. Both sit *below* workflow in the dependency order.
    """

    ASSIGN = "assign"
    START = "start"
    SUBMIT_FOR_VERIFICATION = "submit_for_verification"
    RETURN_FOR_REWORK = "return_for_rework"
    CLOSE = "close"
    DISPUTE = "dispute"
    REOPEN = "reopen"


#: The work-order state machine: action → (statuses it may be taken from, the
#: status it produces).
#:
#: **This table is the Phase 14 gate clause "no status is directly editable",
#: expressed as data.** A transition that is not a key here cannot be requested;
#: a transition from a status not in its ``from`` set is refused with the set
#: named. ``scripts/check_work_order_status.py`` then proves the other half —
#: that no module outside the projection writer assigns ``WorkOrder.status`` at
#: all — so the only route from one status to the next is an appended event
#: replayed through a projector.
#:
#: **Reassignment is legal and is not a status change.** ``assign`` is listed
#: from ``assigned`` and ``in_progress`` as well as ``created``, because a crew
#: going sick mid-job is ordinary and the alternative — closing the order and
#: opening another — would detach the new job from the citizen's report and from
#: the SLA clock that started when they filed it.
#:
#: **Two actions are deliberately absent.** There is no ``hold``: an ``on_hold``
#: status would be a migration, an extra kanban column, and a place for work to
#: be parked out of the §27.2 escalation sweep's sight, which is how a breach
#: becomes invisible. And ``reopen`` is not offered from ``closed``, only from
#: ``disputed``: Phase 15 owns the closure loop, and reopening a job the citizen
#: already confirmed is a decision that needs the confirmation window's evidence
#: in front of it rather than a button in a triage queue.
WORK_ORDER_TRANSITIONS: dict[WorkOrderAction, tuple[frozenset[str], str]] = {
    WorkOrderAction.ASSIGN: (
        frozenset(
            {
                WorkOrderStatus.CREATED.value,
                WorkOrderStatus.ASSIGNED.value,
                WorkOrderStatus.IN_PROGRESS.value,
            }
        ),
        WorkOrderStatus.ASSIGNED.value,
    ),
    WorkOrderAction.START: (
        frozenset({WorkOrderStatus.ASSIGNED.value}),
        WorkOrderStatus.IN_PROGRESS.value,
    ),
    WorkOrderAction.SUBMIT_FOR_VERIFICATION: (
        frozenset({WorkOrderStatus.IN_PROGRESS.value}),
        WorkOrderStatus.PENDING_VERIFICATION.value,
    ),
    WorkOrderAction.RETURN_FOR_REWORK: (
        frozenset({WorkOrderStatus.PENDING_VERIFICATION.value}),
        WorkOrderStatus.IN_PROGRESS.value,
    ),
    WorkOrderAction.CLOSE: (
        frozenset({WorkOrderStatus.PENDING_VERIFICATION.value}),
        WorkOrderStatus.CLOSED.value,
    ),
    WorkOrderAction.DISPUTE: (
        frozenset(
            {
                WorkOrderStatus.PENDING_VERIFICATION.value,
                WorkOrderStatus.CLOSED.value,
            }
        ),
        WorkOrderStatus.DISPUTED.value,
    ),
    WorkOrderAction.REOPEN: (
        frozenset({WorkOrderStatus.DISPUTED.value}),
        WorkOrderStatus.IN_PROGRESS.value,
    ),
}
