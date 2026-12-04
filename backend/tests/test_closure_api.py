"""``/closures`` and the work-order closure routes, over HTTP.

Two surfaces with two completely different authorisation models, which is the
reason they are tested together:

**The operator routes** (`POST /work-orders/{id}/closure/verification`,
`GET /work-orders/{id}/closure`) sit behind Phase 13's permissions and scoping.
The tests here add nothing to ``test_work_orders_api``'s scoping arguments; what
they assert is the thing only an HTTP test can: that a client which *invents* a
verdict is refused by the schema rather than believed, and that a comparison
which ran and failed comes back as a 201 with a reason instead of a 4xx.

**The citizen routes** have no operator behind them at all. §22.1 collects no
citizen accounts, so authorisation is possession of the
``submitter_device_fingerprint`` the report was filed with, carried in
``X-Nemesis-Device``. That is a weak bearer identity and
``nemesis/api/v1/closures.py`` says so; what these tests hold is that it is used
*consistently* — scoped in every statement, with one indistinguishable refusal
for every miss, and nothing exposed to a device that the device did not already
file.

**Why the header and not a query string.** A fingerprint in a URL is in every
access log, every proxy's history and every Referer header that leaves the page.
The test asserting that a missing header is a 422 is the one that keeps somebody
from "fixing" a client by moving it.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from nemesis.config import Settings
from nemesis.db.models.closure import ClosureConfirmation
from nemesis.domain.lifecycle import ClosureOutcome, WorkOrderAction
from nemesis.identity import bootstrap, roles, users
from nemesis.identity import permissions as perms
from nemesis.tenancy.context import tenant_scope
from nemesis.trust import stores
from nemesis.workflow import transitions
from tests.closure_fixtures import (
    activate_closure_policy,
    device_fingerprint,
    recoded,
    seed_report_chains,
    store_redacted,
    street_photograph,
)
from tests.conftest import postgres_required
from tests.workflow_fixtures import Org, build_org, instant, make_work_order

pytestmark = [postgres_required, pytest.mark.integration]

WORK_ORDERS = "/api/v1/work-orders"
CLOSURES = "/api/v1/closures"
AUTH = "/api/v1/auth"
PASSWORD = "a-perfectly-adequate-passphrase"
DEVICE_HEADER = "X-Nemesis-Device"

CITIZEN = device_fingerprint(0)
OTHER_CITIZEN = device_fingerprint(1)


def citizen(fingerprint: str, tenant_id: uuid.UUID) -> dict[str, str]:
    """A citizen's headers: the device, and the tenant it is a citizen of.

    ``X-Nemesis-Device`` says *who*; ``X-Tenant-ID`` says *which city*. Neither
    proves anything — ``api.deps`` is explicit that the tenant header is the
    unauthenticated fallback — which is why every statement behind these routes
    is scoped by both and why one wrong pair is one indistinguishable 404.
    """
    return {DEVICE_HEADER: fingerprint, "X-Tenant-ID": str(tenant_id)}


@pytest.fixture
async def engine_for_api(app_settings: Settings) -> AsyncIterator[AsyncEngine]:
    from nemesis.tenancy.guard import install_tenant_guard

    engine = create_async_engine(app_settings.database_url, pool_pre_ping=True)
    install_tenant_guard(engine.sync_engine)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def media_root(app_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Path]:
    """Point the redacted store at the same scratch root the app under test uses.

    Autouse, because a verification route that read the *process* upload root
    while the fixture wrote to a temporary one would 422 on every request with
    "no redacted artefact" — a failure that reads as a product defect and is a
    test-wiring mistake. ``app_settings`` already redirects ``upload_dir``; this
    makes ``trust.stores`` agree with it.
    """
    monkeypatch.setattr("nemesis.trust.stores.get_settings", lambda: app_settings)
    stores.reset()
    yield app_settings.upload_dir
    stores.reset()


class Fixture:
    """One verified-ready job, its reporters, and the people who can act on it."""

    def __init__(self, org: Org) -> None:
        self.org = org
        self.work_order_id: uuid.UUID
        self.cluster_id: uuid.UUID
        self.before: str
        self.after: str
        self.resubmitted: str


async def build(engine: AsyncEngine, *, tenant_id: uuid.UUID) -> Fixture:
    """A roads job in ``pending_verification``, with two stored photographs.

    Not verified: every operator test here is about the verification request
    itself, so the fixture stops one step before it.
    """
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            fixture = Fixture(org)
            fixture.work_order_id, fixture.cluster_id = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                report_count=2,
            )
            await seed_report_chains(session, tenant_id=tenant_id, cluster_id=fixture.cluster_id)
            await activate_closure_policy(session, tenant_id=tenant_id)

            original = street_photograph()
            fixture.before = await store_redacted(
                session, tenant_id=tenant_id, cluster_id=fixture.cluster_id, data=original
            )
            fixture.after = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=fixture.cluster_id,
                data=street_photograph(repaired=True),
            )
            fixture.resubmitted = await store_redacted(
                session,
                tenant_id=tenant_id,
                cluster_id=fixture.cluster_id,
                data=recoded(original),
            )

            await _walk_to_pending(session, tenant_id=tenant_id, fixture=fixture, org=org)

            installed = await bootstrap.install_roles(
                session, tenant_id=tenant_id, section="tenant"
            )
            role_ids = {role.code: role.id for role in installed}
            for label, role_code, scope_ref in (
                ("roads_head", "department_head", org.departments["roads"]),
                # `analyst` carries `work_orders:read` and not
                # `work_orders:verify_closure`: the 403 arm needs somebody who
                # can see the job and not judge it.
                ("viewer", "analyst", None),
            ):
                user = await users.create_user(
                    session,
                    tenant_id=tenant_id,
                    display_name=label,
                    email=f"{label}@example.org",
                    password=PASSWORD,
                    kind=users.KIND_OPERATOR,
                )
                await roles.grant(
                    session,
                    tenant_id=tenant_id,
                    user_id=user.id,
                    role_id=role_ids[role_code],
                    scope_kind=(perms.SCOPE_DEPARTMENT if scope_ref else perms.SCOPE_TENANT),
                    scope_ref=scope_ref,
                )
                org.users[label] = user.id
    return fixture


async def _walk_to_pending(
    session: AsyncSession, *, tenant_id: uuid.UUID, fixture: Fixture, org: Org
) -> None:
    from nemesis.domain.lifecycle import AssigneeType
    from nemesis.policy.documents import AssignmentPolicy
    from nemesis.workflow import assignment

    await assignment.assign(
        session,
        tenant_id=tenant_id,
        work_order_id=fixture.work_order_id,
        assignee_type=AssigneeType.STAFF,
        assignee_id=org.users["crew"],
        policy=AssignmentPolicy(),
        actor_id=None,
        actor_label="dispatcher",
        now=instant(0.5),
    )
    for index, action in enumerate(
        (WorkOrderAction.START, WorkOrderAction.SUBMIT_FOR_VERIFICATION), start=1
    ):
        await transitions.transition(
            session,
            tenant_id=tenant_id,
            work_order_id=fixture.work_order_id,
            action=action,
            actor_id=org.users["crew"],
            actor_label="crew",
            now=instant(index),
        )


async def sign_in(client: AsyncClient, *, tenant_id: uuid.UUID, label: str) -> dict[str, str]:
    response = await client.post(
        f"{AUTH}/token",
        headers={"X-Tenant-ID": str(tenant_id)},
        json={"identifier": f"{label}@example.org", "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _verification(fixture: Fixture, *, after: str | None = None) -> dict[str, str]:
    return {
        "before_media_sha256": fixture.before,
        "after_media_sha256": after or fixture.after,
    }


# ---------------------------------------------------------------------------
# The operator routes
# ---------------------------------------------------------------------------


async def test_a_verification_passes_and_opens_the_window_in_one_request(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """201, with every number behind the verdict and the window it opened.

    §21.2's sequence has no step between a passing comparison and the question,
    so a separate endpoint would create a state the blueprint does not describe:
    a repair verified and nobody asked. The measurements come back because the
    first thing an officer looking at a refusal asks is *how close was it*, and
    a verdict a department cannot interrogate is one it will route around.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    head = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure/verification",
        headers=head,
        json=_verification(fixture),
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["passed"] is True
    assert body["failure_reason"] is None
    assert body["ssim_score"] <= body["ssim_threshold"]
    assert body["perceptual_hash_matched"] is False
    assert body["perceptual_hash_distance"] >= body["perceptual_hash_floor"]
    assert body["comparison_regions"] > 0
    assert body["policy_version"].startswith("closure_policy@")
    assert body["resolved_complaints"] == 2
    assert body["reporters_asked"] == 2
    assert body["confirmation_window_hours"] == 4
    assert body["confirmation_expires_at"]
    assert body["confirmation_channel"] == "in_app"


async def test_a_client_cannot_assert_a_verdict(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**Gate clause 1 at the entrance.** ``passed: true`` is a 422, not a 201.

    ``RequestModel`` refuses unknown fields, so a client that invented the field
    gets an error rather than a false belief. Asserted over HTTP because this is
    the layer where somebody would add it — a "backfill" parameter on a route is
    a two-line change that no domain test would notice.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    head = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure/verification",
        headers=head,
        json={**_verification(fixture), "passed": True},
    )

    assert response.status_code == 422, response.text


async def test_a_failing_comparison_is_a_201_with_a_reason(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """The verification ran; the answer was no. That is not a client error.

    A 4xx here would make "your photographs do not show a repair"
    indistinguishable from "your request was malformed", and the first is an
    ordinary outcome of a working loop. Nobody is asked to confirm anything.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    head = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure/verification",
        headers=head,
        json=_verification(fixture, after=fixture.resubmitted),
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["passed"] is False
    assert body["failure_reason"] == "photograph_resubmitted"
    assert body["perceptual_hash_matched"] is True
    assert body["reporters_asked"] == 0
    assert body["confirmation_expires_at"] is None


async def test_an_unknown_artefact_is_a_422_and_an_unverifiable_status_is_a_409(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """The two refusals a caller can act on, and they are different codes.

    An address that resolves to nothing is the request's problem; a job that has
    not been submitted as finished is the job's. Mapping both to one code would
    make the console's error message a guess.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    head = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    unknown = await api_client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure/verification",
        headers=head,
        json=_verification(fixture, after="b" * 64),
    )
    assert unknown.status_code == 422, unknown.text

    # Return the job to the crew, then try again from `in_progress`.
    rework = await api_client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/transitions",
        headers=head,
        json={"action": "return_for_rework", "reason": "the kerb was not touched"},
    )
    assert rework.status_code in (200, 201), rework.text

    wrong_status = await api_client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure/verification",
        headers=head,
        json=_verification(fixture),
    )
    assert wrong_status.status_code == 409, wrong_status.text


async def test_a_role_without_the_permission_cannot_verify_a_closure(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Reading the job and judging it are separate grants.

    An auditor can see everything and decide nothing — which is the point of the
    role. A 403 rather than a 404 because the permission check is about the
    *action*: the job's existence is not what is being hidden.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    viewer = await sign_in(api_client, tenant_id=tenant_id, label="viewer")

    readable = await api_client.get(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure", headers=viewer
    )
    assert readable.status_code == 200, readable.text

    refused = await api_client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure/verification",
        headers=viewer,
        json=_verification(fixture),
    )
    assert refused.status_code == 403, refused.text


async def test_the_closure_record_distinguishes_the_three_ways_a_job_can_close(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**Gate clause 3 in the API**, as the field that carries it.

    ``confirmation_kind`` is three-valued and never a boolean: ``None`` before
    anything closed, ``citizen_confirmed`` when somebody answered,
    ``auto_unconfirmed`` when nobody did, ``department_closed`` when an officer
    closed the job themselves. A boolean ``confirmed`` with ``auto_confirmed``
    beside it would be one careless client away from showing a city a
    congratulatory number.

    This test walks the citizen-confirmed arm; the other two are covered in
    ``test_closure_confirmation`` at the projection, which is where the field is
    computed from.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    head = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    before_anything = await api_client.get(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure", headers=head
    )
    assert before_anything.status_code == 200, before_anything.text
    assert before_anything.json()["confirmation_kind"] is None
    assert before_anything.json()["ssim_passed"] is None

    verified = await api_client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure/verification",
        headers=head,
        json=_verification(fixture),
    )
    assert verified.status_code == 201, verified.text

    confirmation_id = await _one_pending(engine_for_api, tenant_id=tenant_id)
    answered = await api_client.post(
        f"{CLOSURES}/{confirmation_id}/response",
        headers=citizen(CITIZEN, tenant_id),
        json={"confirmed": True},
    )
    assert answered.status_code == 201, answered.text

    record = await api_client.get(f"{WORK_ORDERS}/{fixture.work_order_id}/closure", headers=head)
    body = record.json()
    assert body["confirmation_kind"] == "citizen_confirmed"
    assert body["status"] == "closed"
    assert body["ssim_passed"] is True
    assert body["reporters_asked"] == 2
    assert body["outcomes"][ClosureOutcome.CONFIRMED.value] == 1
    assert body["outcomes"][ClosureOutcome.PENDING.value] == 1


# ---------------------------------------------------------------------------
# The citizen routes
# ---------------------------------------------------------------------------


async def _one_pending(engine: AsyncEngine, *, tenant_id: uuid.UUID) -> uuid.UUID:
    """The first reporter's open window, read straight from the table."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        with tenant_scope(tenant_id):
            return (
                await session.execute(
                    select(ClosureConfirmation.id)
                    .where(
                        ClosureConfirmation.tenant_id == tenant_id,
                        ClosureConfirmation.device_fingerprint == CITIZEN,
                        ClosureConfirmation.outcome == ClosureOutcome.PENDING.value,
                    )
                    .order_by(ClosureConfirmation.requested_at)
                    .limit(1)
                )
            ).scalar_one()


async def _verify_and_ask(
    client: AsyncClient,
    engine: AsyncEngine,
    *,
    tenant_id: uuid.UUID,
) -> Fixture:
    fixture = await build(engine, tenant_id=tenant_id)
    head = await sign_in(client, tenant_id=tenant_id, label="roads_head")
    response = await client.post(
        f"{WORK_ORDERS}/{fixture.work_order_id}/closure/verification",
        headers=head,
        json=_verification(fixture),
    )
    assert response.status_code == 201, response.text
    return fixture


async def test_a_device_sees_its_own_question_and_another_device_sees_nothing(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Scoped by the header, in the statement.

    Two reporters on one pothole each see one question — their own. A listing
    keyed on the work order rather than the device would show each of them the
    other's window, and answering it would be answering for somebody else.
    """
    await _verify_and_ask(api_client, engine_for_api, tenant_id=tenant_id)

    mine = await api_client.get(f"{CLOSURES}/pending", headers=citizen(CITIZEN, tenant_id))
    theirs = await api_client.get(f"{CLOSURES}/pending", headers=citizen(OTHER_CITIZEN, tenant_id))
    stranger = await api_client.get(
        f"{CLOSURES}/pending", headers=citizen("device-99-" + "0" * 20, tenant_id)
    )

    assert mine.status_code == 200, mine.text
    assert len(mine.json()["confirmations"]) == 1
    assert len(theirs.json()["confirmations"]) == 1
    assert (
        mine.json()["confirmations"][0]["confirmation_id"]
        != theirs.json()["confirmations"][0]["confirmation_id"]
    )
    assert stranger.json()["confirmations"] == []
    # Silence is declared to the citizen, because §21.2 requires the
    # auto-confirmation to be visible and somebody who is not told that saying
    # nothing counts as agreement has not been asked a fair question.
    assert mine.json()["confirmations"][0]["silence_auto_confirms"] is True


async def test_the_fingerprint_travels_in_a_header_and_not_in_the_url(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """A missing header is a 422, and a query parameter is not an alternative.

    A fingerprint in a URL is in every access log, every proxy's history and
    every ``Referer`` that leaves the page — and §11.3 collects it to detect
    coordinated abuse, not to publish it. This test is what stops a client being
    "fixed" by moving it.
    """
    await _verify_and_ask(api_client, engine_for_api, tenant_id=tenant_id)

    tenant_only = {"X-Tenant-ID": str(tenant_id)}
    missing = await api_client.get(f"{CLOSURES}/pending", headers=tenant_only)
    assert missing.status_code == 422, missing.text

    as_query = await api_client.get(
        f"{CLOSURES}/pending?device_fingerprint={CITIZEN}", headers=tenant_only
    )
    assert as_query.status_code == 422, as_query.text


async def test_answering_another_devices_window_is_the_same_404_as_a_guess(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """One indistinguishable refusal, which is the whole of this surface's defence.

    This is the only route an unauthenticated caller can probe with a guessed
    identifier. An error that distinguished "wrong device" from "no such
    window" would turn it into an oracle for which addresses in a city have had
    work done — a map of who is away from home, assembled from status codes.
    """
    await _verify_and_ask(api_client, engine_for_api, tenant_id=tenant_id)
    confirmation_id = await _one_pending(engine_for_api, tenant_id=tenant_id)

    wrong_device = await api_client.post(
        f"{CLOSURES}/{confirmation_id}/response",
        headers=citizen(OTHER_CITIZEN, tenant_id),
        json={"confirmed": True},
    )
    guessed = await api_client.post(
        f"{CLOSURES}/{uuid.uuid4()}/response",
        headers=citizen(CITIZEN, tenant_id),
        json={"confirmed": True},
    )

    assert wrong_device.status_code == 404, wrong_device.text
    assert guessed.status_code == 404, guessed.text
    assert wrong_device.json()["detail"] == guessed.json()["detail"]


async def test_a_dispute_over_http_needs_a_reason_and_reopens_the_job(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """422 without a reason, 200 with one, and the job is back with the crew.

    The citizen's own words go onto the reopening transition untruncated,
    because that sentence is what a crew is sent back on and what a contractor
    answers under §6.5.
    """
    fixture = await _verify_and_ask(api_client, engine_for_api, tenant_id=tenant_id)
    confirmation_id = await _one_pending(engine_for_api, tenant_id=tenant_id)
    head = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    bare = await api_client.post(
        f"{CLOSURES}/{confirmation_id}/response",
        headers=citizen(CITIZEN, tenant_id),
        json={"confirmed": False},
    )
    assert bare.status_code == 422, bare.text

    disputed = await api_client.post(
        f"{CLOSURES}/{confirmation_id}/response",
        headers=citizen(CITIZEN, tenant_id),
        json={"confirmed": False, "reason": "the patch washed out in the first rain"},
    )
    assert disputed.status_code == 201, disputed.text
    assert disputed.json()["outcome"] == ClosureOutcome.DISPUTED.value
    assert disputed.json()["work_order_status"] == "in_progress"

    record = await api_client.get(f"{WORK_ORDERS}/{fixture.work_order_id}/closure", headers=head)
    assert record.json()["dispute_reason"] == "the patch washed out in the first rain"
    assert record.json()["confirmation_kind"] is None, "a reopened job is not closed"


async def test_a_citizen_reads_their_messages_and_marking_one_read_is_idempotent(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """The in-app log, which is §21.1's last hop and the only guaranteed one.

    Marking an unknown id read is a 204 and not a 404, deliberately: this is not
    an action with a consequence, and a 404 here would be an enumeration oracle
    for nothing in return.
    """
    await _verify_and_ask(api_client, engine_for_api, tenant_id=tenant_id)

    inbox = await api_client.get(f"{CLOSURES}/notifications", headers=citizen(CITIZEN, tenant_id))
    assert inbox.status_code == 200, inbox.text
    messages = inbox.json()["messages"]
    assert inbox.json()["unread"] == 1
    assert len(messages) == 1
    assert messages[0]["kind"].startswith("closure.")
    assert messages[0]["read_at"] is None

    for _ in range(2):
        marked = await api_client.post(
            f"{CLOSURES}/notifications/{messages[0]['notification_id']}/read",
            headers=citizen(CITIZEN, tenant_id),
        )
        assert marked.status_code == 204, marked.text

    unknown = await api_client.post(
        f"{CLOSURES}/notifications/{uuid.uuid4()}/read",
        headers=citizen(CITIZEN, tenant_id),
    )
    assert unknown.status_code == 204, unknown.text

    again = await api_client.get(f"{CLOSURES}/notifications", headers=citizen(CITIZEN, tenant_id))
    assert again.json()["messages"][0]["read_at"] is not None
    assert again.json()["unread"] == 0


async def test_the_streak_is_zero_until_a_repair_is_confirmed(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """§21.3's number over HTTP, before and after.

    Zero is an ordinary answer and ``displayable`` is false at it — the tenant's
    ``streak_display_minimum`` is 2 in this fixture, so one confirmed repair is
    counted and not yet shown. The split between ``verified_closures`` and
    ``auto_confirmed_closures`` is on the response because a client that could
    not tell them apart would present silence as success.
    """
    await _verify_and_ask(api_client, engine_for_api, tenant_id=tenant_id)

    before = await api_client.get(f"{CLOSURES}/streak", headers=citizen(CITIZEN, tenant_id))
    assert before.status_code == 200, before.text
    assert before.json()["streak"] == 0
    assert before.json()["displayable"] is False

    confirmation_id = await _one_pending(engine_for_api, tenant_id=tenant_id)
    answered = await api_client.post(
        f"{CLOSURES}/{confirmation_id}/response",
        headers=citizen(CITIZEN, tenant_id),
        json={"confirmed": True},
    )
    assert answered.status_code == 201, answered.text

    after = await api_client.get(f"{CLOSURES}/streak", headers=citizen(CITIZEN, tenant_id))
    body = after.json()
    assert body["streak"] == 1
    assert body["display_minimum"] == 2
    assert body["verified_closures"] == 1
    assert body["auto_confirmed_closures"] == 0
    assert body["displayable"] is False, "the tenant's display minimum is 2"
    assert body["considered"] == 1


async def test_the_citizen_routes_never_name_another_tenant_or_another_device(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    """A fingerprint is not a tenant, and the routes resolve one without being told.

    The device header carries no tenant, so these handlers resolve the tenant
    the same way every other unauthenticated route does. The assertion is that a
    window opened in one city is not answerable from the other with the same
    fingerprint — which is the failure a fingerprint-keyed lookup invites,
    because fingerprints are not globally unique and nothing stops two cities
    seeing the same one.
    """
    first, second = tenants
    await _verify_and_ask(api_client, engine_for_api, tenant_id=first)
    confirmation_id = await _one_pending(engine_for_api, tenant_id=first)

    crossed = await api_client.post(
        f"{CLOSURES}/{confirmation_id}/response",
        headers=citizen(CITIZEN, second),
        json={"confirmed": True},
    )

    assert crossed.status_code in (403, 404), crossed.text
    assert hashlib.sha256(crossed.content).hexdigest() != hashlib.sha256(b"").hexdigest(), (
        "a refusal still carries a problem document"
    )
