"""Saved triage-queue views — §15.6, for departments with more work than screen.

**A view stores the queue's own filter vocabulary, and it is validated against
it.** The alternative — accepting any JSON object — produces the failure this
module exists to prevent: a view saved with ``ward`` when the queue's filter is
called ``zone`` loads silently, filters nothing, and shows an officer *the whole
city* under a name that says "my ward". A wrong view is worse than a missing one
because it is the artefact somebody trusts instead of checking, which is §E28's
argument about honesty tables applied to a bookmark.

So the accepted keys live in one tuple, the queue function's signature is the
only thing that may extend it, and a key outside it is a 422 naming the legal
set.

**Not event-sourced.** ``db.models.work_order.WorkOrderSavedView`` carries the
argument and ADR-0073 holds it in full: a saved view is a personal query, not a
fact about a city, and an append-only record of somebody's filter preferences is
a privacy liability with no audit value.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.work_order import WorkOrderSavedView
from nemesis.observability.logging import get_logger
from nemesis.workflow.errors import SavedViewError
from nemesis.workflow.queue import SORTS

log = get_logger(__name__)

#: Filter keys a view may store. Every one is a parameter of
#: ``workflow.queue.list_queue`` — the list is a projection of that signature,
#: not a second vocabulary, and ``test_saved_views.py`` asserts the two agree so
#: adding a queue filter without extending this fails rather than drifting.
ALLOWED_FILTERS: Final[tuple[str, ...]] = (
    "assigned_to_id",
    "department_id",
    "overdue_only",
    "status",
    "unassigned_only",
)

#: Filters whose value is a boolean, and those whose value is a UUID. Checked,
#: because a view that stored ``"overdue_only": "yes"`` would be truthy forever
#: and nobody would be able to see why their board looked wrong.
_BOOLEAN_FILTERS: Final[frozenset[str]] = frozenset({"overdue_only", "unassigned_only"})
_UUID_FILTERS: Final[frozenset[str]] = frozenset({"assigned_to_id", "department_id"})

MAX_NAME_LENGTH = 120
MAX_VIEWS_PER_USER = 50


@dataclass(frozen=True, slots=True)
class SavedView:
    id: uuid.UUID
    name: str
    filters: dict[str, Any]
    sort: str
    is_shared: bool
    owner_id: uuid.UUID
    department_id: uuid.UUID | None
    is_own: bool


def validate(filters: Mapping[str, Any], *, sort: str) -> dict[str, Any]:
    """Normalise a view's filters, or refuse with the legal vocabulary named."""
    if sort not in SORTS:
        raise SavedViewError(f"sort must be one of {', '.join(SORTS)}, not {sort!r}")

    unknown = sorted(set(filters) - set(ALLOWED_FILTERS))
    if unknown:
        raise SavedViewError(
            f"unknown filter(s) {', '.join(unknown)}. A view may filter on "
            f"{', '.join(ALLOWED_FILTERS)} — a key the queue does not read would load "
            f"silently and show the whole city under a name that promised one ward."
        )

    cleaned: dict[str, Any] = {}
    for key, value in filters.items():
        if key in _BOOLEAN_FILTERS:
            if not isinstance(value, bool):
                raise SavedViewError(
                    f"{key} must be true or false, not {value!r}. A string here would be "
                    f"truthy forever."
                )
            if value:
                # A false boolean filter is the default, so storing it adds a
                # key that means nothing. Dropping it keeps two views that
                # behave identically from comparing unequal.
                cleaned[key] = True
            continue
        if key in _UUID_FILTERS:
            try:
                cleaned[key] = str(uuid.UUID(str(value)))
            except ValueError as exc:
                raise SavedViewError(f"{key} must be a UUID, not {value!r}") from exc
            continue
        if not isinstance(value, str) or not value:
            raise SavedViewError(f"{key} must be a non-empty string, not {value!r}")
        cleaned[key] = value
    return cleaned


async def create(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    name: str,
    filters: Mapping[str, Any],
    sort: str,
    is_shared: bool,
    department_id: uuid.UUID | None,
) -> SavedView:
    """Save a view for one person, or share it with one department."""
    cleaned_name = name.strip()
    if not cleaned_name:
        raise SavedViewError("a view needs a name")
    if len(cleaned_name) > MAX_NAME_LENGTH:
        raise SavedViewError(
            f"name is {len(cleaned_name)} characters; the limit is {MAX_NAME_LENGTH}"
        )
    if is_shared and department_id is None:
        raise SavedViewError(
            "a shared view must name the department it is shared with. A view shared with "
            "a whole tenant is one person's bookmark promoted to unowned configuration, "
            "with nobody responsible for deleting it."
        )

    held = await count_for(session, tenant_id=tenant_id, owner_id=owner_id)
    if held >= MAX_VIEWS_PER_USER:
        raise SavedViewError(
            f"this user already has {held} saved views, which is the limit of "
            f"{MAX_VIEWS_PER_USER}. Delete one first."
        )

    row = WorkOrderSavedView(
        tenant_id=tenant_id,
        owner_id=owner_id,
        name=cleaned_name,
        filters=validate(filters, sort=sort),
        sort=sort,
        is_shared=is_shared,
        department_id=department_id,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        # The unique constraint, surfaced as the conflict it is. Checking first
        # with a SELECT would be a race: two tabs saving the same name would
        # both pass the check and one would still fail here.
        raise SavedViewError(f"this user already has a view named {cleaned_name!r}") from exc

    log.info(
        "saved_view_created",
        view_id=str(row.id),
        owner_id=str(owner_id),
        shared=is_shared,
        filters=sorted(row.filters),
    )
    return _as_view(row, viewer_id=owner_id)


async def list_for(
    session: AsyncSession, *, tenant_id: uuid.UUID, viewer_id: uuid.UUID
) -> tuple[SavedView, ...]:
    """This person's views, plus the shared ones in their own department.

    **Department membership is read from the views, not from the viewer.** The
    query returns every shared view in the tenant whose department the viewer's
    grants cover — which the caller narrows, because the viewer's departments are
    Phase 13's answer and not this module's. Here the restriction is the
    viewer's own rows plus shared rows; ``api.v1.work_orders`` applies the
    visibility condition on top.
    """
    rows = (
        (
            await session.execute(
                select(WorkOrderSavedView)
                .where(
                    WorkOrderSavedView.tenant_id == tenant_id,
                    or_(
                        WorkOrderSavedView.owner_id == viewer_id,
                        WorkOrderSavedView.is_shared.is_(True),
                    ),
                )
                .order_by(WorkOrderSavedView.name)
            )
        )
        .scalars()
        .all()
    )
    return tuple(_as_view(row, viewer_id=viewer_id) for row in rows)


async def count_for(session: AsyncSession, *, tenant_id: uuid.UUID, owner_id: uuid.UUID) -> int:
    from sqlalchemy import func

    return (
        await session.execute(
            select(func.count())
            .select_from(WorkOrderSavedView)
            .where(
                WorkOrderSavedView.tenant_id == tenant_id,
                WorkOrderSavedView.owner_id == owner_id,
            )
        )
    ).scalar_one()


async def remove(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    view_id: uuid.UUID,
    owner_id: uuid.UUID,
) -> bool:
    """Delete one of your own views. Returns ``False`` if there was none.

    Scoped to the owner in the statement. A view somebody shared with a
    department is still *theirs* — deleting it is their decision or their
    department head's, and the head does it through the same route with their
    own id, which they cannot do. That asymmetry is a known limit rather than a
    design: ``docs/BACKLOG.md`` carries it, and the workaround is that a shared
    view can be filtered out of a board without being deleted.
    """
    # ``RETURNING id`` rather than ``rowcount``: the async result type does not
    # expose a row count for a DELETE, and asking the statement what it removed
    # is both typed and unambiguous.
    removed = (
        await session.execute(
            delete(WorkOrderSavedView)
            .where(
                WorkOrderSavedView.tenant_id == tenant_id,
                WorkOrderSavedView.id == view_id,
                WorkOrderSavedView.owner_id == owner_id,
            )
            .returning(WorkOrderSavedView.id)
        )
    ).scalar_one_or_none()
    return removed is not None


def _as_view(row: WorkOrderSavedView, *, viewer_id: uuid.UUID) -> SavedView:
    return SavedView(
        id=row.id,
        name=row.name,
        filters=dict(row.filters),
        sort=row.sort,
        is_shared=row.is_shared,
        owner_id=row.owner_id,
        department_id=row.department_id,
        is_own=row.owner_id == viewer_id,
    )


__all__ = [
    "ALLOWED_FILTERS",
    "MAX_NAME_LENGTH",
    "MAX_VIEWS_PER_USER",
    "SavedView",
    "count_for",
    "create",
    "list_for",
    "remove",
    "validate",
]
