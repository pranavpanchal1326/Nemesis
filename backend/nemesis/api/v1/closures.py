"""§21.2's citizen side — the confirmation, the dispute, and the in-app log.

**These are the only unauthenticated *write* endpoints in the product**, which
is the fact that shapes every decision here. Complaint submission is the other
one and it creates a row; this one changes the status of a work order a city is
accountable for. So:

* **The device fingerprint arrives in a header, never in the path or the query
  string.** ``X-Nemesis-Device`` on every route, including the reads. A
  fingerprint in a URL is a fingerprint in an access log, a proxy cache key, a
  browser history entry and a ``Referer``; §22 forbids it leaving the system and
  a query string is the easiest way for it to leak without anybody writing code
  to leak it.
* **Authorisation is possession of that fingerprint, and that is argued rather
  than assumed.** It is a weak bearer identity — resettable, forgeable, shared
  on a kiosk — and it is the only citizen identity this product has, because
  §22.1's posture collects no contact details at all. It is also not an
  escalation: the same string was required to submit the report, and a holder
  could already read the complaint through the public API. ADR-0078 has the
  limits and the fix that would replace it.
* **Every miss is the same 404.** A window that does not exist, one belonging to
  another device, one already answered and one whose 48 hours have run all
  return identically. These paths take a caller-supplied identifier with no
  credential behind it, and an error that distinguished the cases would be an
  oracle for which of a city's reports have been repaired.
* **Rate limited on the same bucket as submission.** A confirmation is cheap and
  a dispute reopens work; neither should be free to issue in a loop.

**What is deliberately not here.** No endpoint confirms a closure on behalf of
somebody else, no endpoint accepts a confirmation without a window, and there is
no endpoint that reveals a fingerprint — the reads take one and return rows, and
never the other way round.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from nemesis.api.deps import ConfigDep, SessionDep, TenantContext, TenantDep
from nemesis.api.errors import (
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_422_UNPROCESSABLE,
    HTTP_429_TOO_MANY_REQUESTS,
    PROBLEM_BASE,
    ProblemDetailError,
)
from nemesis.api.identity_deps import public
from nemesis.api.ratelimit import get_limiter
from nemesis.closure import confirmation, notifications, streaks
from nemesis.closure.errors import (
    ClosureConflictError,
    ClosureError,
    ConfirmationNotFoundError,
)
from nemesis.config import Settings
from nemesis.db.models.closure import CitizenNotification
from nemesis.observability.logging import get_correlation_id
from nemesis.policy.resolver import RESOLVER
from nemesis.tenancy.context import tenant_scope

router = APIRouter(tags=["closures"])

#: The header the citizen's device presents. Named for what it is rather than
#: as an ``Authorization`` scheme, because calling it authorization would
#: overstate it: see the module docstring and ADR-0078.
DEVICE_HEADER: Final = "X-Nemesis-Device"

#: How many in-app messages one read returns. A citizen with more than this many
#: notifications has a reporting history worth paging, and an unbounded read on
#: an unauthenticated endpoint is a denial of service shaped like a feature.
NOTIFICATION_PAGE: Final = 50

DeviceDep = Annotated[str, Header(alias=DEVICE_HEADER, min_length=8, max_length=128)]


class ApiModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class ConfirmationResponseRequest(BaseModel):
    """A citizen's answer. Extras refused, for ``RequestModel``'s reason.

    The fingerprint is **not** a field here: it is the header, so there is no
    request in which the body and the header could disagree about who is
    answering.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    confirmed: bool
    #: Required when disputing — §21.2's dispute reopens work and is what a
    #: contractor answers under §6.5. Validated in ``closure.confirmation`` so
    #: the rule has one home; the field is optional here because a confirmation
    #: genuinely needs no words.
    reason: str | None = Field(default=None, max_length=confirmation.MAX_REASON_LENGTH)


class PendingConfirmation(ApiModel):
    """One open question, as the citizen's client renders it."""

    confirmation_id: uuid.UUID
    complaint_id: uuid.UUID
    work_order_id: uuid.UUID
    requested_at: str
    expires_at: str
    window_hours: int
    #: What happens if they say nothing. Returned because §21.2 requires the
    #: auto-confirmation to be *visible*, and a citizen who is not told that
    #: silence counts as agreement has not been asked a fair question.
    #: ``False`` when the tenant has turned auto-confirmation off, in which case
    #: silence leaves the job open.
    silence_auto_confirms: bool


class PendingConfirmationList(ApiModel):
    confirmations: list[PendingConfirmation]


class ConfirmationResult(ApiModel):
    confirmation_id: uuid.UUID
    work_order_id: uuid.UUID
    outcome: str
    #: Whether this answer is what moved the job. ``False`` when another
    #: reporter had already answered — returned rather than hidden, because a
    #: client that said "this is now closed" to the second confirmer would be
    #: telling them their answer did something it did not.
    decided_work_order: bool
    work_order_status: str


class CitizenMessage(ApiModel):
    """One in-app message — §21.1's guaranteed last hop.

    ``kind`` and ``body`` rather than a sentence: §19's rule is that the backend
    sends keys and the browser owns the words, and a message persisted in
    English stays English after the citizen switches locale.
    """

    notification_id: uuid.UUID
    kind: str
    body: dict[str, object]
    created_at: str
    read_at: str | None
    #: Which hop carried it, or ``None`` while the chain has not run. Exposed
    #: because a client can then say "we could not reach your phone" honestly
    #: instead of implying a push that never happened.
    delivered_channel: str | None


class CitizenMessageList(ApiModel):
    messages: list[CitizenMessage]
    unread: int


class StreakResponse(ApiModel):
    """§21.3's retention signal, with its own limits in the payload.

    **``auto_confirmed_closures`` is reported and does not count towards the
    streak.** §21.3's mechanic is about *photo-verified* closures a citizen
    confirmed; a report that closed because nobody answered is not evidence to
    that citizen that anything changed, and counting it would make the signal
    strongest exactly where the product is performing worst.

    There is no priority field and there will not be one until this product has
    a real citizen identity — ``closure.streaks`` is the argument.
    """

    streak: int
    displayable: bool
    display_minimum: int
    considered: int
    verified_closures: int
    auto_confirmed_closures: int
    truncated: bool
    last_confirmed_at: str | None


@router.get(
    "/closures/pending",
    response_model=PendingConfirmationList,
    summary="The §21.2 confirmation windows this device can answer",
    dependencies=[Depends(public())],
)
async def pending_confirmations(
    device: DeviceDep,
    tenant: TenantDep,
    session: SessionDep,
) -> PendingConfirmationList:
    """Open, unexpired questions for one device.

    Expired windows are excluded even though the sweep may not have reached
    them, so a citizen is never shown a question whose answer the next Beat tick
    would overwrite. The window is the promise; the sweep is only how it is kept.
    """
    with tenant_scope(tenant.id):
        policy = (await RESOLVER.closure_policy(session, tenant_id=tenant.id)).body
        rows = await confirmation.pending_for_device(
            session, tenant_id=tenant.id, device_fingerprint=device
        )
    return PendingConfirmationList(
        confirmations=[
            PendingConfirmation(
                confirmation_id=row.id,
                complaint_id=row.complaint_id,
                work_order_id=row.work_order_id,
                requested_at=row.requested_at.isoformat(),
                expires_at=row.expires_at.isoformat(),
                window_hours=row.window_hours,
                silence_auto_confirms=policy.auto_confirm_unconfirmed,
            )
            for row in rows
        ]
    )


@router.post(
    "/closures/{confirmation_id}/response",
    response_model=ConfirmationResult,
    status_code=status.HTTP_201_CREATED,
    summary="Confirm or dispute a closure (§21.2)",
    dependencies=[Depends(public())],
)
async def respond_to_closure(
    confirmation_id: uuid.UUID,
    body: ConfirmationResponseRequest,
    device: DeviceDep,
    request: Request,
    tenant: TenantDep,
    session: SessionDep,
    settings: ConfigDep,
) -> ConfirmationResult:
    """§3.1's fourth step, as an endpoint. The mechanism to dispute.

    A dispute reopens the job when the tenant's policy says so, which is the
    default — "the citizen disputed it and a form was filed" is step 4 with
    extra screens.
    """
    await _enforce_rate_limit(
        settings=settings, tenant=tenant, device_fingerprint=device, request=request
    )
    with tenant_scope(tenant.id):
        policy = (await RESOLVER.closure_policy(session, tenant_id=tenant.id)).body
        try:
            result = await confirmation.respond(
                session,
                tenant_id=tenant.id,
                confirmation_id=confirmation_id,
                device_fingerprint=device,
                confirmed=body.confirmed,
                reason=body.reason,
                policy=policy,
                correlation_id=get_correlation_id(),
            )
        except ClosureError as exc:
            raise _problem(exc) from exc
    return ConfirmationResult(
        confirmation_id=result.confirmation_id,
        work_order_id=result.work_order_id,
        outcome=result.outcome,
        decided_work_order=result.decided_work_order,
        work_order_status=result.work_order_status,
    )


@router.get(
    "/closures/notifications",
    response_model=CitizenMessageList,
    summary="§21.1's in-app log — the hop that cannot fail",
    dependencies=[Depends(public())],
)
async def list_notifications(
    device: DeviceDep,
    tenant: TenantDep,
    session: SessionDep,
) -> CitizenMessageList:
    """Every message for this device, newest first.

    This endpoint *is* §21.1's last hop: the rows exist from the moment a
    closure commits, so a citizen's next visit reads them whether or not any
    transport worked. That is why ``closure.notifications`` treats a chain that
    pushed nothing as ``exhausted`` rather than as an error.
    """
    with tenant_scope(tenant.id):
        rows = (
            (
                await session.execute(
                    select(CitizenNotification)
                    .where(
                        CitizenNotification.tenant_id == tenant.id,
                        CitizenNotification.device_fingerprint == device,
                    )
                    .order_by(CitizenNotification.created_at.desc(), CitizenNotification.id.desc())
                    .limit(NOTIFICATION_PAGE)
                )
            )
            .scalars()
            .all()
        )
    return CitizenMessageList(
        messages=[
            CitizenMessage(
                notification_id=row.id,
                kind=row.kind,
                body=row.body,
                created_at=row.created_at.isoformat(),
                read_at=row.read_at.isoformat() if row.read_at else None,
                delivered_channel=row.delivered_channel,
            )
            for row in rows
        ],
        unread=sum(1 for row in rows if row.read_at is None),
    )


@router.post(
    "/closures/notifications/{notification_id}/read",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Mark an in-app message read",
    dependencies=[Depends(public())],
)
async def mark_notification_read(
    notification_id: uuid.UUID,
    device: DeviceDep,
    tenant: TenantDep,
    session: SessionDep,
) -> None:
    """204 whether or not it matched.

    **Deliberately not a 404 on a miss**, unlike the confirmation route. Marking
    a message read has no consequence anybody could care about, so the only
    thing a 404 would add is an enumeration oracle — and the scoping is still in
    the statement, so another device's message is never actually marked.
    """
    with tenant_scope(tenant.id):
        await notifications.mark_read(
            session,
            tenant_id=tenant.id,
            notification_id=notification_id,
            device_fingerprint=device,
        )


@router.get(
    "/closures/streak",
    response_model=StreakResponse,
    summary="§21.3's resolution streak for this device",
    dependencies=[Depends(public())],
)
async def resolution_streak(
    device: DeviceDep,
    tenant: TenantDep,
    session: SessionDep,
) -> StreakResponse:
    """§21.3's retention signal, shown only to the device that earned it.

    **Shipped as the visible streak and not as the priority boost §21.3 also
    mentions**, and ``closure.streaks`` is the argument: a queue-position lever
    driven by a resettable, self-asserted device fingerprint would be the fraud
    §11.3 exists to detect, built in by the accountability feature. Nothing in
    ``severity`` or ``sla`` reads this, and a CI check asserts that rather than
    trusting it.
    """
    with tenant_scope(tenant.id):
        policy = (await RESOLVER.closure_policy(session, tenant_id=tenant.id)).body
        streak = await streaks.streak_for_device(
            session,
            tenant_id=tenant.id,
            device_fingerprint=device,
            display_minimum=policy.streak_display_minimum,
        )
    return StreakResponse(
        streak=streak.length,
        displayable=streak.displayable,
        display_minimum=policy.streak_display_minimum,
        considered=streak.considered,
        verified_closures=streak.verified_closures,
        auto_confirmed_closures=streak.auto_confirmed_closures,
        truncated=streak.truncated,
        last_confirmed_at=(
            streak.last_confirmed_at.isoformat() if streak.last_confirmed_at else None
        ),
    )


async def _enforce_rate_limit(
    *, settings: Settings, tenant: TenantContext, device_fingerprint: str, request: Request
) -> None:
    """Spend one token, or refuse with a Retry-After.

    The same bucket as submission and the same identity, for the reason
    ``api.v1.complaints._enforce_rate_limit`` gives: §11.3 already treats the
    fingerprint as the unit of abuse, and the peer address is the only thing
    available when a client omits one — which a client trying to evade a limit
    certainly will.
    """
    limiter = get_limiter(settings.redis_url, settings.rate_limit)
    identity = device_fingerprint or (request.client.host if request.client else "unknown")
    decision = await limiter.check(tenant_id=tenant.id, plan=tenant.plan, identity=identity)
    if decision.allowed:
        return
    raise ProblemDetailError(
        status_code=HTTP_429_TOO_MANY_REQUESTS,
        title="Rate limit exceeded",
        detail=(
            f"The {decision.tier} tier allows a limited number of requests. "
            f"Retry in {decision.retry_after_seconds} seconds."
        ),
        problem_type=f"{PROBLEM_BASE}/rate-limited",
        extra={"retry_after_seconds": decision.retry_after_seconds, "tier": decision.tier},
    )


def _problem(exc: ClosureError) -> ProblemDetailError:
    """Map a closure failure to a problem detail.

    ``ConfirmationNotFoundError`` is a 404 and says nothing about which of the
    four misses it was — see the module docstring. Everything else keeps the
    shape ``api.v1.work_orders._problem`` uses, so a client sees one vocabulary
    across both sides of the loop.
    """
    if isinstance(exc, ConfirmationNotFoundError):
        status_code = HTTP_404_NOT_FOUND
    elif isinstance(exc, ClosureConflictError):
        status_code = HTTP_409_CONFLICT
    else:
        status_code = HTTP_422_UNPROCESSABLE
    slug = type(exc).__name__.removesuffix("Error").lower()
    return ProblemDetailError(
        status_code=status_code,
        title=type(exc).__name__.removesuffix("Error"),
        detail=str(exc),
        problem_type=f"{PROBLEM_BASE}/closure-{slug}",
    )


__all__ = ["DEVICE_HEADER", "router"]
