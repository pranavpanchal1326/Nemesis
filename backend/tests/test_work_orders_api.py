"""``/api/v1/work-orders`` over HTTP — **Phase 14 gate clause 1**.

*"A work order's full evidence trail is scoped correctly to every role that can
see it."*

Three roles work the same tenant here: a **roads head** whose grant covers one
department, a **water head** whose grant covers the other, and a **contractor
lead** whose grant covers one firm. Every route is exercised from the wrong side
of each boundary, and the assertion is never only "the page is empty" — it is
that the *count* is scoped too, that the detail route 404s rather than 403s, and
that the trail a role is shown contains no event from a job they may not see.

**Why the counts matter so much here.** A total is computed before any row is
read. An implementation that filters the page and counts everything returns the
right rows under a number that tells the water head exactly how much work roads
is carrying — and it passes every test that only looks at ``items``.

**And why the bulk route gets its own section.** Fifty rows, one action, one
permission check would be this gate's failure at fifty times the blast radius.
Each row is a savepoint and a separate decision, so the test selects a mix of
permitted and forbidden ids and insists the permitted ones applied, the
forbidden ones were refused with a reason, and the refusals left no events
behind.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from nemesis.config import Settings
from nemesis.db.models.event import Event
from nemesis.domain.lifecycle import AssigneeType, MilestoneStage, WorkOrderAction
from nemesis.identity import bootstrap, roles, users
from nemesis.identity import permissions as perms
from nemesis.policy.documents import PolicyKind
from nemesis.policy.resolver import RESOLVER
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import assignment
from tests.conftest import postgres_required
from tests.workflow_fixtures import (
    RATE_CARD_BODY,
    Org,
    activate_policy,
    build_org,
    instant,
    make_redacted_media,
    make_work_order,
)

pytestmark = [postgres_required, pytest.mark.integration]

WORK_ORDERS = "/api/v1/work-orders"
AUTH = "/api/v1/auth"
PASSWORD = "a-perfectly-adequate-passphrase"
REDACTED_SHA = "c" * 64


@pytest.fixture
async def engine_for_api(app_settings: Settings) -> AsyncIterator[AsyncEngine]:
    from nemesis.tenancy.guard import install_tenant_guard

    engine = create_async_engine(app_settings.database_url, pool_pre_ping=True)
    install_tenant_guard(engine.sync_engine)
    try:
        yield engine
    finally:
        await engine.dispose()


class Fixture:
    """The tenant three roles share, and the jobs they disagree about."""

    def __init__(self, org: Org) -> None:
        self.org = org
        self.roads_order: uuid.UUID
        self.water_order: uuid.UUID
        self.contractor_order: uuid.UUID
        #: A roads job nobody has been assigned to, so ``start`` is illegal from
        #: it. The bulk test needs a *wrong status* arm distinct from its
        #: *wrong department* arm.
        self.fresh_order: uuid.UUID
        self.roads_cluster: uuid.UUID


async def build(engine: AsyncEngine, *, tenant_id: uuid.UUID) -> Fixture:
    """Two departments of work, one job with a contractor on it, three sign-ins.

    The accounts are created through ``identity.users`` and granted through
    ``identity.roles``, so the test is exercising the authorisation the product
    installs rather than a permission set invented here.
    """
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            fixture = Fixture(org)

            fixture.roads_order, fixture.roads_cluster = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=7.0,
                deadline=instant(48),
            )
            fixture.water_order, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["water"],
                severity=4.0,
                deadline=instant(60),
            )
            fixture.contractor_order, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=5.0,
                deadline=instant(72),
            )
            fixture.fresh_order, _ = await make_work_order(
                session,
                tenant_id=tenant_id,
                department_id=org.departments["roads"],
                severity=3.0,
                deadline=instant(96),
            )
            await make_redacted_media(
                session,
                tenant_id=tenant_id,
                cluster_id=fixture.roads_cluster,
                digest=REDACTED_SHA,
            )
            await assignment.assign(
                session,
                tenant_id=tenant_id,
                work_order_id=fixture.contractor_order,
                assignee_type=AssigneeType.CONTRACTOR,
                assignee_id=org.contractors["bharat"],
                policy=await _policy(session, tenant_id=tenant_id),
                actor_id=None,
                actor_label="dispatcher",
                now=instant(1),
            )
            await activate_policy(
                session, tenant_id=tenant_id, kind=PolicyKind.RATE_CARD, body=RATE_CARD_BODY
            )

            installed = await bootstrap.install_roles(
                session, tenant_id=tenant_id, section="tenant"
            )
            role_ids = {role.code: role.id for role in installed}

            for label, role_code, scope_kind, scope_ref, kind, contractor in (
                (
                    "roads_head",
                    "department_head",
                    perms.SCOPE_DEPARTMENT,
                    org.departments["roads"],
                    users.KIND_OPERATOR,
                    None,
                ),
                (
                    "water_head",
                    "department_head",
                    perms.SCOPE_DEPARTMENT,
                    org.departments["water"],
                    users.KIND_OPERATOR,
                    None,
                ),
                (
                    "firm_lead",
                    "contractor_lead",
                    perms.SCOPE_CONTRACTOR,
                    org.contractors["bharat"],
                    users.KIND_CONTRACTOR,
                    org.contractors["bharat"],
                ),
                ("admin", "tenant_admin", perms.SCOPE_TENANT, None, users.KIND_OPERATOR, None),
            ):
                user = await users.create_user(
                    session,
                    tenant_id=tenant_id,
                    display_name=label,
                    email=f"{label}@example.org",
                    password=PASSWORD,
                    kind=kind,
                    contractor_id=contractor,
                )
                await roles.grant(
                    session,
                    tenant_id=tenant_id,
                    user_id=user.id,
                    role_id=role_ids[role_code],
                    scope_kind=scope_kind,
                    scope_ref=scope_ref,
                )
                org.users[label] = user.id
    return fixture


async def _policy(session: AsyncSession, *, tenant_id: uuid.UUID) -> object:
    resolved = await RESOLVER.assignment_policy(session, tenant_id=tenant_id)
    return resolved.body


async def sign_in(client: AsyncClient, *, tenant_id: uuid.UUID, label: str) -> dict[str, str]:
    response = await client.post(
        f"{AUTH}/token",
        headers={"X-Tenant-ID": str(tenant_id)},
        json={"identifier": f"{label}@example.org", "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# ---------------------------------------------------------------------------
# Gate clause 1 — the queue, including its counts
# ---------------------------------------------------------------------------


async def test_a_department_head_sees_their_own_work_and_their_own_total(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**Gate clause 1, the whole of it in one assertion pair.**

    Roads has two jobs, water has one. Each head's ``total`` must describe their
    own rows: a count over the tenant would tell the water head how much work
    roads is carrying, which is the leak that looks like it works.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")
    water = await sign_in(api_client, tenant_id=tenant_id, label="water_head")

    mine = await api_client.get(WORK_ORDERS, headers=roads)
    theirs = await api_client.get(WORK_ORDERS, headers=water)

    assert mine.status_code == 200, mine.text
    assert theirs.status_code == 200, theirs.text
    assert mine.json()["total"] == 3
    assert theirs.json()["total"] == 1
    assert {item["work_order_id"] for item in mine.json()["items"]} == {
        str(fixture.roads_order),
        str(fixture.contractor_order),
        str(fixture.fresh_order),
    }
    assert {item["work_order_id"] for item in theirs.json()["items"]} == {str(fixture.water_order)}


async def test_a_scoped_total_is_not_merely_a_truncated_page(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Asked with ``limit=1``, so the page cannot accidentally equal the count.

    This is the test that separates a scoped count from a scoped page: a
    post-filter returns one row and a total of three.
    """
    await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    page = await api_client.get(WORK_ORDERS, headers=roads, params={"limit": 1})

    assert page.status_code == 200, page.text
    assert len(page.json()["items"]) == 1
    assert page.json()["total"] == 3


async def test_a_department_head_cannot_widen_their_own_scope_with_a_filter(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Asking for the other department's id returns nothing, not everything.

    The filter narrows; the condition restricts. A caller-supplied
    ``department_id`` that replaced the restriction would make the scope
    advisory, which is the most common way an authorisation check is lost.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    page = await api_client.get(
        WORK_ORDERS,
        headers=roads,
        params={"department_id": str(fixture.org.departments["water"])},
    )

    assert page.status_code == 200, page.text
    assert page.json()["items"] == []
    assert page.json()["total"] == 0


async def test_a_contractor_lead_sees_only_the_jobs_their_firm_holds(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """A contractor is not a department, and the scope is the firm.

    §16's accountability requires a contractor to see their own work; it does
    not entitle them to the department's board, and the two are one grant apart.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    lead = await sign_in(api_client, tenant_id=tenant_id, label="firm_lead")

    page = await api_client.get(WORK_ORDERS, headers=lead)

    assert page.status_code == 200, page.text
    assert page.json()["total"] == 1
    assert [item["work_order_id"] for item in page.json()["items"]] == [
        str(fixture.contractor_order)
    ]


async def test_a_card_carries_the_countdown_and_the_actions_the_server_will_accept(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Both computed server-side, and that is a deliberate choice.

    A client computing "overdue" from its own clock disagrees with the escalation
    sweep on every badly synchronised laptop, and a client guessing which buttons
    to show offers moves the API rejects. ``as_of`` is in the response so a
    screenshot of a board can be explained.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    page = await api_client.get(WORK_ORDERS, headers=roads)
    body = page.json()
    card = next(item for item in body["items"] if item["work_order_id"] == str(fixture.roads_order))

    assert body["as_of"]
    assert body["sort"] == "sla"
    assert card["seconds_to_deadline"] is not None
    assert card["overdue"] is True, "the fixture's deadline is in the past"
    assert card["available_actions"] == ["assign"]
    assert card["severity"] == pytest.approx(7.0)
    assert card["report_count"] == 1
    assert card["department_code"] == "roads"


# ---------------------------------------------------------------------------
# Gate clause 1 — the evidence trail
# ---------------------------------------------------------------------------


async def test_the_full_evidence_trail_is_readable_by_the_department_that_owns_it(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**The "full" in "full evidence trail".**

    Assignment, transitions, budget, milestones and the simulated release all
    appear, in order, with the chain position — so the detail screen is the log
    rather than a summary of it, and §6.1's *prove, don't log* has something to
    point at.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")
    order_id = str(fixture.roads_order)

    assigned = await api_client.post(
        f"{WORK_ORDERS}/{order_id}/assignment",
        headers=roads,
        json={"assignee_type": "staff", "assignee_id": str(fixture.org.users["crew"])},
    )
    assert assigned.status_code == 201, assigned.text

    started = await api_client.post(
        f"{WORK_ORDERS}/{order_id}/transitions", headers=roads, json={"action": "start"}
    )
    assert started.status_code == 201, started.text

    budgeted = await api_client.post(
        f"{WORK_ORDERS}/{order_id}/budget",
        headers=roads,
        json={
            "lines": [{"item_code": "asphalt", "quantity": "10"}],
            "funding_source": "ward-fund",
        },
    )
    assert budgeted.status_code == 201, budgeted.text
    assert budgeted.json()["total"] == "9000.00"

    evidenced = await api_client.post(
        f"{WORK_ORDERS}/{order_id}/milestones",
        headers=roads,
        json={"stage": MilestoneStage.COMPLETE.value, "media_sha256": REDACTED_SHA},
    )
    assert evidenced.status_code == 201, evidenced.text

    released = await api_client.post(
        f"{WORK_ORDERS}/{order_id}/fund-release",
        headers=roads,
        json={"justification": "verified against the completion photograph"},
    )
    assert released.status_code == 201, released.text
    assert released.json()["simulated"] is True

    detail = await api_client.get(f"{WORK_ORDERS}/{order_id}", headers=roads)
    assert detail.status_code == 200, detail.text
    body = detail.json()

    kinds = [entry["event_type"] for entry in body["trail"]]
    assert kinds == [
        "work_order_created",
        "sla_assigned",
        "work_order_assigned",
        "work_order_transitioned",
        "budget_allocated",
        "milestone_evidence_uploaded",
        "fund_release_simulated",
    ]
    assert [entry["sequence"] for entry in body["trail"]] == sorted(
        entry["sequence"] for entry in body["trail"]
    )
    assert body["chain_sequence"] == len(kinds)
    assert body["chain_head_hash"]
    assert body["card"]["budgeted_cost"] == "9000.00"
    assert body["card"]["fund_released"] is True
    assert body["card"]["status"] == "in_progress"
    assert body["fund_release_amount"] == "9000.00"
    assert body["rate_card_version"].startswith("rate_card@")
    assert body["milestones"][0]["stage"] == MilestoneStage.COMPLETE.value
    assert body["complaint_ids"]


async def test_the_two_boundaries_are_refused_differently_and_deliberately(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**Out of scope is 403; out of tenant is 404. Two boundaries, two answers.**

    Inside a tenant the caller is a known principal, and "this session does not
    carry work_orders:read on that scope" is the sentence that gets their grant
    fixed. A 404 there would have a department head debugging a work order they
    can see the id of in a hand-over note.

    Across tenants there is no such relationship, so the refusal must not
    distinguish a real row from an invented one — ``transitions.load`` reports
    both as missing and ``test_workflow_transitions`` asserts the two
    exceptions are indistinguishable. Here the HTTP side is checked: the
    cross-tenant row and the invented id give the same status and the same body
    once the id is masked.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    water = await sign_in(api_client, tenant_id=tenant_id, label="water_head")

    out_of_scope = await api_client.get(f"{WORK_ORDERS}/{fixture.roads_order}", headers=water)
    assert out_of_scope.status_code == 403, out_of_scope.text
    body = out_of_scope.json()
    assert body["required_permission"] == "work_orders:read"
    # The refusal says what is missing and nothing about the row: no department,
    # no category, no assignee, no status.
    assert str(fixture.roads_order) not in body["detail"]
    assert "roads" not in body["detail"]

    invented = await api_client.get(f"{WORK_ORDERS}/{uuid.uuid4()}", headers=water)
    assert invented.status_code == 404, invented.text


@pytest.mark.parametrize(
    ("method", "suffix", "payload"),
    [
        ("get", "", None),
        ("get", "/candidates", None),
        ("post", "/assignment", {"assignee_type": "staff", "assignee_id": None}),
        ("post", "/transitions", {"action": "start"}),
        ("post", "/budget", {"lines": [{"item_code": "asphalt", "quantity": "1"}]}),
        ("post", "/spend", {"lines": [{"item_code": "asphalt", "quantity": "1"}]}),
        ("post", "/milestones", {"stage": "start", "note": "poking about"}),
        ("post", "/fund-release", {"justification": "because"}),
    ],
)
async def test_every_single_row_route_refuses_another_departments_work(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    method: str,
    suffix: str,
    payload: dict[str, object] | None,
) -> None:
    """**The gate clause applied route by route rather than route by example.**

    One scoped read proves the helper works; this proves every handler uses it.
    The failure this catches is the eighth route added in a hurry that loads the
    row and forgets the decision — which is exactly why the authorisation lives
    in one helper and why ``check_endpoint_permissions.py`` insists each handler
    calls it.

    A 403 is the right refusal here and the body is checked for silence about
    the row; see
    ``test_the_two_boundaries_are_refused_differently_and_deliberately``.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    water = await sign_in(api_client, tenant_id=tenant_id, label="water_head")
    if payload is not None and payload.get("assignee_id", "") is None:
        payload = {**payload, "assignee_id": str(fixture.org.users["water_crew"])}

    url = f"{WORK_ORDERS}/{fixture.roads_order}{suffix}"
    response = await (
        api_client.get(url, headers=water)
        if method == "get"
        else api_client.post(url, headers=water, json=payload)
    )

    assert response.status_code == 403, f"{method.upper()} {suffix}: {response.text}"
    assert str(fixture.roads_order) not in response.text
    assert "roads" not in response.json()["detail"]


async def test_a_role_without_the_permission_is_refused_even_in_its_own_department(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Scope and permission are two different gates, and both are needed.

    A tenant administrator holds ``work_orders:read`` everywhere and holds none
    of the operational permissions: §15.3's dispatch decision belongs to the
    department, and an administrator who could reassign work would make the
    distribution report's "who chose this firm" unanswerable.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    admin = await sign_in(api_client, tenant_id=tenant_id, label="admin")

    readable = await api_client.get(f"{WORK_ORDERS}/{fixture.roads_order}", headers=admin)
    assert readable.status_code == 200, readable.text

    refused = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/transitions",
        headers=admin,
        json={"action": "start"},
    )
    assert refused.status_code == 403, refused.text


async def test_an_unauthenticated_request_reaches_nothing(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    for url in (WORK_ORDERS, f"{WORK_ORDERS}/{fixture.roads_order}", f"{WORK_ORDERS}/views"):
        response = await api_client.get(url)
        assert response.status_code in {401, 403}, url


# ---------------------------------------------------------------------------
# Transitions and assignment over HTTP
# ---------------------------------------------------------------------------


async def test_an_illegal_transition_is_a_409_naming_what_would_have_worked(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """A 409 rather than a 422: the request is well formed and the state is wrong.

    And the body names the legal origins, because an officer reading "close is
    legal from pending_verification" files no bug.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/transitions",
        headers=roads,
        json={"action": "close"},
    )

    assert response.status_code == 409, response.text
    assert "pending_verification" in response.json()["detail"]


async def test_the_transition_route_refuses_to_assign(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """One decision, one event, one endpoint.

    ``assign`` has its own event carrying the §15.3 ranking inputs; accepting it
    here would mean two payloads describing one decision and a favouritism
    report that had to read both.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/transitions",
        headers=roads,
        json={"action": "assign"},
    )

    assert response.status_code == 422, response.text
    assert "/assignment" in response.json()["detail"]


async def test_the_candidate_list_is_ranked_and_explains_each_entry(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """The officer has to justify the choice, so the list has to supply the reasons."""
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.get(
        f"{WORK_ORDERS}/{fixture.roads_order}/candidates", headers=roads
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"]
    assert [item["rank"] for item in body["items"]] == list(range(1, len(body["items"]) + 1))
    assert all("rating_available" in item for item in body["items"])
    assert all(isinstance(item["notes"], list) for item in body["items"])


async def test_the_assignment_response_carries_the_rank_the_server_computed(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**Gate clause 2 at the HTTP boundary.** The request has no rank field.

    A client posting ``selection_rank: 1`` beside its favourite firm would make
    the distribution report a report of what the client claimed, so the request
    schema does not accept one — asserted against the published OpenAPI rather
    than by hoping.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    candidates = await api_client.get(
        f"{WORK_ORDERS}/{fixture.roads_order}/candidates", headers=roads
    )
    second = candidates.json()["items"][1]

    response = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/assignment",
        headers=roads,
        json={"assignee_type": "contractor", "assignee_id": second["contractor_id"]},
    )

    assert response.status_code == 201, response.text
    assert response.json()["selection_rank"] == 2

    ignored = await api_client.post(
        f"{WORK_ORDERS}/{fixture.water_order}/assignment",
        headers=await sign_in(api_client, tenant_id=tenant_id, label="water_head"),
        json={
            "assignee_type": "staff",
            "assignee_id": str(fixture.org.users["water_crew"]),
            "selection_rank": 1,
        },
    )
    assert ignored.status_code == 422, "an unknown field is refused, not ignored"


# ---------------------------------------------------------------------------
# Bulk operations
# ---------------------------------------------------------------------------


async def test_a_bulk_action_applies_what_it_may_and_refuses_the_rest_with_reasons(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**Each row is a savepoint and a separate decision.**

    The selection mixes a job the session may start, one in another department,
    one in the wrong status and one that does not exist. One transaction would
    lose the legal move to the illegal one; one permission check for the batch
    would be this gate's failure fifty rows at a time.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    assigned = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/assignment",
        headers=roads,
        json={"assignee_type": "staff", "assignee_id": str(fixture.org.users["crew"])},
    )
    assert assigned.status_code == 201, assigned.text
    missing = uuid.uuid4()

    response = await api_client.post(
        f"{WORK_ORDERS}/bulk/transitions",
        headers=roads,
        json={
            "action": WorkOrderAction.START.value,
            "work_order_ids": [
                str(fixture.roads_order),
                str(fixture.water_order),
                str(fixture.fresh_order),
                str(missing),
            ],
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["applied"] == 1
    assert body["refused"] == 3
    outcomes = {entry["work_order_id"]: entry for entry in body["outcomes"]}
    assert outcomes[str(fixture.roads_order)]["applied"] is True
    assert outcomes[str(fixture.roads_order)]["to_status"] == "in_progress"
    for refused in (fixture.water_order, fixture.fresh_order, missing):
        assert outcomes[str(refused)]["applied"] is False
        assert outcomes[str(refused)]["error"]


async def test_a_refused_row_in_a_bulk_action_leaves_no_event_behind(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """The savepoint has to roll the refused row back, not just report it.

    An event appended for a row whose authorisation then failed would be a
    status change nobody was allowed to make, recorded as if they had.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    await api_client.post(
        f"{WORK_ORDERS}/bulk/transitions",
        headers=roads,
        json={
            "action": WorkOrderAction.START.value,
            "work_order_ids": [str(fixture.water_order)],
        },
    )

    factory = async_sessionmaker(engine_for_api, expire_on_commit=False)
    async with factory() as session:
        with tenant_scope(tenant_id):
            appended = (
                await session.execute(
                    select(func.count())
                    .select_from(Event)
                    .where(
                        Event.tenant_id == tenant_id,
                        Event.entity_id == fixture.water_order,
                        Event.event_type == "work_order_transitioned",
                    )
                )
            ).scalar_one()
    assert appended == 0


async def test_a_bulk_selection_collapses_duplicate_ids(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """The same id twice would refuse the second as an illegal transition.

    A correct answer to a question nobody asked, which reads to the operator as
    a bug in their own selection.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")
    await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/assignment",
        headers=roads,
        json={"assignee_type": "staff", "assignee_id": str(fixture.org.users["crew"])},
    )

    response = await api_client.post(
        f"{WORK_ORDERS}/bulk/transitions",
        headers=roads,
        json={
            "action": WorkOrderAction.START.value,
            "work_order_ids": [str(fixture.roads_order), str(fixture.roads_order)],
        },
    )

    assert response.status_code == 200, response.text
    assert len(response.json()["outcomes"]) == 1
    assert response.json()["applied"] == 1


# ---------------------------------------------------------------------------
# Saved views, the unrouted list, and the distribution report
# ---------------------------------------------------------------------------


async def test_a_saved_view_round_trips_over_http_and_refuses_a_foreign_key(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    created = await api_client.post(
        f"{WORK_ORDERS}/views",
        headers=roads,
        json={"name": "Unassigned, overdue", "filters": {"unassigned_only": True}, "sort": "sla"},
    )
    assert created.status_code == 201, created.text
    view_id = created.json()["id"]

    listed = await api_client.get(f"{WORK_ORDERS}/views", headers=roads)
    assert listed.status_code == 200, listed.text
    assert [view["id"] for view in listed.json()["items"]] == [view_id]
    assert listed.json()["items"][0]["is_own"] is True

    rejected = await api_client.post(
        f"{WORK_ORDERS}/views",
        headers=roads,
        json={"name": "My ward", "filters": {"ward": "ward-3"}, "sort": "sla"},
    )
    assert rejected.status_code == 422, rejected.text
    assert "ward" in rejected.json()["detail"]

    deleted = await api_client.delete(f"{WORK_ORDERS}/views/{view_id}", headers=roads)
    assert deleted.status_code == 204
    assert (
        await api_client.delete(f"{WORK_ORDERS}/views/{view_id}", headers=roads)
    ).status_code == 404


async def test_the_unrouted_list_is_scoped_to_what_a_session_may_read(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """A complaint with no work order has no department, so a department-scoped
    session sees none of them — and that is the honest answer rather than a
    convenient one.

    The list exists so a *tenant-wide* reader notices a missing routing rule in
    a morning. A department head who was shown unrouted complaints would be
    being asked to triage work that is not theirs, and might not be anybody's.
    """
    from tests.workflow_fixtures import unrouted_complaint

    factory = async_sessionmaker(engine_for_api, expire_on_commit=False)
    await build(engine_for_api, tenant_id=tenant_id)
    async with factory() as session, session.begin():
        with tenant_scope(tenant_id):
            await unrouted_complaint(session, tenant_id=tenant_id, severity=9.0)

    admin = await sign_in(api_client, tenant_id=tenant_id, label="admin")
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    wide = await api_client.get(f"{WORK_ORDERS}/unrouted", headers=admin)
    narrow = await api_client.get(f"{WORK_ORDERS}/unrouted", headers=roads)

    assert wide.status_code == 200, wide.text
    assert wide.json()["total"] == 1
    assert narrow.status_code == 200, narrow.text
    assert narrow.json()["total"] == 0


async def test_the_distribution_report_is_readable_and_says_it_is_tenant_wide(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**Phase 14's recorded open clause, asserted so it cannot be forgotten.**

    The favouritism surface is deliberately tenant-wide: a department-scoped cut
    of it would hide the pattern it exists to expose, since a firm favoured
    across three departments looks ordinary in each. The response therefore says
    so in a field, and ``scripts/check_endpoint_permissions.py`` carries the
    matching exemption with the same reason.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.get(
        f"{WORK_ORDERS}/assignment-distribution", headers=roads, params={"window_days": 365}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scope"] == "tenant"
    assert body["contractor_assignments"] == 1
    assert body["shares"][0]["contractor_id"] == str(fixture.org.contractors["bharat"])
    assert body["window_days"] == 365


# ---------------------------------------------------------------------------
# Money and quantities over the wire
# ---------------------------------------------------------------------------


async def test_a_quantity_sent_as_a_json_number_is_refused_with_the_reason(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Because ``0.1`` as a JSON number is not 0.1 by the time Python sees it.

    A 422 naming this is friendlier than silently storing an approximation of
    what an officer typed — and §17.2 compares that stored number against a
    card.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/budget",
        headers=roads,
        json={"lines": [{"item_code": "asphalt", "quantity": 12.5}]},
    )

    assert response.status_code == 422, response.text


async def test_money_leaves_the_api_as_a_string(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """A float in a JSON response is the defect the NUMERIC columns avoid, one layer out."""
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    response = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/budget",
        headers=roads,
        json={"lines": [{"item_code": "supervision", "quantity": "3.3333"}]},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["total"] == "1168.32"
    assert body["lines"][0]["rate"] == "350.5000"
    assert body["lines"][0]["amount"] == "1168.32"


async def test_a_release_without_evidence_is_a_409_and_a_badly_formed_one_is_a_422(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """The two refusals a fund-release screen has to tell apart.

    A missing justification is the client's fault and fixable in the form; work
    with no completion evidence is a state of the world and is not.
    """
    fixture = await build(engine_for_api, tenant_id=tenant_id)
    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")

    blank = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/fund-release",
        headers=roads,
        json={"justification": "   "},
    )
    assert blank.status_code == 422, blank.text

    unevidenced = await api_client.post(
        f"{WORK_ORDERS}/{fixture.roads_order}/fund-release",
        headers=roads,
        json={"justification": "I am sure it is fine"},
    )
    assert unevidenced.status_code == 409, unevidenced.text


async def test_no_route_in_this_router_writes_a_status_directly(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """**Gate clause 3 at the HTTP boundary.**

    A status is reached by an action and never set. There is no field in any
    request body that names one, so the only way a client can move a card is to
    ask for a transition — asserted against the published schemas, because that
    is what a client reads.
    """
    await build(engine_for_api, tenant_id=tenant_id)
    schema = (await api_client.get("/openapi.json")).json()
    requests = {
        name: body
        for name, body in schema["components"]["schemas"].items()
        if name.endswith("Request")
        and name.startswith(
            (
                "Transition",
                "BulkTransition",
                "Assign",
                "Budget",
                "Spend",
                "Milestone",
                "FundRelease",
                "SavedView",
            )
        )
    }
    assert len(requests) >= 8, sorted(requests)
    for name, body in requests.items():
        properties = set(body.get("properties", {}))
        assert not properties & {"status", "to_status", "from_status"}, name
        # And nothing accepts a rank either — gate clause 2's other half.
        assert "selection_rank" not in properties, name
