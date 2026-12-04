"""§15.6 saved triage-queue views.

**The test that justifies the module is the vocabulary test.** A view that
accepted any JSON object would let somebody save ``{"ward": "ward-3"}`` under
the name "My ward", load it, filter nothing, and be shown *the whole city*. A
wrong view is worse than a missing one because it is the artefact somebody
trusts instead of checking — §E28's argument about honesty tables, applied to a
bookmark.

So the accepted keys live in one tuple, and
``test_the_filter_vocabulary_is_a_projection_of_the_queues_own_signature``
asserts that tuple against ``workflow.queue.list_queue``'s parameters. Adding a
queue filter without extending the vocabulary fails there rather than drifting
quietly into a view that silently does less than its name.

A saved view is also the one table in this package that is **not** event-sourced,
and ADR-0073 holds the argument: a personal query is not a fact about a city, and
an append-only record of somebody's filter preferences is a privacy liability
with no audit value.
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.event import Event
from nemesis.db.models.work_order import WorkOrderSavedView
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import queue, views
from nemesis.workflow.errors import SavedViewError
from tests.conftest import postgres_required
from tests.workflow_fixtures import build_org

pytestmark = [postgres_required, pytest.mark.integration]

#: Parameters of ``list_queue`` that are not filters: the session, the tenant,
#: the paging arguments, the clock, the sort, and the authorisation condition.
#: Named so the vocabulary test fails when a *filter* is added and passes when
#: plumbing is.
NOT_FILTERS = frozenset(
    {
        "session",
        "tenant_id",
        "sort",
        "limit",
        "offset",
        "now",
        "condition",
        "open_only",
    }
)


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    yield
    from nemesis.flags import close_flags

    await close_flags()


# ---------------------------------------------------------------------------
# The vocabulary
# ---------------------------------------------------------------------------


def test_the_filter_vocabulary_is_a_projection_of_the_queues_own_signature() -> None:
    """**The drift test.** Every allowed filter is a parameter of ``list_queue``.

    Both directions are asserted. A key the queue does not read would load
    silently and show the whole city under a name that promised one ward; a
    queue filter missing from the vocabulary means a view that cannot express
    something the board can, which is how a user ends up re-entering the same
    filters every morning and never saving a view again.
    """
    parameters = set(inspect.signature(queue.list_queue).parameters) - NOT_FILTERS

    assert set(views.ALLOWED_FILTERS) == parameters, (
        "workflow.queue.list_queue and workflow.views.ALLOWED_FILTERS have drifted. "
        "Extend ALLOWED_FILTERS (and its type handling) or add the new parameter to "
        "NOT_FILTERS if it is plumbing rather than a filter."
    )
    assert tuple(sorted(views.ALLOWED_FILTERS)) == views.ALLOWED_FILTERS


def test_a_key_the_queue_does_not_read_is_refused_with_the_legal_set_named() -> None:
    """``ward`` is the realistic mistake, because the *cards* show a ward."""
    with pytest.raises(SavedViewError) as raised:
        views.validate({"ward": "ward-3"}, sort=queue.SORT_SLA)
    message = str(raised.value)
    assert "ward" in message
    assert "whole city" in message
    for allowed in views.ALLOWED_FILTERS:
        assert allowed in message


def test_a_boolean_filter_must_be_a_boolean() -> None:
    """``"yes"`` would be truthy forever and nobody could see why.

    The failure is silent and permanent: a board that shows only overdue work
    when the user turned the filter off, with no error anywhere.
    """
    with pytest.raises(SavedViewError) as raised:
        views.validate({"overdue_only": "yes"}, sort=queue.SORT_SLA)
    assert "truthy forever" in str(raised.value)


def test_a_false_boolean_is_dropped_rather_than_stored() -> None:
    """So two views that behave identically compare equal.

    Storing ``overdue_only: false`` adds a key that means the default, and the
    first consequence is a "duplicate view" check that cannot see the duplicate.
    """
    assert views.validate({"overdue_only": False}, sort=queue.SORT_SLA) == {}
    assert views.validate({"overdue_only": True}, sort=queue.SORT_SLA) == {"overdue_only": True}


def test_a_uuid_filter_is_normalised_to_its_canonical_string() -> None:
    """One spelling per department, so two views of one board are one view."""
    department = uuid.uuid4()
    cleaned = views.validate({"department_id": str(department).upper()}, sort=queue.SORT_SEVERITY)
    assert cleaned == {"department_id": str(department)}

    with pytest.raises(SavedViewError) as raised:
        views.validate({"department_id": "not-a-uuid"}, sort=queue.SORT_SLA)
    assert "must be a UUID" in str(raised.value)


def test_a_string_filter_must_be_a_non_empty_string() -> None:
    with pytest.raises(SavedViewError):
        views.validate({"status": ""}, sort=queue.SORT_SLA)
    with pytest.raises(SavedViewError):
        views.validate({"status": 3}, sort=queue.SORT_SLA)
    assert views.validate({"status": "assigned"}, sort=queue.SORT_SLA) == {"status": "assigned"}


def test_a_view_can_only_be_saved_against_a_sort_the_queue_offers() -> None:
    """A stored sort the queue would reject is a view that 422s when it is opened."""
    with pytest.raises(SavedViewError) as raised:
        views.validate({}, sort="whatever")
    assert "sort must be one of" in str(raised.value)
    for sort in queue.SORTS:
        assert views.validate({}, sort=sort) == {}


# ---------------------------------------------------------------------------
# Saving, listing, deleting
# ---------------------------------------------------------------------------


async def test_a_saved_view_round_trips_with_its_filters_normalised(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            created = await views.create(
                session,
                tenant_id=tenant_id,
                owner_id=org.users["crew"],
                name="  My overdue roads work  ",
                filters={
                    "department_id": str(org.departments["roads"]),
                    "overdue_only": True,
                    "unassigned_only": False,
                },
                sort=queue.SORT_SLA,
                is_shared=False,
                department_id=None,
            )

            assert created.name == "My overdue roads work"
            assert created.filters == {
                "department_id": str(org.departments["roads"]),
                "overdue_only": True,
            }
            assert created.is_own is True
            assert created.is_shared is False

            listed = await views.list_for(session, tenant_id=tenant_id, viewer_id=org.users["crew"])
            assert [view.id for view in listed] == [created.id]


async def test_a_views_filters_actually_drive_the_queue(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**What makes the vocabulary test more than a style rule.**

    The stored filters are splatted into ``list_queue`` and the result is
    compared with the same call made directly. A view whose keys the queue
    ignored would pass every other test in this file and show the wrong board.
    """
    from tests.workflow_fixtures import instant, make_work_order

    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            mine, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )
            await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["water"]
            )
            view = await views.create(
                session,
                tenant_id=tenant_id,
                owner_id=org.users["crew"],
                name="Roads",
                filters={"department_id": str(org.departments["roads"])},
                sort=queue.SORT_SLA,
                is_shared=False,
                department_id=None,
            )

            rows, total = await queue.list_queue(
                session,
                tenant_id=tenant_id,
                now=instant(1),
                sort=view.sort,
                department_id=uuid.UUID(view.filters["department_id"]),
            )

    assert total == 1
    assert [row.work_order_id for row in rows] == [mine]


async def test_two_views_of_one_persons_cannot_share_a_name(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Reported as the conflict it is, from the constraint rather than a check.

    Checking first with a SELECT would be a race: two tabs saving the same name
    would both pass the check and one would still fail in the database.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for _ in range(1):
                await views.create(
                    session,
                    tenant_id=tenant_id,
                    owner_id=org.users["crew"],
                    name="Mine",
                    filters={},
                    sort=queue.SORT_SLA,
                    is_shared=False,
                    department_id=None,
                )
            with pytest.raises(SavedViewError) as raised:
                await views.create(
                    session,
                    tenant_id=tenant_id,
                    owner_id=org.users["crew"],
                    name="Mine",
                    filters={},
                    sort=queue.SORT_SEVERITY,
                    is_shared=False,
                    department_id=None,
                )
    assert "already has a view named" in str(raised.value)


async def test_two_different_people_may_each_have_a_view_called_mine(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """The uniqueness is per owner, because the name is personal."""
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for label in ("crew", "water_crew"):
                await views.create(
                    session,
                    tenant_id=tenant_id,
                    owner_id=org.users[label],
                    name="Mine",
                    filters={},
                    sort=queue.SORT_SLA,
                    is_shared=False,
                    department_id=None,
                )
            total = (
                await session.execute(
                    select(func.count())
                    .select_from(WorkOrderSavedView)
                    .where(WorkOrderSavedView.tenant_id == tenant_id)
                )
            ).scalar_one()
    assert total == 2


async def test_a_nameless_view_and_an_overlong_name_are_both_refused(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for name in ("   ", "x" * (views.MAX_NAME_LENGTH + 1)):
                with pytest.raises(SavedViewError):
                    await views.create(
                        session,
                        tenant_id=tenant_id,
                        owner_id=org.users["crew"],
                        name=name,
                        filters={},
                        sort=queue.SORT_SLA,
                        is_shared=False,
                        department_id=None,
                    )


async def test_a_shared_view_must_name_the_department_it_is_shared_with(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A view shared tenant-wide is one person's bookmark promoted to configuration.

    With nobody responsible for deleting it. A department is the smallest group
    that has somebody who can be asked, so sharing requires one — enforced here
    and again by a check constraint on the table, because a policy can be edited
    and a row that is already wrong cannot be fixed by editing it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            with pytest.raises(SavedViewError) as raised:
                await views.create(
                    session,
                    tenant_id=tenant_id,
                    owner_id=org.users["crew"],
                    name="Everyone's",
                    filters={},
                    sort=queue.SORT_SLA,
                    is_shared=True,
                    department_id=None,
                )
            assert "unowned configuration" in str(raised.value)

            shared = await views.create(
                session,
                tenant_id=tenant_id,
                owner_id=org.users["crew"],
                name="Roads team board",
                filters={"unassigned_only": True},
                sort=queue.SORT_SLA,
                is_shared=True,
                department_id=org.departments["roads"],
            )
    assert shared.is_shared is True
    assert shared.department_id == org.departments["roads"]


async def test_a_shared_view_is_listed_for_somebody_else_and_marked_not_theirs(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """``is_own`` is what lets a client show a delete button only where it works.

    The listing deliberately returns shared rows without narrowing them by the
    viewer's departments: whose departments those are is Phase 13's answer, and
    ``api.v1.work_orders`` applies the visibility condition on top.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            await views.create(
                session,
                tenant_id=tenant_id,
                owner_id=org.users["crew"],
                name="Roads team board",
                filters={},
                sort=queue.SORT_SLA,
                is_shared=True,
                department_id=org.departments["roads"],
            )
            await views.create(
                session,
                tenant_id=tenant_id,
                owner_id=org.users["crew"],
                name="Only mine",
                filters={},
                sort=queue.SORT_SLA,
                is_shared=False,
                department_id=None,
            )

            theirs = await views.list_for(
                session, tenant_id=tenant_id, viewer_id=org.users["water_crew"]
            )
            own = await views.list_for(session, tenant_id=tenant_id, viewer_id=org.users["crew"])

    assert [view.name for view in theirs] == ["Roads team board"]
    assert theirs[0].is_own is False
    assert [view.name for view in own] == ["Only mine", "Roads team board"]
    assert all(view.is_own for view in own)


async def test_a_person_cannot_hoard_more_views_than_the_limit(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A bound, because an unbounded personal list is an unbounded response."""
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            for index in range(views.MAX_VIEWS_PER_USER):
                await views.create(
                    session,
                    tenant_id=tenant_id,
                    owner_id=org.users["crew"],
                    name=f"View {index}",
                    filters={},
                    sort=queue.SORT_SLA,
                    is_shared=False,
                    department_id=None,
                )
            with pytest.raises(SavedViewError) as raised:
                await views.create(
                    session,
                    tenant_id=tenant_id,
                    owner_id=org.users["crew"],
                    name="One too many",
                    filters={},
                    sort=queue.SORT_SLA,
                    is_shared=False,
                    department_id=None,
                )
    assert str(views.MAX_VIEWS_PER_USER) in str(raised.value)


async def test_only_the_owner_can_delete_a_view(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Scoped to the owner in the statement, and a miss reports ``False``.

    The known limit, which ``docs/BACKLOG.md`` carries: a department head cannot
    delete a shared view they do not own. The workaround is that a shared view
    can be filtered out of a board without being deleted, and the asymmetry is
    recorded rather than designed.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            view = await views.create(
                session,
                tenant_id=tenant_id,
                owner_id=org.users["crew"],
                name="Mine",
                filters={},
                sort=queue.SORT_SLA,
                is_shared=True,
                department_id=org.departments["roads"],
            )

            assert (
                await views.remove(
                    session,
                    tenant_id=tenant_id,
                    view_id=view.id,
                    owner_id=org.users["water_crew"],
                )
                is False
            )
            assert (
                await views.remove(
                    session, tenant_id=tenant_id, view_id=uuid.uuid4(), owner_id=org.users["crew"]
                )
                is False
            )
            assert (
                await views.remove(
                    session, tenant_id=tenant_id, view_id=view.id, owner_id=org.users["crew"]
                )
                is True
            )
            assert (
                await views.count_for(session, tenant_id=tenant_id, owner_id=org.users["crew"]) == 0
            )


async def test_another_tenants_views_are_invisible(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    other_tenant_id: uuid.UUID,
) -> None:
    async with sessions() as session, session.begin():
        with tenant_scope(other_tenant_id):
            foreign = await build_org(session, tenant_id=other_tenant_id)
            await views.create(
                session,
                tenant_id=other_tenant_id,
                owner_id=foreign.users["crew"],
                name="Shared elsewhere",
                filters={},
                sort=queue.SORT_SLA,
                is_shared=True,
                department_id=foreign.departments["roads"],
            )
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            listed = await views.list_for(session, tenant_id=tenant_id, viewer_id=org.users["crew"])
    assert listed == ()


async def test_saving_a_view_appends_no_event(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**ADR-0073, asserted.**

    A saved view is a personal query, not a fact about a city. An append-only
    record of somebody's filter preferences is a privacy liability with no audit
    value — so this is the one table in the package that is not event-sourced,
    and the absence is checked rather than described.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            view = await views.create(
                session,
                tenant_id=tenant_id,
                owner_id=org.users["crew"],
                name="Mine",
                filters={},
                sort=queue.SORT_SLA,
                is_shared=False,
                department_id=None,
            )
            await views.remove(
                session, tenant_id=tenant_id, view_id=view.id, owner_id=org.users["crew"]
            )
            events = (
                await session.execute(
                    select(func.count()).select_from(Event).where(Event.tenant_id == tenant_id)
                )
            ).scalar_one()
    assert events == 0
