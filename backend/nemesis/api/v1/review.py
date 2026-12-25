"""The §11.4 human review queue, and the only route that serves an image.

**Two surfaces in one router, and they belong together.** §11.4 requires the
reviewer to see the flagged item *and its evidence bundle*, and for a fraud flag
the bundle is largely a photograph. A queue with no way to look at the picture
is a queue where every decision is made on a distance in metres, so the media
route lives beside the queue it exists to serve.

**The media route resolves the redacted store and nothing else.** It cannot
express a quarantine path — ``RedactedStore.resolve`` refuses the scheme
explicitly — and it looks the artefact up by ``redacted_sha256`` scoped to the
tenant, so the URL contains a content address that is meaningless without a row.
``scripts/check_media_redaction.py`` asserts this is the only handler in the
repository that reads a media file at all.

**Reads are tenant-scoped and token-free; the decision write carries the
control-plane token.** The same split Phase 6 and Phase 7 use, for the same
reason: reading which of your complaints are flagged is the same class of
operation as reading which rubric is scoring them, while recording a judgement
changes what the system believes about a citizen's report and becomes a Phase 11
training label. Until Phase 13 gives operators identities the token is the
strongest control available, and ``decided_by_label`` records that honestly
rather than inventing a person.

**There is no bulk-decide endpoint, deliberately.** §11.4's value is a human
looking at the evidence; an endpoint that accepted fifty item ids and one
rationale would produce fifty Phase 11 labels backed by one glance, which is
worse than no labels — the model would learn the reviewer's fatigue.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from nemesis.agent import service as agent_service
from nemesis.agent.contracts import NearbyIncident, PlaceReading
from nemesis.api.deps import ConfigDep, SessionDep
from nemesis.api.errors import (
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_422_UNPROCESSABLE,
    PROBLEM_BASE,
    ProblemDetailError,
)
from nemesis.api.identity_deps import PrincipalDep, requires, translate
from nemesis.db.models.trust import ReviewQueueItem, SubmissionMedia
from nemesis.identity import decisions
from nemesis.identity.errors import IdentityError
from nemesis.identity.resources import (
    complaint_visibility_condition,
    evidence_media_resource,
    review_item_resource,
)
from nemesis.identity.scopes import Principal
from nemesis.labelling.judgements import judge_category
from nemesis.observability.logging import get_correlation_id
from nemesis.trust import review as review_service
from nemesis.trust.errors import (
    MediaNotFoundError,
    ReviewConflictError,
    ReviewError,
    ReviewNotFoundError,
    ReviewValidationError,
)
from nemesis.trust.redaction import RedactedStore
from nemesis.trust.review import ReviewDecisionKind, ReviewReason

#: What ``decided_by_label`` holds when a client sends nothing. Phase 8's
#: default said ``control-plane token``, which was accurate then and is a lie
#: now — the decision carries an operator id.
DEFAULT_DECIDER_LABEL = "unspecified"

router = APIRouter(prefix="/review", tags=["review", "trust"])

#: How long a browser may keep a redacted artefact. Immutable because the URL is
#: a content address: the bytes at a given SHA-256 cannot change, so a long TTL
#: costs nothing and saves a reviewer paging a queue from re-fetching every
#: photograph. Private rather than public — this is a tenant's material behind a
#: tenant-scoped route, and a shared cache must not hold it.
MEDIA_CACHE_CONTROL = "private, max-age=86400, immutable"


class ApiModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class ReviewItem(ApiModel):
    """One queue row, with the frozen bundle §11.4 requires."""

    id: uuid.UUID
    complaint_id: uuid.UUID
    reason: str
    status: str
    priority: int
    occurrences: int
    trust_score: float
    evidence: dict[str, Any]
    #: Content addresses of this complaint's redacted artefacts, ready to append
    #: to ``/api/v1/review/media/``. The *redacted* hash, never the source: the
    #: source address would be a working handle to an unblurred image, sitting
    #: in a JSON response, one guessed route away from being served.
    redacted_media: list[str]
    created_at: str
    decided_at: str | None


class ReviewPage(ApiModel):
    items: list[ReviewItem]
    total: int
    limit: int
    offset: int


class DecisionRequest(ApiModel):
    decision: ReviewDecisionKind
    rationale: str = Field(min_length=1, max_length=2000)
    #: A free-text note about who decided, appended to the authenticated
    #: operator rather than replacing them (Phase 13). Kept in the contract
    #: because a reviewer working a queue on somebody else's behalf — a
    #: supervisor covering a shift — is a real thing to be able to record, and
    #: because removing a published field is a breaking change the Phase 4
    #: deprecation clock governs.
    decided_by_label: str = Field(default=DEFAULT_DECIDER_LABEL, max_length=128)


class DecisionResponse(ApiModel):
    id: uuid.UUID
    review_item_id: uuid.UUID
    complaint_id: uuid.UUID
    reason: str
    decision: str
    rationale: str
    decided_by_label: str
    evidence_hash: str
    created_at: str


@router.get(
    "/queue",
    response_model=ReviewPage,
    summary="The §11.4 review queue",
    dependencies=[Depends(requires("review:read"))],
)
async def list_queue(
    principal: PrincipalDep,
    session: SessionDep,
    status_filter: Annotated[
        str | None,
        Query(
            alias="status",
            description="'open' (default), 'decided', or omit with all=true for both.",
        ),
    ] = "open",
    reason: Annotated[ReviewReason | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ReviewPage:
    """Open items first, by priority then age. See ``review.list_items``.

    **Scoped to what this reviewer may see, in the query.** The Phase 13 gate
    clause is that one department's officer cannot read another's rows
    *including pagination counts*, so the restriction is a condition passed
    into the service and applied to the count and the page alike. Filtering
    the response instead would give a correct page under a total describing
    somebody else's work, which is the leak the clause names.

    A reviewer whose grants are zone- or taxonomy-scoped sees their part of
    the queue. One with a tenant-wide grant sees all of it. One whose only
    grant is department-scoped sees **nothing today**, because nothing writes
    ``complaints.department_id`` until Phase 12 routes a report —
    ``identity.resources`` states that consequence rather than leaving it to
    be discovered.
    """
    if status_filter not in (None, "open", "decided"):
        raise ProblemDetailError(
            status_code=HTTP_422_UNPROCESSABLE,
            title="Unknown review status",
            detail=(
                f"status must be 'open' or 'decided', not {status_filter!r}. The queue "
                f"has two states on purpose — 'in progress' is a claim about a person, "
                f"which Phase 13 owns along with the person."
            ),
            problem_type=f"{PROBLEM_BASE}/review-status-unknown",
        )

    allowed = decisions.visible(principal=principal, permission="review:read")
    rows, total = await review_service.list_items(
        session,
        tenant_id=principal.tenant_id,
        status=status_filter,
        reason=reason,
        limit=limit,
        offset=offset,
        complaint_condition=complaint_visibility_condition(
            tenant_id=principal.tenant_id, allowed=allowed
        ),
    )
    media = await _redacted_media_for(session, tenant_id=principal.tenant_id, items=rows)
    return ReviewPage(
        items=[_to_item(row, media.get(row.complaint_id, [])) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/queue/{item_id}",
    response_model=ReviewItem,
    summary="One item and its bundle",
    dependencies=[Depends(requires("review:read"))],
)
async def get_queue_item(
    item_id: uuid.UUID,
    principal: PrincipalDep,
    session: SessionDep,
) -> ReviewItem:
    """One item, and the decision that it is this reviewer's to read.

    The item is loaded first and authorized second, which is the only order
    that works: what a grant is tested against are the *complaint's*
    attributes (``identity.resources.review_item_resource``), and those are not
    knowable from an item id. The load is tenant-scoped, so the worst an
    out-of-scope caller can do is cause a read they never see the result of —
    and the 403 that follows names the permission and nothing about the row.
    """
    try:
        item = await review_service.get_item(
            session, tenant_id=principal.tenant_id, item_id=item_id
        )
    except ReviewError as exc:
        raise _problem(exc) from exc

    try:
        await decisions.authorize(
            principal=principal,
            permission="review:read",
            resource=await review_item_resource(
                session, tenant_id=principal.tenant_id, complaint_id=item.complaint_id
            ),
        )
    except IdentityError as error:
        raise translate(error) from error

    media = await _redacted_media_for(session, tenant_id=principal.tenant_id, items=[item])
    return _to_item(item, media.get(item.complaint_id, []))


class InvestigationStep(ApiModel):
    step: int
    action: str
    tool: str
    #: What was allowed at this point, so a reader can see what was passed over.
    options: list[str]
    #: ``model``, or ``rule`` when only one action was allowed.
    chosen_by: Literal["model", "rule"]
    #: How far and how far back it looked, for the history tool.
    radius_meters: float | None = None
    window_hours: int | None = None
    #: What came back. Both null when the call failed.
    incidents: list[NearbyIncident] | None = None
    truncated: bool = False
    places: list[PlaceReading] | None = None
    failure_mode: str | None
    duration_ms: int


class Investigation(ApiModel):
    """What the Investigation Agent did about one item. Advice, never an action."""

    #: ``none`` means it has not started, or does not cover this kind of item.
    #: ``interrupted`` means its time ran out and nothing recorded an ending.
    status: Literal["none", "running", "interrupted", "recommended", "degraded"]
    recommendation: str | None = None
    cluster_id: uuid.UUID | None = None
    reasons: list[str] = Field(default_factory=list)
    #: True when a check overruled or trimmed what the model answered.
    adjusted: bool = False
    failure_mode: str | None = None
    texts_compared: int = 0
    model_id: str | None = None
    prompt_version: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    steps: list[InvestigationStep] = Field(default_factory=list)


@router.get(
    "/queue/{item_id}/investigation",
    response_model=Investigation,
    summary="What the Investigation Agent found, step by step",
    dependencies=[Depends(requires("review:read"))],
)
async def get_investigation(
    item_id: uuid.UUID,
    principal: PrincipalDep,
    session: SessionDep,
) -> Investigation:
    """Read from the event log, under the same authorization as the item itself."""
    try:
        item = await review_service.get_item(
            session, tenant_id=principal.tenant_id, item_id=item_id
        )
    except ReviewError as exc:
        raise _problem(exc) from exc

    try:
        await decisions.authorize(
            principal=principal,
            permission="review:read",
            resource=await review_item_resource(
                session, tenant_id=principal.tenant_id, complaint_id=item.complaint_id
            ),
        )
    except IdentityError as error:
        raise translate(error) from error

    trace = await agent_service.read_trace(
        session, tenant_id=principal.tenant_id, complaint_id=item.complaint_id, item_id=item_id
    )
    if trace is None:
        return Investigation(status="none")
    ended = trace.conclusion
    status_now: Literal["running", "interrupted", "recommended", "degraded"]
    if ended is not None:
        status_now = ended.outcome
    else:
        status_now = "interrupted" if trace.overdue(datetime.now(tz=UTC)) else "running"
    return Investigation(
        status=status_now,
        recommendation=None if ended is None else ended.recommendation,
        cluster_id=(
            None if ended is None or ended.cluster_id is None else uuid.UUID(ended.cluster_id)
        ),
        reasons=[] if ended is None else [reason.value for reason in ended.reasons],
        adjusted=False if ended is None else ended.adjusted,
        failure_mode=None if ended is None else ended.failure_mode,
        texts_compared=trace.texts_compared,
        model_id=trace.model_id,
        prompt_version=trace.prompt_version,
        started_at=trace.started_at.isoformat(),
        finished_at=None if trace.finished_at is None else trace.finished_at.isoformat(),
        steps=[
            InvestigationStep(
                step=recorded.step.step,
                action=recorded.step.action.value,
                tool=recorded.step.tool,
                options=[option.value for option in recorded.step.options],
                chosen_by=recorded.step.chosen_by,
                radius_meters=recorded.step.arguments.get("radius_meters"),
                window_hours=recorded.step.arguments.get("window_hours"),
                **(recorded.step.result or {}),
                failure_mode=recorded.step.failure_mode,
                duration_ms=recorded.duration_ms,
            )
            for recorded in trace.steps
        ],
    )


@router.post(
    "/queue/{item_id}/decision",
    response_model=DecisionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record the human judgement (§11.4), and the Phase 11 label",
    dependencies=[Depends(requires("review:decide"))],
)
async def decide_item(
    item_id: uuid.UUID,
    body: DecisionRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> DecisionResponse:
    """Approve, reject, or escalate. One judgement per item, ever.

    **The judgement is now attributed to a person.** Phase 8 recorded a
    ``decided_by_label`` the caller supplied and said plainly that it was a
    label rather than an identity because there was no identity to record.
    There is now: ``decided_by`` carries the operator's user id and the label
    is derived from the principal rather than accepted from the request.

    A caller-supplied label is still accepted and still stored — but only
    appended to the derived one, never replacing it. Phase 11 will train on
    these rows, and a label that can claim any author is a training set that
    cannot be audited.

    An impersonated support session reaches here only if it was opened with
    write authorisation; ``identity.scopes.evaluate`` refuses a write on a
    read-only impersonation before the scope is even considered. A judgement
    on a citizen's report made by support acting as an officer is exactly
    the case that must be deliberate.
    """
    try:
        item = await review_service.get_item(
            session, tenant_id=principal.tenant_id, item_id=item_id
        )
    except ReviewError as exc:
        raise _problem(exc) from exc

    try:
        await decisions.authorize(
            principal=principal,
            permission="review:decide",
            resource=await review_item_resource(
                session, tenant_id=principal.tenant_id, complaint_id=item.complaint_id
            ),
        )
    except IdentityError as error:
        raise translate(error) from error

    try:
        record = await review_service.decide(
            session,
            tenant_id=principal.tenant_id,
            item_id=item_id,
            decision=body.decision,
            rationale=body.rationale,
            decided_by=principal.user_id,
            decided_by_label=_decider_label(principal, supplied=body.decided_by_label),
            correlation_id=get_correlation_id(),
        )
    except ReviewError as exc:
        raise _problem(exc) from exc

    return DecisionResponse(
        id=record.id,
        review_item_id=record.review_item_id,
        complaint_id=record.complaint_id,
        reason=record.reason,
        decision=record.decision,
        rationale=record.rationale,
        decided_by_label=record.decided_by_label,
        evidence_hash=record.evidence_hash,
        created_at=record.created_at.isoformat(),
    )


class CategoryJudgementRequest(ApiModel):
    #: A category key from this tenant's own taxonomy.
    category: str = Field(min_length=1, max_length=64)
    rationale: str = Field(min_length=1, max_length=2000)
    decided_by_label: str = Field(default=DEFAULT_DECIDER_LABEL, max_length=128)


class CategoryJudgementResponse(ApiModel):
    complaint_id: uuid.UUID
    category: str
    decided_by_label: str
    recorded_at: str
    #: Always false. The report keeps the category it was processed under.
    report_changed: Literal[False] = False


@router.post(
    "/complaints/{complaint_id}/category",
    response_model=CategoryJudgementResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record which category a person says a report belongs to",
    dependencies=[Depends(requires("review:decide"))],
)
async def judge_report_category(
    complaint_id: uuid.UUID,
    body: CategoryJudgementRequest,
    principal: PrincipalDep,
    session: SessionDep,
) -> CategoryJudgementResponse:
    """An answer to measure the classifier against. It does not move the report.

    Send it when the classifier was right as well as when it was wrong. Judging
    a report again replaces the earlier answer; both stay on the record.
    """
    try:
        await decisions.authorize(
            principal=principal,
            permission="review:decide",
            resource=await review_item_resource(
                session, tenant_id=principal.tenant_id, complaint_id=complaint_id
            ),
        )
    except IdentityError as error:
        raise translate(error) from error

    label = _decider_label(principal, supplied=body.decided_by_label)
    try:
        event = await judge_category(
            session,
            tenant_id=principal.tenant_id,
            complaint_id=complaint_id,
            category=body.category,
            rationale=body.rationale,
            decided_by=principal.user_id,
            decided_by_label=label,
            correlation_id=get_correlation_id(),
        )
    except ReviewError as exc:
        raise _problem(exc) from exc

    return CategoryJudgementResponse(
        complaint_id=complaint_id,
        category=body.category,
        decided_by_label=label,
        recorded_at=event.occurred_at.isoformat(),
    )


@router.get(
    "/media/{redacted_sha256}",
    summary="A redacted artefact — the only image any route serves",
    responses={200: {"content": {"image/jpeg": {}}}},
    dependencies=[Depends(requires("review:read"))],
)
async def get_media(
    redacted_sha256: str,
    principal: PrincipalDep,
    session: SessionDep,
    settings: ConfigDep,
) -> Response:
    """Serve one blurred image, looked up by content address within the tenant.

    **The lookup goes through ``submission_media`` and not straight to the
    filesystem**, and that is the tenant boundary. The redacted root is one
    directory shared by every tenant on a deployment — content-addressed storage
    deduplicates identical bytes by design — so resolving the path from the URL
    alone would let any tenant fetch any other tenant's photograph by guessing
    or by observing a hash. The row is what says this artefact belongs here.

    **Phase 13 adds the second boundary: which reviewer, not just which
    tenant.** The artefact is reached through the complaint that produced it,
    so the authorization is the same decision the queue item gets — a
    reviewer scoped to one ward cannot fetch the photograph attached to a
    report in another, even holding its content address. Without this the
    queue would be scoped and the evidence behind it would not, which is the
    §25 disclosure surface ADR-0062 found on the console. A crew's photograph
    has no complaint, so it is reached through its work order (ADR-0083).
    """
    if len(redacted_sha256) != 64 or not all(
        character in "0123456789abcdef" for character in redacted_sha256
    ):
        # Rejected before touching the database or the disk. The value is a path
        # component, and ``RedactedStore.resolve`` already refuses traversal —
        # but a check that happens before any I/O is one an auditor can see.
        raise ProblemDetailError(
            status_code=HTTP_404_NOT_FOUND,
            title="Media not found",
            problem_type=f"{PROBLEM_BASE}/media-not-found",
        )

    row = (
        await session.execute(
            select(
                SubmissionMedia.redacted_uri,
                SubmissionMedia.content_type,
                SubmissionMedia.complaint_id,
                SubmissionMedia.work_order_id,
            )
            .where(
                SubmissionMedia.tenant_id == principal.tenant_id,
                SubmissionMedia.redacted_sha256 == redacted_sha256,
            )
            # The same picture can be a report and a crew's evidence. The report
            # answers first, as it did before evidence had rows here.
            .order_by(SubmissionMedia.complaint_id.nullslast(), SubmissionMedia.created_at)
        )
    ).first()
    if row is None or row.redacted_uri is None:
        raise ProblemDetailError(
            status_code=HTTP_404_NOT_FOUND,
            title="Media not found",
            problem_type=f"{PROBLEM_BASE}/media-not-found",
        )

    try:
        await decisions.authorize(
            principal=principal,
            permission="review:read",
            resource=(
                await review_item_resource(
                    session, tenant_id=principal.tenant_id, complaint_id=row.complaint_id
                )
                if row.complaint_id is not None
                else await evidence_media_resource(
                    session, tenant_id=principal.tenant_id, work_order_id=row.work_order_id
                )
            ),
        )
    except IdentityError as error:
        raise translate(error) from error

    try:
        path = RedactedStore(settings.upload_dir).resolve(row.redacted_uri)
    except MediaNotFoundError as exc:
        # 404 rather than 500: the §22.4 retention sweep removing a raw artefact
        # is expected behaviour, and an operator reading a 500 goes looking for a
        # broken deployment instead of an expired one.
        raise ProblemDetailError(
            status_code=HTTP_404_NOT_FOUND,
            title="Media not found",
            detail=str(exc),
            problem_type=f"{PROBLEM_BASE}/media-not-found",
        ) from exc

    return Response(
        content=path.read_bytes(),
        media_type=row.content_type,
        headers={
            "Cache-Control": MEDIA_CACHE_CONTROL,
            # The bytes are an image and nothing else. Without this a crafted
            # upload that sniffs as an image and parses as HTML would execute in
            # the reviewer's session — the classic stored-XSS-via-upload, on the
            # one route in this system that returns attacker-influenced bytes.
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'inline; filename="{redacted_sha256[:16]}.jpg"',
        },
    )


async def _redacted_media_for(
    session: SessionDep, *, tenant_id: uuid.UUID, items: Any
) -> dict[uuid.UUID, list[str]]:
    """Redacted content addresses per complaint, in one query for the page.

    One query rather than one per row: a fifty-item page would otherwise make
    fifty round trips to render a list, which is the N+1 that turns a queue
    screen into a slow one exactly when the queue is long.
    """
    complaint_ids = [item.complaint_id for item in items]
    if not complaint_ids:
        return {}
    rows = await session.execute(
        select(SubmissionMedia.complaint_id, SubmissionMedia.redacted_sha256).where(
            SubmissionMedia.tenant_id == tenant_id,
            SubmissionMedia.complaint_id.in_(complaint_ids),
            SubmissionMedia.redacted_sha256.is_not(None),
        )
    )
    grouped: dict[uuid.UUID, list[str]] = {}
    for row in rows:
        grouped.setdefault(row.complaint_id, []).append(row.redacted_sha256)
    return grouped


def _to_item(row: ReviewQueueItem, media: list[str]) -> ReviewItem:
    return ReviewItem(
        id=row.id,
        complaint_id=row.complaint_id,
        reason=row.reason,
        status=row.status,
        priority=row.priority,
        occurrences=row.occurrences,
        trust_score=row.trust_score,
        evidence=dict(row.evidence),
        redacted_media=media,
        created_at=row.created_at.isoformat(),
        decided_at=row.decided_at.isoformat() if row.decided_at else None,
    )


#: Error type → status. A table rather than a chain of ``isinstance`` branches,
#: for the reason the policy router gives: a new error type that nobody maps
#: surfaces as a 500, and a table makes the omission visible in review.
_STATUS: dict[type[ReviewError], int] = {
    ReviewNotFoundError: HTTP_404_NOT_FOUND,
    ReviewConflictError: HTTP_409_CONFLICT,
    ReviewValidationError: HTTP_422_UNPROCESSABLE,
}


def _decider_label(principal: Principal, *, supplied: str) -> str:
    """The authenticated operator, plus whatever the client called them.

    Derived first and never replaced. Phase 8 took this field from the request
    because there was no identity to derive it from; accepting it as the whole
    answer now would let a judgement on a citizen's report claim any author,
    in a table Phase 11 will train on.

    An impersonated session says so, in the field, because a tenant reading
    its own review history must be able to see that support made a call on
    their behalf without cross-referencing the impersonation log.
    """
    derived = principal.subject
    if principal.impersonator_subject is not None:
        derived = f"{derived} (support: {principal.impersonator_subject})"
    extra = supplied.strip()
    if extra and extra != DEFAULT_DECIDER_LABEL:
        derived = f"{derived} — {extra}"
    return derived[:128]


def _title_of(error_type: type[ReviewError]) -> str:
    """The error class's first docstring line, as the Problem Details title.

    A fallback rather than an assertion because ``python -O`` strips docstrings:
    the RFC 9457 contract must not depend on how the interpreter was invoked.
    """
    doc = error_type.__doc__
    return doc.splitlines()[0].strip() if doc else "Review error"


def _problem(exc: ReviewError) -> ProblemDetailError:
    status_code = _STATUS.get(type(exc), HTTP_422_UNPROCESSABLE)
    slug = type(exc).__name__.removesuffix("Error").lower()
    return ProblemDetailError(
        status_code=status_code,
        title=_title_of(type(exc)),
        detail=str(exc),
        problem_type=f"{PROBLEM_BASE}/review-{slug}",
    )


__all__ = ["router"]
