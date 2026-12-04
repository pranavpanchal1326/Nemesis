"""§21.3's retention mechanic — the resolution streak, and what it refuses to do.

§21.3 asks for a "visible resolution streak or trust-score boost unlocking
priority handling on future reports", aimed at the exact decay §3.1 describes:
citizens stop reporting once they stop believing anything changes. The blueprint
marks it ROADMAP; ``docs/PHASES.md`` promotes it into this phase because it
targets the mechanism the product exists to break.

**It ships as the visible streak and deliberately NOT as the priority boost.**
That is a reduction in scope and it is the honest one, for a reason that is
about this product's identity model rather than about effort:

* The only thing identifying a reporter is ``submitter_device_fingerprint``.
  §11.3 collects it to *detect coordinated abuse* and the complaint model says
  in as many words that it is "not a citizen identifier". §22 forbids it leaving
  the system. It is also trivially resettable — clearing a browser's storage
  produces a new citizen — and trivially forgeable.
* A streak computed on that identity and *displayed back to the device that
  holds it* is harmless when wrong in either direction: a citizen who cleared
  their storage loses a number, and somebody who forged a fingerprint sees
  somebody else's number. Neither changes what a city does.
* The same streak wired into **priority** would be a queue-position lever
  controlled by an unauthenticated, self-asserted, resettable string. §13.1's
  severity rubric decides which reports get attention first, and a submitter
  who could raise their own place in it by minting fingerprints and confirming
  their own closures is precisely the fraud §11.3 exists to catch — built in,
  by the accountability feature, as a documented capability.

So ``streak_for_device`` computes and returns it, the public read shows it to
the device that earned it, and **nothing in ``severity`` or ``sla`` reads this
module**. ``scripts/check_closure_verification.py`` asserts that last part
rather than trusting it, because "we decided not to wire it in" is a sentence
that survives exactly one refactor. The day this product has real citizen
accounts (no phase owns them), the boost becomes implementable and this
docstring is the specification of what has to be true first.

**Computed, never stored.** There is no streak column and no streak table. The
number is a query over ``complaints`` for one fingerprint, bounded by a limit,
and keeping it computed means there is no row to erase under Phase 26's
minimisation obligation and no counter to drift from the log. It is also why a
streak cannot be *granted*: there is nothing to write to.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import Complaint
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import ComplaintStatus

#: Reports examined, newest first. A streak longer than this is reported as this
#: number and the flag below says it was truncated — the alternative is an
#: unbounded scan on a public endpoint, which is a denial-of-service shaped like
#: a feature.
SCAN_LIMIT: Final = 100


@dataclass(frozen=True, slots=True)
class Streak:
    """§21.3's number, with everything needed to show it honestly.

    **``verified_closures`` and ``auto_confirmed_closures`` are separate**, and
    the streak counts only the first. §21.3's mechanic is explicitly about
    *photo-verified* closures: a report that closed because nobody answered the
    window is not evidence to that citizen that anything changed, and counting
    it would make the retention signal strongest exactly where the product is
    performing worst. This is the §44 distinction appearing for the fourth time
    and for the same reason.
    """

    #: Consecutive most-recent reports that ended in a citizen-confirmed,
    #: photo-verified closure. Zero is the common case and is not a failure.
    length: int
    #: Reports looked at, so a client can say "of your last 12 reports".
    considered: int
    verified_closures: int
    auto_confirmed_closures: int
    #: Whether the scan hit ``SCAN_LIMIT``. A streak displayed as "100" with no
    #: such flag reads as a ceiling the product chose rather than one the query
    #: imposed.
    truncated: bool
    #: ``True`` when the streak is at or above the tenant's display minimum.
    #: Computed here rather than in the handler so that the policy field has
    #: exactly one reader.
    displayable: bool
    #: The most recent confirmed closure, for "last fixed on ..." — ``None``
    #: when there has never been one.
    last_confirmed_at: datetime | None


async def streak_for_device(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    device_fingerprint: str,
    display_minimum: int,
) -> Streak:
    """§21.3's streak for one device.

    **The streak breaks on any report that is not a confirmed, verified
    closure** — including one still open. That is the strict reading and it is
    the right one: the mechanic's claim to a citizen is "the things you report
    get fixed", and a run interrupted by a report that went nowhere is a run
    the citizen can see was interrupted. A streak that skipped open reports
    would be a number the product computed for itself.

    **Read from the projection, including the work order's ``auto_confirmed``.**
    A complaint's own chain carries the distinction too (see
    ``complaint_closure_recorded``), and the projected complaint columns do not
    — adding two more would be two more columns on the hottest table in the
    product for one public read. The join is on the complaint's cluster, which
    is how a complaint reaches its work order everywhere else in this codebase.
    """
    rows = (
        await session.execute(
            select(
                Complaint.status,
                WorkOrder.auto_confirmed,
                WorkOrder.ssim_passed,
                WorkOrder.closed_at,
            )
            .join(
                WorkOrder,
                (WorkOrder.complaint_cluster_id == Complaint.cluster_id)
                # The tenant predicate on the join as well as on the driving
                # table: ``tenancy.guard`` requires it, and a join scoped only
                # on one side is correct by accident of the foreign keys.
                # Phase 14 found this exact defect twice.
                & (WorkOrder.tenant_id == Complaint.tenant_id),
                isouter=True,
            )
            .where(
                Complaint.tenant_id == tenant_id,
                Complaint.submitter_device_fingerprint == device_fingerprint,
            )
            .order_by(Complaint.reported_at.desc(), Complaint.id.desc())
            .limit(SCAN_LIMIT)
        )
    ).all()

    length = 0
    counting = True
    verified = 0
    auto = 0
    last_confirmed_at: datetime | None = None
    for status, auto_confirmed, ssim_passed, closed_at in rows:
        confirmed = (
            status == ComplaintStatus.CLOSED.value
            and auto_confirmed is False
            and ssim_passed is True
        )
        if confirmed:
            verified += 1
            if last_confirmed_at is None:
                last_confirmed_at = closed_at
            if counting:
                length += 1
        else:
            if auto_confirmed is True:
                auto += 1
            counting = False

    return Streak(
        length=length,
        considered=len(rows),
        verified_closures=verified,
        auto_confirmed_closures=auto,
        truncated=len(rows) >= SCAN_LIMIT,
        displayable=length >= display_minimum,
        last_confirmed_at=last_confirmed_at,
    )


__all__ = ["SCAN_LIMIT", "Streak", "streak_for_device"]
