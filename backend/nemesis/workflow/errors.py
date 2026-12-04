"""What can go wrong in the department workflow, as types a handler can map.

One hierarchy, mapped once in ``api.v1.work_orders._translate``, for the reason
``policy.errors`` and ``identity.errors`` each give: a handler that string-matches
an error message is a handler that breaks when somebody improves the wording, and
a generic ``ValueError`` reaching the API becomes a 500 for a request the user
could have fixed themselves.

**Why ``IllegalTransitionError`` is its own type rather than a validation
error.** It is the one failure in this package that is *about the state machine*,
and the gate clause "no status is directly editable" is only meaningful if
attempting an illegal move produces a refusal a client can recognise and act on
— "this job is already closed, refresh your board" rather than "422". It carries
the statuses the action is legal from so the message can say what would have
worked, which is what turns a conflict into a usable error.
"""

from __future__ import annotations

from collections.abc import Iterable


class WorkflowError(Exception):
    """Base for every failure this package raises."""


class WorkOrderNotFoundError(WorkflowError):
    """No such work order in this tenant.

    Raised for a row in another tenant as well as for one that does not exist,
    and the two are deliberately indistinguishable: a 404 that differs from a
    403 confirms the id is real to somebody who should not know that.
    """


class WorkflowValidationError(WorkflowError):
    """The request is malformed in a way the caller can fix."""


class WorkflowConflictError(WorkflowError):
    """The work order is not in a state where this makes sense."""


class IllegalTransitionError(WorkflowConflictError):
    """The requested action is not legal from the work order's current status."""

    def __init__(self, *, action: str, current: str, legal_from: Iterable[str]) -> None:
        self.action = action
        self.current = current
        self.legal_from = tuple(sorted(legal_from))
        super().__init__(
            f"{action!r} is not legal from status {current!r}; it may be taken from "
            f"{', '.join(self.legal_from)}. The work-order state machine lives in "
            f"domain.lifecycle.WORK_ORDER_TRANSITIONS and nothing writes the status "
            f"column directly, so there is no path around this — the board you are "
            f"looking at is behind the log."
        )


class AssignmentError(WorkflowError):
    """The proposed assignee cannot take this work."""


class BudgetError(WorkflowError):
    """A budget entry that the effective rate card does not support."""


class SavedViewError(WorkflowError):
    """A saved view that cannot be stored as written."""


__all__ = [
    "AssignmentError",
    "BudgetError",
    "IllegalTransitionError",
    "SavedViewError",
    "WorkOrderNotFoundError",
    "WorkflowConflictError",
    "WorkflowError",
    "WorkflowValidationError",
]
