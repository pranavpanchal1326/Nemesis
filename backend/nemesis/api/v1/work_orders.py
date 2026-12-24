"""The §15 department workflow surface — the triage queue and everything on a card.

**Every route here narrows in the handler, and the Phase 13 CI checker requires
it.** ``requires("work_orders:read")`` answers "does this session hold the
permission anywhere"; the handler then either loads the row and calls
``authorize`` against ``identity.resources.work_order_resource``, or — for the
lists — passes ``decisions.visible`` into the query as a SQL condition. The
Phase 14 gate clause is that *a work order's full evidence trail is scoped
correctly to every role that can see it*, and a work order is the one resource
all five scope kinds reach: department, zone, taxonomy, contractor, and
``self`` for the crew member it is assigned to.

**The money in every response is a decimal string.** The columns are
``NUMERIC``, the service layer works in ``Decimal``, and a JSON number here
would re-introduce the floating-point error the whole path exists to avoid —
one layer out, where §17.2's variance is actually read.

**Fund release is SIMULATED and says so in the response body**, not only in the
documentation: ``FundReleaseResponse.simulated`` is always ``true`` and the
event behind it is called ``fund_release_simulated``. §44 requires the
distinction to survive into the API, and a field a client must read is harder to
lose than a sentence in a schema description.

**Bulk operations run row by row, each in a savepoint, each authorized
separately.** A bulk endpoint that checked the permission once and then looped
would be the Phase 13 gate's exact failure at fifty times the blast radius, and
one that ran in a single transaction would lose forty-nine legal moves to one
illegal one. The response reports every row's outcome.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.api.deps import ConfigDep, SessionDep
from nemesis.api.errors import (
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_422_UNPROCESSABLE,
    PROBLEM_BASE,
    ProblemDetailError,
)
from nemesis.api.identity_deps import PrincipalDep, requires, translate
from nemesis.api.uploads import store_upload
from nemesis.closure import confirmation, verification
from nemesis.closure.errors import (
    ClosureConflictError,
    ClosureError,
    ClosureValidationError,
)
from nemesis.db.models.closure import ClosureConfirmation
from nemesis.db.models.complaint import Complaint
from nemesis.db.models.event import Event, EventChainHead
from nemesis.db.models.organisation import Department
from nemesis.db.models.work_order import WorkOrder
from nemesis.db.session import session_scope
from nemesis.domain.lifecycle import (
    AssigneeType,
    EntityType,
    MilestoneStage,
    WorkOrderAction,
    WorkOrderStatus,
)
from nemesis.identity import decisions
from nemesis.identity.errors import IdentityError
from nemesis.identity.resources import (
    complaint_visibility_condition,
    work_order_resource,
    work_order_visibility_condition,
)
from nemesis.identity.scopes import Principal
from nemesis.ingest.media import MediaStore
from nemesis.observability.logging import get_correlation_id
from nemesis.policy.resolver import RESOLVER
from nemesis.workflow import (
    assignment,
    budget,
    distribution,
    evidence,
    milestones,
    queue,
    transitions,
    views,
)
from nemesis.workflow.errors import (
    AssignmentError,
    BudgetError,
    SavedViewError,
    WorkflowConflictError,
    WorkflowError,
    WorkflowValidationError,
    WorkOrderNotFoundError,
)
from nemesis.workflow.tasks import dispatch_evidence

router = APIRouter(prefix="/work-orders", tags=["work orders", "workflow"])

WORK_ORDER_ENTITY: Final = EntityType.WORK_ORDER.value

#: The whole chain of one work order fits on one screen by design — a job with
#: more than this many events is an incident somebody should be reading in the
#: event store, not paging through a card.
TRAIL_MAX_LIMIT: Final = 200

#: How many ids one bulk call may carry. Fifty is the size of a kanban column a
#: human has actually selected, and the cap exists because each row is a
#: separate transaction and a separate authorization decision: a thousand-id
#: request is a background job, which this is not.
BULK_MAX_IDS: Final = 50


class ApiModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class RequestModel(ApiModel):
    """A request body, with unknown fields **refused** rather than dropped.

    Pydantic ignores extras by default and the rest of this API lives with
    that. Here it would be a quiet hazard, because the field a client is most
    likely to invent is the one the Phase 14 gate forbids: a request that
    carried ``selection_rank: 1`` and got a 201 back would leave the client
    believing it had chosen the rank, while the log recorded the ranking's own
    number. Refusing the field says plainly that the server decides.

    The same argument covers a status field on a transition request and a rate
    on a budget line, so it is the base for every request body in this router
    rather than a special case on one of them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")


# ---------------------------------------------------------------------------
# Representations
# ---------------------------------------------------------------------------


class ClosureVerificationRequest(RequestModel):
    """Two content addresses, and nothing that could assert a verdict.

    Both must resolve to **redacted** artefacts in this tenant — the same floor
    ``MilestoneRequest`` enforces, for the same §22.1 reason. The comparison
    therefore runs on blurred photographs, which is stated in
    ``closure.verification._redacted_bytes`` along with what it costs.
    """

    before_media_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    after_media_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ClosureVerificationResponse(ApiModel):
    """The verdict and every number behind it.

    The measurements are returned rather than only the boolean, because the
    first thing an officer looking at a refusal asks is *how close was it* —
    and a verdict a department cannot interrogate is one it will route around.
    """

    work_order_id: uuid.UUID
    passed: bool
    #: ``no_structural_change`` or ``photograph_resubmitted``. A stable key, not
    #: a sentence: §19's rule is that the browser owns the words.
    failure_reason: str | None
    #: The **lowest-scoring region** of the 4x4 comparison grid, not the frame
    #: mean. See ``closure.imaging``: a patched pothole covers a few per cent of
    #: a street photograph and a frame mean dilutes it to noise.
    ssim_score: float
    ssim_frame_mean: float | None
    ssim_threshold: float
    comparison_regions: int
    perceptual_hash_matched: bool
    perceptual_hash_distance: int | None
    perceptual_hash_floor: int
    policy_version: str
    #: How many citizen reports this one closure answered. The number that makes
    #: §3.1's argument concrete for a city.
    resolved_complaints: int
    confirmation_window_hours: int | None
    confirmation_expires_at: str | None
    confirmation_channel: str | None
    reporters_asked: int


class ClosureRecord(ApiModel):
    """The §21.2 record for one job, for an officer or an auditor."""

    work_order_id: uuid.UUID
    status: str
    verified_at: str | None
    ssim_score: float | None
    ssim_threshold: float | None
    ssim_passed: bool | None
    perceptual_hash_matched: bool | None
    perceptual_hash_distance: int | None
    confirmation_requested_at: str | None
    confirmation_window_hours: int | None
    confirmation_channel: str | None
    #: ``citizen_confirmed`` | ``auto_unconfirmed`` | ``department_closed`` |
    #: ``None``. A three-valued field, never a boolean, because §44 requires the
    #: distinction to survive into the API — and each value says *who* decided,
    #: which is the part a collapsed `confirmed: true` throws away.
    confirmation_kind: str | None
    closed_at: str | None
    dispute_reason: str | None
    disputed_at: str | None
    reporters_asked: int
    #: Confirmation outcome → how many reporters landed on it. The raw spread,
    #: so a job closed by one citizen out of forty is visibly that rather than
    #: a tick.
    outcomes: dict[str, int]


class QueueCard(ApiModel):
    """One card. Severity and report count are the *incident's*, not one report's."""

    work_order_id: uuid.UUID
    cluster_id: uuid.UUID
    status: str
    #: What may be done to it from here, so a board does not offer a move the
    #: API will refuse. Computed from the same table that enforces it.
    available_actions: list[str]
    department_id: uuid.UUID | None
    department_code: str | None
    assigned_to_type: str | None
    assigned_to_id: uuid.UUID | None
    category: str | None
    ward: str | None
    severity: float | None
    report_count: int
    first_reported: str
    sla_deadline: str | None
    sla_response_deadline: str | None
    sla_escalate_at: str | None
    sla_escalated_at: str | None
    #: Seconds until the resolution deadline; negative once breached. Computed
    #: server-side so every client's countdown badge agrees with the sweep that
    #: will actually escalate it — a browser clock is not a shared clock.
    seconds_to_deadline: int | None
    overdue: bool
    budgeted_cost: str | None
    actual_cost: str | None
    fund_released: bool
    milestone_stage: str | None
    created_at: str
    updated_at: str


class QueuePage(ApiModel):
    items: list[QueueCard]
    total: int
    limit: int
    offset: int
    sort: str
    #: The instant the countdowns were computed against. A client that renders a
    #: badge from its own clock and a server that escalates from this one will
    #: disagree by the client's skew, and the §27.2 argument a department has is
    #: with the server.
    as_of: str


class UnroutedComplaint(ApiModel):
    complaint_id: uuid.UUID
    category: str | None
    ward: str | None
    severity_score: float | None
    cluster_id: uuid.UUID | None
    reported_at: str


class UnroutedPage(ApiModel):
    items: list[UnroutedComplaint]
    total: int
    limit: int
    offset: int


class TrailEntry(ApiModel):
    """One event on the work order's own hash chain."""

    sequence: int
    event_type: str
    occurred_at: str
    payload: dict[str, Any]
    event_hash: str


class WorkOrderDetail(ApiModel):
    """The card, its chain, and the reports behind the incident."""

    card: QueueCard
    #: Chain head sequence and hash, so a reader can verify the trail they were
    #: shown is the whole trail. Returned separately from the last entry's hash
    #: for the reason ``complaints.get_complaint_history`` gives: the two differ
    #: exactly when the history did not fit in one page.
    chain_sequence: int
    chain_head_hash: str
    trail: list[TrailEntry]
    complaint_ids: list[uuid.UUID]
    budget_lines: list[dict[str, Any]]
    spend_lines: list[dict[str, Any]]
    spend_deviation_fraction: float | None
    spend_within_tolerance: bool | None
    invoice_ref: str | None
    budget_currency: str | None
    rate_card_version: str | None
    milestones: list[dict[str, Any]]
    #: SIMULATED (§44). See ``FundReleaseResponse``.
    fund_release_amount: str | None
    fund_released_at: str | None
    last_action: str | None
    last_action_reason: str | None
    last_action_at: str | None


class TransitionRequest(RequestModel):
    action: WorkOrderAction
    reason: str | None = Field(default=None, max_length=transitions.MAX_REASON_LENGTH)


class TransitionResponse(ApiModel):
    work_order_id: uuid.UUID
    action: str
    from_status: str
    to_status: str
    available_actions: list[str]
    occurred_at: str


class BulkTransitionRequest(RequestModel):
    work_order_ids: list[uuid.UUID] = Field(min_length=1, max_length=BULK_MAX_IDS)
    action: WorkOrderAction
    reason: str | None = Field(default=None, max_length=transitions.MAX_REASON_LENGTH)


class BulkOutcome(ApiModel):
    work_order_id: uuid.UUID
    applied: bool
    #: ``None`` when it applied. Otherwise the reason, in the same words the
    #: single-row route would have returned — a bulk call must not be the one
    #: place an operator gets a worse explanation.
    error: str | None = None
    to_status: str | None = None


class BulkTransitionResponse(ApiModel):
    action: str
    applied: int
    refused: int
    outcomes: list[BulkOutcome]


class CandidateResponse(ApiModel):
    contractor_id: uuid.UUID
    name: str
    registration_id: str
    rank: int
    score: float
    open_work_orders: int
    at_workload_cap: bool
    certified: bool
    certification_expires_on: str | None
    rating: float | None
    #: False for every contractor today: ``contractors.computed_rating`` is
    #: written by Phase 17. The candidate is then ranked on workload alone, and
    #: this field is how a client knows not to draw an empty star row.
    rating_available: bool
    notes: list[str]


class CandidateList(ApiModel):
    items: list[CandidateResponse]
    #: The category the ranking was for. ``None`` when the incident's reports
    #: were never classified, in which case no certification could be proved.
    category: str | None
    policy_version: str
    require_valid_certification: bool


class AssignRequest(RequestModel):
    assignee_type: AssigneeType
    assignee_id: uuid.UUID


class AssignResponse(ApiModel):
    work_order_id: uuid.UUID
    assignee_type: str
    assignee_id: uuid.UUID
    #: Where the chosen contractor sat in the ranking **this server computed**,
    #: never a value the client sent. ``None`` for a staff assignment, which has
    #: no ranking.
    selection_rank: int | None
    candidates_considered: int
    status: str


class BudgetLineRequest(RequestModel):
    item_code: str = Field(min_length=1, max_length=63)
    #: A **string**, so the number an officer typed is the number that is
    #: stored. A JSON number cannot represent 0.1 exactly, and this value is
    #: multiplied by a rate and compared against an invoice.
    quantity: str = Field(min_length=1, max_length=32)


class BudgetRequest(RequestModel):
    lines: list[BudgetLineRequest] = Field(min_length=1, max_length=budget.MAX_LINES)
    funding_source: str | None = Field(default=None, max_length=128)
    fiscal_year: str | None = Field(default=None, max_length=16)


class SpendRequest(RequestModel):
    lines: list[BudgetLineRequest] = Field(min_length=1, max_length=budget.MAX_LINES)
    invoice_ref: str | None = Field(default=None, max_length=128)


class BudgetResponse(ApiModel):
    work_order_id: uuid.UUID
    currency: str
    lines: list[dict[str, Any]]
    total: str
    rate_card_version: str


class SpendResponse(ApiModel):
    work_order_id: uuid.UUID
    currency: str
    lines: list[dict[str, Any]]
    total: str
    budgeted_total: str | None
    deviation_fraction: float | None
    within_tolerance: bool
    rate_card_version: str


class MilestoneRequest(RequestModel):
    stage: MilestoneStage
    #: The **redacted** artefact's content address. The quarantine address is a
    #: working handle to an unblurred image and is not accepted anywhere.
    media_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    note: str | None = Field(default=None, max_length=milestones.MAX_NOTE_LENGTH)


class MilestoneResponse(ApiModel):
    work_order_id: uuid.UUID
    stage: str
    media_sha256: str | None


class EvidenceAccepted(ApiModel):
    """A crew's photograph arrived (ADR-0083). It is not evidence yet.

    No hash and no address: the only copy that exists at this moment is the
    unblurred one, and nothing that names it leaves the server (§22.1).
    """

    evidence_id: uuid.UUID
    work_order_id: uuid.UUID
    stage: str
    #: ``pending`` | ``recorded`` | ``refused``. Anything but ``pending`` only on
    #: a repeat of an upload that has already been processed.
    state: str


class FieldStage(ApiModel):
    stage: str
    #: ``null`` when no photograph has been sent for this stage.
    state: str | None
    #: ``unreadable`` | ``job_moved_on`` | ``not_processed``, when refused.
    refusal: str | None


class FieldJob(ApiModel):
    work_order_id: uuid.UUID
    status: str
    category: str | None
    ward: str | None
    first_reported: str
    sla_deadline: str | None
    overdue: bool
    #: The centre of the incident, so a phone can say which job is the near one.
    latitude: float
    longitude: float
    evidence: list[FieldStage]


class FieldJobs(ApiModel):
    """At most three, and never cut short in silence: ``total`` is the real count."""

    items: list[FieldJob]
    total: int
    as_of: str
    crew_member_id: uuid.UUID
    """Who the list is for. A shared phone keeps a photograph back until the
    person who took it is the one signed in, since evidence is recorded as them."""


class FundReleaseRequest(RequestModel):
    justification: str = Field(min_length=1, max_length=2000)


class FundReleaseResponse(ApiModel):
    """**SIMULATED** (§44). Nothing in this system disburses."""

    work_order_id: uuid.UUID
    #: Always ``true``. A field rather than a note, because §44 requires the
    #: distinction to survive into the API and a client that has to read a field
    #: cannot overlook it the way it can overlook a description.
    simulated: bool
    amount: str | None


class ShareResponse(ApiModel):
    contractor_id: uuid.UUID
    name: str | None
    assignments: int
    share: float
    mean_selection_rank: float | None
    times_ranked_first: int
    times_passed_over_top_candidate: int


class DistributionResponse(ApiModel):
    #: What this report covers, said out loud. The surface is tenant-wide while
    #: every other work-order read is scoped to a grant, so a department head
    #: looking at it would otherwise reasonably assume these are their own
    #: department's numbers. §E28's honesty rule: a figure whose scope is not
    #: stated is a figure that will be quoted with the wrong scope. Constant
    #: today; it becomes meaningful when Phase 23's warehouse adds the
    #: per-department cut.
    scope: str = "tenant"
    window_days: int
    since: str
    total_assignments: int
    contractor_assignments: int
    staff_assignments: int
    shares: list[ShareResponse]
    concentration_index: float | None
    concentration_threshold: float
    concentration_warning: bool
    passed_over_fraction: float | None
    policy_version: str


class SavedViewRequest(RequestModel):
    name: str = Field(min_length=1, max_length=views.MAX_NAME_LENGTH)
    filters: dict[str, Any] = Field(default_factory=dict)
    sort: str = queue.SORT_SLA
    is_shared: bool = False
    department_id: uuid.UUID | None = None


class SavedViewResponse(ApiModel):
    id: uuid.UUID
    name: str
    filters: dict[str, Any]
    sort: str
    is_shared: bool
    owner_id: uuid.UUID
    department_id: uuid.UUID | None
    is_own: bool


class SavedViewList(ApiModel):
    items: list[SavedViewResponse]
    allowed_filters: list[str]


# ---------------------------------------------------------------------------
# Lists — the literal paths come first, so "unrouted" is never parsed as an id
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=QueuePage,
    summary="The §15.1 triage queue, scoped to this session's grants",
    dependencies=[Depends(requires("work_orders:read"))],
)
async def list_work_orders(
    principal: PrincipalDep,
    session: SessionDep,
    status_filter: Annotated[
        str | None,
        Query(alias="status", description="One work-order status. Omit for all live work."),
    ] = None,
    include_closed: Annotated[bool, Query()] = False,
    department_id: Annotated[uuid.UUID | None, Query()] = None,
    assigned_to_id: Annotated[uuid.UUID | None, Query()] = None,
    unassigned_only: Annotated[bool, Query()] = False,
    overdue_only: Annotated[bool, Query()] = False,
    sort: Annotated[str, Query(description="'sla' (default) or 'severity'")] = queue.SORT_SLA,
    limit: Annotated[int, Query(ge=1, le=queue.MAX_LIMIT)] = queue.DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> QueuePage:
    """Breached work first, then by deadline, then by severity. See ``workflow.queue``.

    **The scope restriction is in the query, including the count.** A
    department head whose grant covers one unit gets a page of their own rows
    under a total that describes their own rows — the Phase 13 gate clause says
    "including pagination counts" precisely because filtering the page while
    counting everything is the leak that looks like it works.
    """
    allowed = decisions.visible(principal=principal, permission="work_orders:read")
    now = datetime.now(tz=UTC)
    try:
        rows, total = await queue.list_queue(
            session,
            tenant_id=principal.tenant_id,
            status=status_filter,
            open_only=not include_closed,
            department_id=department_id,
            assigned_to_id=assigned_to_id,
            unassigned_only=unassigned_only,
            overdue_only=overdue_only,
            sort=sort,
            limit=limit,
            offset=offset,
            now=now,
            condition=work_order_visibility_condition(
                tenant_id=principal.tenant_id, allowed=allowed, viewer_id=principal.user_id
            ),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return QueuePage(
        items=[_card(row, now=now) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
        sort=sort,
        as_of=now.isoformat(),
    )


@router.get(
    "/mine",
    response_model=FieldJobs,
    summary="The jobs this person is on, for the field screen",
    dependencies=[Depends(requires("work_orders:evidence"))],
)
async def list_my_jobs(
    principal: PrincipalDep, session: SessionDep, response: Response
) -> FieldJobs:
    """Live jobs assigned to this person or to their firm, most urgent first.

    Being assigned narrows the list and does not widen it: the person's evidence
    grant has to cover the job as well, so a job listed here is one whose
    photograph will be accepted.
    """
    allowed = decisions.visible(principal=principal, permission="work_orders:evidence")
    now = datetime.now(tz=UTC)
    jobs, total = await evidence.list_jobs(
        session,
        principal=principal,
        condition=work_order_visibility_condition(
            tenant_id=principal.tenant_id, allowed=allowed, viewer_id=principal.user_id
        ),
        now=now,
    )
    response.headers["Cache-Control"] = "no-store"
    return FieldJobs(
        items=[
            FieldJob(
                work_order_id=job.row.work_order_id,
                status=job.row.status,
                category=job.row.category,
                ward=job.row.ward,
                first_reported=job.row.first_reported.isoformat(),
                sla_deadline=_instant(job.row.sla_deadline),
                overdue=job.row.sla_deadline is not None and job.row.sla_deadline < now,
                latitude=job.latitude,
                longitude=job.longitude,
                evidence=[
                    FieldStage(stage=item.stage, state=item.state, refusal=item.refusal)
                    for item in job.evidence
                ],
            )
            for job in jobs
        ],
        total=total,
        as_of=now.isoformat(),
        crew_member_id=principal.user_id,
    )


@router.get(
    "/unrouted",
    response_model=UnroutedPage,
    summary="Scored complaints that no routing rule matched",
    dependencies=[Depends(requires("work_orders:read"))],
)
async def list_unrouted(
    principal: PrincipalDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=queue.MAX_LIMIT)] = queue.DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> UnroutedPage:
    """The work nobody can see, made visible.

    ``RoutingRules`` has no fallback department on purpose — "a fallback
    department is where misrouted work goes to be ignored" — so a complaint that
    matched no approved rule has no work order and appears on no board. This is
    the surface where that becomes a thing an operator notices in a morning
    rather than in a quarterly review, and the fix is adding the rule that was
    missing.

    Scoped by the *complaint* visibility condition, not the work-order one:
    there is no work order to scope by, which is the whole point. A
    department-scoped grant therefore sees nothing here, because an unrouted
    complaint has no department — stated rather than left to be discovered.
    """
    allowed = decisions.visible(principal=principal, permission="work_orders:read")
    try:
        rows, total = await queue.list_unrouted(
            session,
            tenant_id=principal.tenant_id,
            limit=limit,
            offset=offset,
            condition=complaint_visibility_condition(
                tenant_id=principal.tenant_id, allowed=allowed
            ),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return UnroutedPage(
        items=[
            UnroutedComplaint(
                complaint_id=row.complaint_id,
                category=row.category,
                ward=row.ward,
                severity_score=row.severity_score,
                cluster_id=row.cluster_id,
                reported_at=row.reported_at.isoformat(),
            )
            for row in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/assignment-distribution",
    response_model=DistributionResponse,
    summary="Who gets the work — the §15.3/§17 favouritism surface",
    dependencies=[Depends(requires("work_orders:read"))],
)
async def assignment_distribution(
    principal: PrincipalDep,
    session: SessionDep,
    window_days: Annotated[int | None, Query(ge=1, le=distribution.MAX_WINDOW_DAYS)] = None,
) -> DistributionResponse:
    """Shares, concentration, and how often the top candidate was passed over.

    **Tenant-wide, and that is deliberate — with a consequence stated.** The
    report is read from the event log, where an assignment event carries the
    assignee and the rank and *not* the department the job belonged to. Scoping
    it per department would need either a join back to rows that have since been
    reassigned, or a payload field no event carries. So this route requires
    ``work_orders:read`` **held somewhere** and reports the whole tenant.

    That is the right trade for what the surface is for: a concentration pattern
    that is invisible unless you already know which ward to look in is not an
    audit. It does mean a ward-scoped officer sees tenant-wide assignment
    *counts* — contractor names and totals, no citizen data, no complaint, no
    location — and ``docs/PHASES.md`` carries it as Phase 14's one open clause,
    with Phase 23's warehouse as the place a per-department cut belongs.
    """
    resolved = await RESOLVER.assignment_policy(session, tenant_id=principal.tenant_id)
    try:
        report = await distribution.report(
            session,
            tenant_id=principal.tenant_id,
            window_days=window_days or resolved.body.concentration_window_days,
            concentration_threshold=resolved.body.concentration_warning_index,
            now=datetime.now(tz=UTC),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return DistributionResponse(
        scope="tenant",
        window_days=report.window_days,
        since=report.since.isoformat(),
        total_assignments=report.total_assignments,
        contractor_assignments=report.contractor_assignments,
        staff_assignments=report.staff_assignments,
        shares=[
            ShareResponse(
                contractor_id=share.contractor_id,
                name=share.name,
                assignments=share.assignments,
                share=share.share,
                mean_selection_rank=share.mean_selection_rank,
                times_ranked_first=share.times_ranked_first,
                times_passed_over_top_candidate=share.times_passed_over_top_candidate,
            )
            for share in report.shares
        ],
        concentration_index=report.concentration_index,
        concentration_threshold=report.concentration_threshold,
        concentration_warning=report.concentration_warning,
        passed_over_fraction=report.passed_over_fraction,
        policy_version=resolved.stamp,
    )


@router.get(
    "/views",
    response_model=SavedViewList,
    summary="Saved triage-queue views",
    dependencies=[Depends(requires("work_orders:read"))],
)
async def list_views(principal: PrincipalDep, session: SessionDep) -> SavedViewList:
    """This session's own views, plus the shared ones it may see.

    The shared half is narrowed by the viewer's department grants: a view shared
    with a unit the session has no grant on is not theirs to read, because the
    filters in it name that unit's departments and assignees.
    """
    allowed = decisions.visible(principal=principal, permission="work_orders:read")
    stored = await views.list_for(
        session, tenant_id=principal.tenant_id, viewer_id=principal.user_id
    )
    visible_departments = await _granted_department_ids(
        session, principal=principal, allowed_unrestricted=allowed.unrestricted
    )
    return SavedViewList(
        items=[
            SavedViewResponse(
                id=view.id,
                name=view.name,
                filters=view.filters,
                sort=view.sort,
                is_shared=view.is_shared,
                owner_id=view.owner_id,
                department_id=view.department_id,
                is_own=view.is_own,
            )
            for view in stored
            if view.is_own
            or visible_departments is None
            or (view.department_id is not None and view.department_id in visible_departments)
        ],
        allowed_filters=list(views.ALLOWED_FILTERS),
    )


@router.post(
    "/views",
    response_model=SavedViewResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Save a triage-queue view",
    dependencies=[Depends(requires("work_orders:read"))],
)
async def create_view(
    body: SavedViewRequest, principal: PrincipalDep, session: SessionDep
) -> SavedViewResponse:
    """Save a filter set, for yourself or for one department.

    Guarded by ``work_orders:read`` rather than a permission of its own: a view
    is a bookmark over rows the session can already see, and inventing
    ``views:write`` would add a row to the permission registry that guards no
    new access. The scope check is ``decisions.visible``, which is also what the
    CI checker requires of a route declaring a scopable permission.
    """
    allowed = decisions.visible(principal=principal, permission="work_orders:read")
    if allowed.permits_nothing:  # pragma: no cover - `requires` already refused
        raise ProblemDetailError(
            status_code=HTTP_422_UNPROCESSABLE,
            title="Nothing to save a view over",
            detail="This session can see no work orders, so a view of them would be empty.",
            problem_type=f"{PROBLEM_BASE}/work-order-view-empty-scope",
        )
    try:
        view = await views.create(
            session,
            tenant_id=principal.tenant_id,
            owner_id=principal.user_id,
            name=body.name,
            filters=body.filters,
            sort=body.sort,
            is_shared=body.is_shared,
            department_id=body.department_id,
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return SavedViewResponse(
        id=view.id,
        name=view.name,
        filters=view.filters,
        sort=view.sort,
        is_shared=view.is_shared,
        owner_id=view.owner_id,
        department_id=view.department_id,
        is_own=view.is_own,
    )


@router.delete(
    "/views/{view_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete one of your own saved views",
    dependencies=[Depends(requires("work_orders:read"))],
)
async def delete_view(view_id: uuid.UUID, principal: PrincipalDep, session: SessionDep) -> None:
    """Yours only. See ``workflow.views.remove`` on the known limit."""
    allowed = decisions.visible(principal=principal, permission="work_orders:read")
    if allowed.permits_nothing:  # pragma: no cover - `requires` already refused
        raise _not_found("saved view", view_id)
    if not await views.remove(
        session, tenant_id=principal.tenant_id, view_id=view_id, owner_id=principal.user_id
    ):
        raise _not_found("saved view", view_id)


@router.post(
    "/bulk/transitions",
    response_model=BulkTransitionResponse,
    summary="One action across a selection, row by row",
    dependencies=[Depends(requires("work_orders:transition"))],
)
async def bulk_transition(
    body: BulkTransitionRequest, principal: PrincipalDep, session: SessionDep
) -> BulkTransitionResponse:
    """Apply one action to many work orders, authorizing and committing each.

    **Each row is a savepoint and a separate decision.** The alternatives were
    both wrong: one transaction loses forty-nine legal moves to one illegal one,
    and one permission check for the whole batch is the Phase 13 gate's failure
    at fifty times the blast radius. A row the session may not touch, or that is
    in the wrong status, is refused *in the response* with the reason the
    single-row route would have given.

    Duplicate ids are collapsed first. The same id twice would mean the second
    attempt fails as an illegal transition — a correct refusal to a question
    nobody asked, which reads as a bug in the client's selection logic.
    """
    unique: list[uuid.UUID] = list(dict.fromkeys(body.work_order_ids))
    outcomes: list[BulkOutcome] = []

    for work_order_id in unique:
        try:
            async with session.begin_nested():
                order = await transitions.load(
                    session, tenant_id=principal.tenant_id, work_order_id=work_order_id
                )
                resource = await work_order_resource(
                    session, tenant_id=principal.tenant_id, order=order
                )
                await decisions.authorize(
                    principal=principal, permission="work_orders:transition", resource=resource
                )
                result = await transitions.transition(
                    session,
                    tenant_id=principal.tenant_id,
                    work_order_id=work_order_id,
                    action=body.action,
                    actor_id=principal.user_id,
                    actor_label=_actor_label(principal),
                    reason=body.reason,
                    correlation_id=get_correlation_id(),
                )
        except (WorkflowError, IdentityError) as exc:
            outcomes.append(BulkOutcome(work_order_id=work_order_id, applied=False, error=str(exc)))
            continue
        outcomes.append(
            BulkOutcome(work_order_id=work_order_id, applied=True, to_status=result.to_status)
        )

    applied = sum(1 for outcome in outcomes if outcome.applied)
    return BulkTransitionResponse(
        action=body.action.value,
        applied=applied,
        refused=len(outcomes) - applied,
        outcomes=outcomes,
    )


# ---------------------------------------------------------------------------
# One work order
# ---------------------------------------------------------------------------


@router.get(
    "/{work_order_id}",
    response_model=WorkOrderDetail,
    summary="One work order, with its full evidence trail",
    responses={404: {"description": "Not found"}},
    dependencies=[Depends(requires("work_orders:read"))],
)
async def get_work_order(
    work_order_id: uuid.UUID,
    principal: PrincipalDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=TRAIL_MAX_LIMIT)] = TRAIL_MAX_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> WorkOrderDetail:
    """The card, the chain, and the reports behind the incident.

    **This route is the Phase 14 gate clause.** "A work order's full evidence
    trail is scoped correctly to every role that can see it" — so the row is
    loaded, described by ``work_order_resource``, and the decision is taken
    against *that* before any event is read. The load is tenant-scoped, so the
    worst an out-of-scope caller achieves is a read whose result they never see,
    and the 403 names the permission and nothing about the row.

    The trail is the raw chain, not the citizen-facing shaped ledger
    (``events.disclosure``): the reader here holds an operator grant on this
    specific job, and the §6.1 obligation to a department being asked why their
    work was returned is the whole payload, not a redaction of it.
    """
    order = await _load_authorized(
        session, principal=principal, work_order_id=work_order_id, permission="work_orders:read"
    )

    head = (
        await session.execute(
            select(EventChainHead.sequence, EventChainHead.head_hash).where(
                EventChainHead.tenant_id == principal.tenant_id,
                EventChainHead.entity_type == WORK_ORDER_ENTITY,
                EventChainHead.entity_id == work_order_id,
            )
        )
    ).one_or_none()
    if head is None or int(head.sequence) == 0:
        # A work order row with no chain cannot have been created by this
        # system — routing appends `work_order_created` in the same transaction.
        # Reporting it as missing would hide a corrupt row; this says what is
        # wrong, because a card with no history is not a card.
        raise ProblemDetailError(
            status_code=HTTP_409_CONFLICT,
            title="Work order has no history",
            detail=(
                "This work order exists as a row and has no events. Nothing in this "
                "system can produce that state — the projection and the log disagree, "
                "and docs/runbooks/work-order-projection-drift.md is the procedure."
            ),
            problem_type=f"{PROBLEM_BASE}/work-order-chain-missing",
        )

    rows = (
        await session.execute(
            select(
                Event.sequence,
                Event.event_type,
                Event.occurred_at,
                Event.payload,
                Event.event_hash,
            )
            .where(
                Event.tenant_id == principal.tenant_id,
                Event.entity_type == WORK_ORDER_ENTITY,
                Event.entity_id == work_order_id,
            )
            .order_by(Event.sequence)
            .limit(limit)
            .offset(offset)
        )
    ).all()

    complaint_ids = list(
        (
            await session.execute(
                select(Complaint.id)
                .where(
                    Complaint.tenant_id == principal.tenant_id,
                    Complaint.cluster_id == order.complaint_cluster_id,
                )
                .order_by(Complaint.reported_at)
            )
        )
        .scalars()
        .all()
    )

    now = datetime.now(tz=UTC)
    card = await _card_for_order(session, tenant_id=principal.tenant_id, order=order, now=now)
    return WorkOrderDetail(
        card=card,
        chain_sequence=int(head.sequence),
        chain_head_hash=str(head.head_hash),
        trail=[
            TrailEntry(
                sequence=int(row.sequence),
                event_type=row.event_type,
                occurred_at=row.occurred_at.isoformat(),
                payload=dict(row.payload),
                event_hash=row.event_hash,
            )
            for row in rows
        ],
        complaint_ids=complaint_ids,
        budget_lines=[dict(line) for line in order.budget_lines],
        spend_lines=[dict(line) for line in order.spend_lines],
        spend_deviation_fraction=order.spend_deviation_fraction,
        spend_within_tolerance=order.spend_within_tolerance,
        invoice_ref=order.invoice_ref,
        budget_currency=order.budget_currency,
        rate_card_version=order.rate_card_version,
        milestones=[dict(entry) for entry in order.milestones],
        fund_release_amount=_money(order.fund_release_amount),
        fund_released_at=_instant(order.fund_released_at),
        last_action=order.last_action,
        last_action_reason=order.last_action_reason,
        last_action_at=_instant(order.last_action_at),
    )


@router.get(
    "/{work_order_id}/candidates",
    response_model=CandidateList,
    summary="The §15.3 ranked contractor field for this job",
    dependencies=[Depends(requires("work_orders:assign"))],
)
async def list_candidates(
    work_order_id: uuid.UUID,
    principal: PrincipalDep,
    session: SessionDep,
    limit: Annotated[
        int, Query(ge=1, le=assignment.MAX_CANDIDATE_LIMIT)
    ] = assignment.DEFAULT_CANDIDATE_LIMIT,
) -> CandidateList:
    """The ranking, with every input that produced it.

    Returned before the decision so the officer sees the same list the server
    will check their choice against. A picker built from a different query than
    the one that validates the pick is a picker that offers illegal options.
    """
    await _load_authorized(
        session, principal=principal, work_order_id=work_order_id, permission="work_orders:assign"
    )
    resolved = await RESOLVER.assignment_policy(session, tenant_id=principal.tenant_id)
    category = await assignment.category_of(
        session, tenant_id=principal.tenant_id, work_order_id=work_order_id
    )
    try:
        field = await assignment.rank_contractors(
            session,
            tenant_id=principal.tenant_id,
            policy=resolved.body,
            category=category,
            limit=limit,
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return CandidateList(
        items=[
            CandidateResponse(
                contractor_id=candidate.contractor_id,
                name=candidate.name,
                registration_id=candidate.registration_id,
                rank=candidate.rank,
                score=candidate.score,
                open_work_orders=candidate.open_work_orders,
                at_workload_cap=candidate.at_workload_cap,
                certified=candidate.certified,
                certification_expires_on=(
                    candidate.certification_expires_on.isoformat()
                    if candidate.certification_expires_on
                    else None
                ),
                rating=candidate.rating,
                rating_available=candidate.rating_available,
                notes=list(candidate.notes),
            )
            for candidate in field
        ],
        category=category,
        policy_version=resolved.stamp,
        require_valid_certification=resolved.body.require_valid_certification,
    )


@router.post(
    "/{work_order_id}/assignment",
    response_model=AssignResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Assign the job to staff or to a contractor (§15.3)",
    dependencies=[Depends(requires("work_orders:assign"))],
)
async def assign_work_order(
    work_order_id: uuid.UUID,
    body: AssignRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> AssignResponse:
    """Record the assignment, and the rank the server computed for it.

    **The request cannot carry a selection rank.** ``AssignRequest`` has no such
    field, by design: a client-supplied rank would let a console post
    ``selection_rank: 1`` beside its favourite firm, and the event log — the
    thing §17's favouritism audit reads — would record a top pick the ranking
    never produced.
    """
    await _load_authorized(
        session, principal=principal, work_order_id=work_order_id, permission="work_orders:assign"
    )
    resolved = await RESOLVER.assignment_policy(session, tenant_id=principal.tenant_id)
    try:
        result = await assignment.assign(
            session,
            tenant_id=principal.tenant_id,
            work_order_id=work_order_id,
            assignee_type=body.assignee_type,
            assignee_id=body.assignee_id,
            policy=resolved.body,
            actor_id=principal.user_id,
            actor_label=_actor_label(principal),
            correlation_id=get_correlation_id(),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return AssignResponse(
        work_order_id=result.work_order_id,
        assignee_type=result.assignee_type,
        assignee_id=result.assignee_id,
        selection_rank=result.selection_rank,
        candidates_considered=result.candidates_considered,
        # The state machine's own answer, not a literal: ``assign`` produces
        # exactly one status and ``WORK_ORDER_TRANSITIONS`` is where that is
        # written down.
        status=WorkOrderStatus.ASSIGNED.value,
    )


@router.post(
    "/{work_order_id}/transitions",
    response_model=TransitionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Move the work order through the §9.2 state machine",
    dependencies=[Depends(requires("work_orders:transition"))],
)
async def transition_work_order(
    work_order_id: uuid.UUID,
    body: TransitionRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> TransitionResponse:
    """One move, as an event. There is no route that writes a status.

    An illegal move is a 409 naming the statuses the action *is* legal from, so
    a board that has fallen behind the log tells its user what happened rather
    than failing opaquely.
    """
    await _load_authorized(
        session,
        principal=principal,
        work_order_id=work_order_id,
        permission="work_orders:transition",
    )
    try:
        result = await transitions.transition(
            session,
            tenant_id=principal.tenant_id,
            work_order_id=work_order_id,
            action=body.action,
            actor_id=principal.user_id,
            actor_label=_actor_label(principal),
            reason=body.reason,
            correlation_id=get_correlation_id(),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return TransitionResponse(
        work_order_id=result.work_order_id,
        action=result.action,
        from_status=result.from_status,
        to_status=result.to_status,
        available_actions=list(transitions.available(result.to_status)),
        occurred_at=result.occurred_at.isoformat(),
    )


@router.post(
    "/{work_order_id}/budget",
    response_model=BudgetResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Cost the job against the effective rate card (§15.4)",
    dependencies=[Depends(requires("work_orders:budget"))],
)
async def allocate_budget(
    work_order_id: uuid.UUID,
    body: BudgetRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> BudgetResponse:
    """Price the lines server-side. The request carries quantities, never rates."""
    await _load_authorized(
        session, principal=principal, work_order_id=work_order_id, permission="work_orders:budget"
    )
    card = await RESOLVER.rate_card(session, tenant_id=principal.tenant_id)
    if card is None:
        raise _no_rate_card()
    try:
        result = await budget.allocate(
            session,
            tenant_id=principal.tenant_id,
            work_order_id=work_order_id,
            card=card,
            lines=_line_requests(body.lines),
            funding_source=body.funding_source,
            fiscal_year=body.fiscal_year,
            actor_id=principal.user_id,
            actor_label=_actor_label(principal),
            correlation_id=get_correlation_id(),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return BudgetResponse(
        work_order_id=result.work_order_id,
        currency=result.currency,
        lines=[dict(line.payload()) for line in result.lines],
        total=str(result.total),
        rate_card_version=result.rate_card_stamp,
    )


@router.post(
    "/{work_order_id}/spend",
    response_model=SpendResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record what was spent, and the §17.2 variance",
    dependencies=[Depends(requires("work_orders:budget"))],
)
async def record_spend(
    work_order_id: uuid.UUID,
    body: SpendRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> SpendResponse:
    """The variance is measured and recorded. No finding is made — see §6.5."""
    await _load_authorized(
        session, principal=principal, work_order_id=work_order_id, permission="work_orders:budget"
    )
    card = await RESOLVER.rate_card(session, tenant_id=principal.tenant_id)
    if card is None:
        raise _no_rate_card()
    try:
        result = await budget.record_spend(
            session,
            tenant_id=principal.tenant_id,
            work_order_id=work_order_id,
            card=card,
            lines=_line_requests(body.lines),
            invoice_ref=body.invoice_ref,
            actor_id=principal.user_id,
            actor_label=_actor_label(principal),
            correlation_id=get_correlation_id(),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return SpendResponse(
        work_order_id=result.work_order_id,
        currency=result.currency,
        lines=[dict(line.payload()) for line in result.lines],
        total=str(result.total),
        budgeted_total=str(result.budgeted_total) if result.budgeted_total is not None else None,
        deviation_fraction=result.deviation_fraction,
        within_tolerance=result.within_tolerance,
        rate_card_version=result.rate_card_stamp,
    )


@router.post(
    "/{work_order_id}/milestones",
    response_model=MilestoneResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Attach evidence to a milestone stage (§15.5)",
    dependencies=[Depends(requires("work_orders:evidence"))],
)
async def record_milestone(
    work_order_id: uuid.UUID,
    body: MilestoneRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> MilestoneResponse:
    """Evidence, by content address or by note. Nothing is uploaded here.

    The media reference must already resolve to a **redacted** artefact in this
    tenant: §22.1's fail-closed rule means a quarantine address must not travel
    through an API at all. A photograph taken at the job is sent to the
    ``evidence`` route below instead, which redacts it first.
    """
    await _load_authorized(
        session,
        principal=principal,
        work_order_id=work_order_id,
        permission="work_orders:evidence",
    )
    try:
        result = await milestones.record_evidence(
            session,
            tenant_id=principal.tenant_id,
            work_order_id=work_order_id,
            stage=body.stage,
            media_sha256=body.media_sha256,
            note=body.note,
            actor_id=principal.user_id,
            actor_label=_actor_label(principal),
            correlation_id=get_correlation_id(),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return MilestoneResponse(
        work_order_id=result.work_order_id,
        stage=result.stage,
        media_sha256=result.media_sha256,
    )


@router.post(
    "/{work_order_id}/evidence",
    response_model=EvidenceAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Photograph the job, for one milestone stage",
    responses={
        409: {"description": "The job is not live, or the key named another photograph"},
        413: {"description": "Upload exceeded the size cap"},
        415: {"description": "Unsupported media type"},
    },
    dependencies=[Depends(requires("work_orders:evidence"))],
)
async def upload_evidence(
    work_order_id: uuid.UUID,
    principal: PrincipalDep,
    session: SessionDep,
    settings: ConfigDep,
    response: Response,
    photo: Annotated[UploadFile, File()],
    stage: Annotated[MilestoneStage, Form()],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
) -> EvidenceAccepted:
    """Accept a photograph for a stage of this job; a worker redacts and attaches it.

    202, because it becomes evidence only once redaction has run, and that needs
    the face detector this process does not have. What became of it is on
    ``GET /work-orders/mine``. See ADR-0083.

    The key is required, not optional as it is on a report. The only caller is a
    phone that retries out of a queue, and an upload it could not repeat safely
    would put two photographs on one stage.
    """
    order = await _load_authorized(
        session,
        principal=principal,
        work_order_id=work_order_id,
        permission="work_orders:evidence",
    )
    try:
        # A repeat of an upload that already arrived is answered even if the job
        # has since moved on: the photograph was taken in time.
        earlier = await evidence.find(
            session, tenant_id=principal.tenant_id, idempotency_key=idempotency_key
        )
        if earlier is None:
            evidence.require_live(order)
        stored = await store_upload(
            MediaStore(settings.upload_dir),
            photo,
            allowed=settings.ingest.allowed_image_types,
            settings=settings,
            field="photo",
        )
        # Its own transaction, so the row has committed before the worker is told.
        async with session_scope() as writing:
            accepted = await evidence.accept(
                writing,
                tenant_id=principal.tenant_id,
                work_order_id=work_order_id,
                stage=stage,
                idempotency_key=idempotency_key,
                quarantine_uri=stored.uri,
                actor_id=principal.user_id,
                actor_label=_actor_label(principal),
            )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    if accepted.replayed:
        response.headers["Idempotent-Replay"] = "true"
    else:
        await run_in_threadpool(
            dispatch_evidence,
            tenant_id=principal.tenant_id,
            evidence_id=accepted.evidence_id,
            correlation_id=get_correlation_id(),
        )
    return EvidenceAccepted(
        evidence_id=accepted.evidence_id,
        work_order_id=accepted.work_order_id,
        stage=accepted.stage,
        state=accepted.state,
    )


@router.post(
    "/{work_order_id}/closure/verification",
    response_model=ClosureVerificationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Compare the before/after pair and open the citizen's window (§21.2)",
    dependencies=[Depends(requires("work_orders:verify_closure"))],
)
async def verify_closure(
    work_order_id: uuid.UUID,
    body: ClosureVerificationRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> ClosureVerificationResponse:
    """§21.2's verification. **The server decides whether it passed.**

    There is no field on the request that could assert a verdict and no
    parameter on ``closure.verification.verify`` that could carry one:
    ``RequestModel`` refuses unknown fields, so a client that invented
    ``passed: true`` gets a 422 rather than a 201 and a false belief. That is
    the Phase 15 gate clause at its entrance; the state machine enforces the
    same thing at the exit, because ``close`` reads the projected verdict.

    **A failing comparison is a 201, not an error.** The verification ran, the
    answer was no, the job went back to the crew, and the response says so with
    ``passed: false`` and a ``failure_reason``. A 4xx here would make "your
    photographs do not show a repair" indistinguishable to a client from "your
    request was malformed" — and the first is an ordinary outcome of a working
    loop. A comparison that could not be *performed* — an undecodable
    photograph, an artefact the retention sweep has purged — is a 422, because
    that one the caller can act on.

    **Passing also opens the window**, in the same transaction. §21.2's sequence
    has no step between them, and a separate endpoint would create a state the
    blueprint does not describe: a repair verified and nobody asked. Every
    reporter in the cluster gets their own window and their own notification.
    """
    await _load_authorized(
        session,
        principal=principal,
        work_order_id=work_order_id,
        permission="work_orders:verify_closure",
    )
    resolved = await RESOLVER.closure_policy(session, tenant_id=principal.tenant_id)
    try:
        result = await verification.verify(
            session,
            tenant_id=principal.tenant_id,
            work_order_id=work_order_id,
            before_sha256=body.before_media_sha256,
            after_sha256=body.after_media_sha256,
            policy=resolved.body,
            policy_version=resolved.stamp,
            actor_id=principal.user_id,
            actor_label=_actor_label(principal),
            correlation_id=get_correlation_id(),
        )
        window: confirmation.ConfirmationRequest | None = None
        if result.passed:
            window = await confirmation.request(
                session,
                tenant_id=principal.tenant_id,
                work_order_id=work_order_id,
                policy=resolved.body,
                actor_id=principal.user_id,
                correlation_id=get_correlation_id(),
            )
    except (ClosureError, WorkflowError) as exc:
        raise _problem(exc) from exc

    return ClosureVerificationResponse(
        work_order_id=result.work_order_id,
        passed=result.passed,
        failure_reason=result.failure_reason,
        ssim_score=result.ssim_score,
        ssim_frame_mean=result.ssim_frame_mean,
        ssim_threshold=result.ssim_threshold,
        comparison_regions=result.regions,
        perceptual_hash_matched=result.perceptual_hash_matched,
        perceptual_hash_distance=result.perceptual_hash_distance,
        perceptual_hash_floor=result.perceptual_hash_floor,
        policy_version=resolved.stamp,
        resolved_complaints=len(result.resolved_complaint_ids),
        confirmation_window_hours=window.window_hours if window else None,
        confirmation_expires_at=_instant(window.expires_at) if window else None,
        confirmation_channel=window.channel if window else None,
        reporters_asked=len(window.confirmation_ids) if window else 0,
    )


@router.get(
    "/{work_order_id}/closure",
    response_model=ClosureRecord,
    summary="The §21.2 closure record, with the §44 distinction",
    dependencies=[Depends(requires("work_orders:read"))],
)
async def get_closure(
    work_order_id: uuid.UUID,
    principal: PrincipalDep,
    session: SessionDep,
) -> ClosureRecord:
    """What was measured, who was asked, and what they said.

    **``confirmation_kind`` is a three-valued field and never a boolean.** §44
    requires an auto-confirmed closure to stay distinguishable from a
    citizen-confirmed one *in the API*, and this is that requirement's surface:
    ``citizen_confirmed`` means somebody answered yes, ``auto_unconfirmed``
    means nobody answered and the window closed, ``department_closed`` means
    the department closed the job itself, and ``null`` means it is not closed. A
    boolean ``confirmed`` with ``auto_confirmed`` beside it would be one
    careless client away from showing a city a congratulatory number.
    """
    order = await _load_authorized(
        session,
        principal=principal,
        work_order_id=work_order_id,
        permission="work_orders:read",
    )
    windows = (
        (
            await session.execute(
                select(ClosureConfirmation)
                .where(
                    ClosureConfirmation.tenant_id == principal.tenant_id,
                    ClosureConfirmation.work_order_id == work_order_id,
                )
                .order_by(ClosureConfirmation.requested_at, ClosureConfirmation.id)
            )
        )
        .scalars()
        .all()
    )
    counts: dict[str, int] = {}
    for window in windows:
        counts[window.outcome] = counts.get(window.outcome, 0) + 1

    return ClosureRecord(
        work_order_id=work_order_id,
        status=order.status,
        verified_at=_instant(order.verified_at),
        ssim_score=order.ssim_score,
        ssim_threshold=order.ssim_threshold,
        ssim_passed=order.ssim_passed,
        perceptual_hash_matched=order.perceptual_hash_matched,
        perceptual_hash_distance=order.perceptual_distance,
        confirmation_requested_at=_instant(order.confirmation_requested_at),
        confirmation_window_hours=order.confirmation_window_hours,
        confirmation_channel=order.confirmation_channel,
        confirmation_kind=_confirmation_kind(order),
        closed_at=_instant(order.closed_at),
        dispute_reason=order.dispute_reason,
        disputed_at=_instant(order.disputed_at),
        reporters_asked=len(windows),
        outcomes=counts,
    )


@router.post(
    "/{work_order_id}/fund-release",
    response_model=FundReleaseResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record a SIMULATED fund release (§15.5, §44)",
    dependencies=[Depends(requires("work_orders:release_funds"))],
)
async def release_funds(
    work_order_id: uuid.UUID,
    body: FundReleaseRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> FundReleaseResponse:
    """**SIMULATED.** Nothing in this system disburses.

    The event is ``fund_release_simulated``, the response carries
    ``simulated: true``, and the column comment says the same thing. §44 requires
    the label in the data model, the API and the UI; this is two of the three,
    and the third is Track E's.

    The gate is evidence at the completion milestone, read from the replayed log
    rather than from the ``milestone_stage`` column — which only remembers the
    most recent stage and would let a job that logged a later note at ``mid``
    appear never to have finished.
    """
    await _load_authorized(
        session,
        principal=principal,
        work_order_id=work_order_id,
        permission="work_orders:release_funds",
    )
    try:
        result = await milestones.release_funds(
            session,
            tenant_id=principal.tenant_id,
            work_order_id=work_order_id,
            justification=body.justification,
            actor_id=principal.user_id,
            actor_label=_actor_label(principal),
            correlation_id=get_correlation_id(),
        )
    except WorkflowError as exc:
        raise _problem(exc) from exc

    return FundReleaseResponse(
        work_order_id=result.work_order_id,
        simulated=result.simulated,
        amount=result.amount,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _load_authorized(
    session: AsyncSession,
    *,
    principal: Principal,
    work_order_id: uuid.UUID,
    permission: str,
) -> WorkOrder:
    """Load the row, describe it, decide — in that order, every time.

    The order is forced by the domain: what a grant is tested against are the
    work order's *attributes* (department, the incident's zone and category, the
    contractor, the assignee), and none of them is knowable from an id. One
    helper rather than eight copies, because the copy somebody writes in a hurry
    is the one that loads the row and forgets the decision.
    """
    try:
        order = await transitions.load(
            session, tenant_id=principal.tenant_id, work_order_id=work_order_id
        )
    except WorkOrderNotFoundError as exc:
        raise _not_found("work order", work_order_id) from exc

    try:
        await decisions.authorize(
            principal=principal,
            permission=permission,
            resource=await work_order_resource(session, tenant_id=principal.tenant_id, order=order),
        )
    except IdentityError as error:
        raise translate(error) from error
    return order


async def _granted_department_ids(
    session: AsyncSession, *, principal: Principal, allowed_unrestricted: bool
) -> frozenset[uuid.UUID] | None:
    """Department ids this session's grants cover, or ``None`` for all of them.

    ``None`` means unrestricted, matching the ``Visibility`` contract — the same
    boolean whose two readings differ by the whole dataset, so it is returned as
    a distinct value rather than an empty set.
    """
    if allowed_unrestricted:
        return None
    allowed = decisions.visible(principal=principal, permission="work_orders:read")
    if not allowed.department_paths:
        return frozenset()

    rows = (
        (
            await session.execute(
                select(Department.id).where(
                    Department.tenant_id == principal.tenant_id,
                    Department.path.in_(allowed.department_paths),
                )
            )
        )
        .scalars()
        .all()
    )
    return frozenset(rows)


def _line_requests(lines: list[BudgetLineRequest]) -> list[budget.LineRequest]:
    try:
        return [
            budget.LineRequest(
                item_code=line.item_code, quantity=budget.parse_quantity(line.quantity)
            )
            for line in lines
        ]
    except BudgetError as exc:
        raise _problem(exc) from exc


def _card(row: queue.QueueRow, *, now: datetime) -> QueueCard:
    remaining = (
        int((row.sla_deadline - now).total_seconds()) if row.sla_deadline is not None else None
    )
    return QueueCard(
        work_order_id=row.work_order_id,
        cluster_id=row.cluster_id,
        status=row.status,
        available_actions=list(transitions.available(row.status)),
        department_id=row.department_id,
        department_code=row.department_code,
        assigned_to_type=row.assigned_to_type,
        assigned_to_id=row.assigned_to_id,
        category=row.category,
        ward=row.ward,
        severity=row.severity,
        report_count=row.report_count,
        first_reported=row.first_reported.isoformat(),
        sla_deadline=_instant(row.sla_deadline),
        sla_response_deadline=_instant(row.sla_response_deadline),
        sla_escalate_at=_instant(row.sla_escalate_at),
        sla_escalated_at=_instant(row.sla_escalated_at),
        seconds_to_deadline=remaining,
        overdue=remaining is not None and remaining < 0,
        budgeted_cost=row.budgeted_cost,
        actual_cost=row.actual_cost,
        fund_released=row.fund_released,
        milestone_stage=row.milestone_stage,
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


async def _card_for_order(
    session: AsyncSession, *, tenant_id: uuid.UUID, order: WorkOrder, now: datetime
) -> QueueCard:
    """The same card shape for the detail route, built from one loaded row.

    Goes back through ``queue.list_queue`` filtered to this id rather than
    assembling the card a second way: the detail view and the board must not be
    able to disagree about a severity or a department code, and two assemblers
    are two chances for them to.
    """
    rows, _ = await queue.list_queue(
        session,
        tenant_id=tenant_id,
        open_only=False,
        limit=1,
        now=now,
        condition=_is_this_order(order.id),
    )
    if not rows:  # pragma: no cover - the row was loaded in this transaction
        raise _not_found("work order", order.id)
    return _card(rows[0], now=now)


def _is_this_order(work_order_id: uuid.UUID) -> ColumnElement[bool]:
    return WorkOrder.id == work_order_id


def _instant(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _money(value: Decimal | None) -> str | None:
    """An exact decimal, as a string. See the module docstring on why."""
    return None if value is None else str(value)


def _confirmation_kind(order: WorkOrder) -> str | None:
    """§44's three-valued answer, computed in one place.

    ``auto_confirmed`` is the three-state column the Phase 15 migration
    explains: ``None`` not confirmed, ``False`` a citizen confirmed,
    ``True`` nobody answered. A job that is ``closed`` with ``auto_confirmed``
    still null was closed by a department — which is a third fact and not a
    missing one.
    """
    if order.auto_confirmed is True:
        return "auto_unconfirmed"
    if order.auto_confirmed is False:
        return "citizen_confirmed"
    if order.status == WorkOrderStatus.CLOSED.value:
        return "department_closed"
    return None


def _actor_label(principal: Principal) -> str:
    """Who acted, honestly, including when support is driving the session."""
    if principal.impersonator_subject is not None:
        return f"{principal.subject} via {principal.impersonator_subject}"
    return principal.subject


def _not_found(what: str, identifier: uuid.UUID) -> ProblemDetailError:
    return ProblemDetailError(
        status_code=HTTP_404_NOT_FOUND,
        title="Not found",
        detail=f"No {what} with identifier {identifier} exists for this tenant.",
        problem_type=f"{PROBLEM_BASE}/not-found",
    )


def _no_rate_card() -> ProblemDetailError:
    return ProblemDetailError(
        status_code=HTTP_422_UNPROCESSABLE,
        title="No rate card",
        detail=(
            "This tenant has no active rate card, so there are no prices to cost work "
            "against. A rate card names negotiated rates, which the platform cannot "
            "invent — draft one in the policy studio (POST /api/v1/policies)."
        ),
        problem_type=f"{PROBLEM_BASE}/rate-card-missing",
    )


#: Workflow error → status code. One table, for the reason ``api.v1.review``
#: gives: a handler that string-matches a message breaks when somebody improves
#: the wording, and a new error type that falls through to 500 is a request the
#: caller could have fixed.
_STATUS: Final[dict[type[Exception], int]] = {
    WorkOrderNotFoundError: HTTP_404_NOT_FOUND,
    WorkflowConflictError: HTTP_409_CONFLICT,
    WorkflowValidationError: HTTP_422_UNPROCESSABLE,
    AssignmentError: HTTP_422_UNPROCESSABLE,
    BudgetError: HTTP_422_UNPROCESSABLE,
    SavedViewError: HTTP_422_UNPROCESSABLE,
    # Phase 15. `ClosureConflictError` is the gate's refusal — "this job has no
    # passing verification" — and it is a 409 rather than a 422 for the reason
    # `IllegalTransitionError` is: the caller's request is well formed and the
    # job is not in a state where it makes sense, so the fix is to look at the
    # job rather than at the request body.
    #
    # `ClosureError` itself is listed last as the catch-all, which is what makes
    # `VerificationFailedError` — a comparison that could not be *performed* — a
    # 422: an undecodable photograph or a purged artefact is something the
    # caller can act on.
    ClosureConflictError: HTTP_409_CONFLICT,
    ClosureValidationError: HTTP_422_UNPROCESSABLE,
    ClosureError: HTTP_422_UNPROCESSABLE,
}


def _problem(exc: WorkflowError | ClosureError) -> ProblemDetailError:
    """Map by the first base class that is in the table.

    Walking the MRO rather than looking up ``type(exc)`` directly, because
    ``IllegalTransitionError`` is a ``WorkflowConflictError`` and must render as
    the 409 its parent names — a direct lookup would miss it and return 422,
    which tells a client to fix its request when the answer is to refresh its
    board.
    """
    status_code = next(
        (_STATUS[base] for base in type(exc).__mro__ if base in _STATUS), HTTP_422_UNPROCESSABLE
    )
    slug = type(exc).__name__.removesuffix("Error").lower()
    return ProblemDetailError(
        status_code=status_code,
        title=type(exc).__name__.removesuffix("Error"),
        detail=str(exc),
        problem_type=f"{PROBLEM_BASE}/work-order-{slug}",
    )


__all__ = ["router"]
