"""What can go wrong in the closure loop, as types a handler can map.

One hierarchy, mapped once in the API layer, for the reason
``workflow.errors`` gives: a handler that string-matches a message breaks when
somebody improves the wording, and a bare ``ValueError`` reaching the API
becomes a 500 for a request the caller could have fixed.

**``VerificationFailedError`` is the interesting one, and it is deliberately
not an error at all in the usual sense.** A before/after pair that does not
show a repair is a *correct* outcome of a working system: the crew submitted
evidence, the comparison ran, the answer was no. So the comparison itself does
not raise — it returns a verdict, ``ssim_verification_completed`` is appended
with ``passed: false``, and the projector returns the job to ``in_progress``.
This type exists for the narrower case where the verification cannot be
*performed*: a photograph that will not decode, or a "before" image the
retention sweep has already purged. Those are refusals, because a closure
admitted without a comparison is the honour system §21.2 exists to replace.

That distinction is the whole reason this file has a docstring: the obvious
design — raise on a failing score — would make a failed verification
indistinguishable in the logs, the metrics and the API from a broken one, and
the first operational question anybody asks about this loop is "are crews
submitting bad evidence, or is our image pipeline down".
"""

from __future__ import annotations


class ClosureError(Exception):
    """Base for every failure this package raises."""


class ClosureValidationError(ClosureError):
    """The request is malformed in a way the caller can fix."""


class ClosureConflictError(ClosureError):
    """The work order or the confirmation is not in a state where this makes sense."""


class VerificationFailedError(ClosureError):
    """The comparison could not be *performed*. See the module docstring."""


class ConfirmationNotFoundError(ClosureError):
    """No open confirmation window answerable by this request.

    Raised identically for a window that does not exist, one that belongs to
    another device, one in another tenant, and one that has already been
    answered — and the four being indistinguishable is the point. This is the
    one surface in the product an unauthenticated caller can probe with a
    guessed identifier, and an error that distinguished "wrong device" from "no
    such window" would turn it into an oracle for which reports have been
    repaired.
    """


class NotificationError(ClosureError):
    """§21.1's chain could not be run at all.

    **Not raised when a channel fails**, which is the ordinary case the chain
    exists to absorb — a failed hop is a recorded attempt and the next hop is
    tried. This is for a caller that asked for a notification about a complaint
    that does not exist, which is a programming error rather than a delivery
    one.
    """


__all__ = [
    "ClosureConflictError",
    "ClosureError",
    "ClosureValidationError",
    "ConfirmationNotFoundError",
    "NotificationError",
    "VerificationFailedError",
]
