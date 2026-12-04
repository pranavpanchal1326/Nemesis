"""Rate-card budget entry, and the spend recorded against it — §15.4, §17.2.

**The rate never comes from the request.** A caller names an item code and a
quantity; the amount is the code's rate on the tenant's effective-dated card,
multiplied here. That is the single decision this module exists to make: a
client-supplied rate would let the console post ₹4,000 per square metre against
a card that says ₹900 and the log would record it as priced work, which turns
§17.2's deviation detector into a detector of nothing. The same reasoning is why
the card's **version stamp** is in the event: a budget is only auditable against
the prices that were live when it was entered.

**``Decimal`` from end to end, carried as strings in the payload.** The columns
are ``NUMERIC``, the arithmetic is ``Decimal``, and the event payload holds
decimal *strings* so the round trip through JSON is exact — the same choice
``SlaAssignedV1.adjustments`` makes for its multipliers. §17.2's detector
compares a line against a card and flags the difference; in binary floating
point that comparison manufactures sub-rupee discrepancies, and a fraud signal
that fires on rounding error is a fraud signal somebody switches off.

**Nothing here moves money, and the model says so where a reader will look.**
``work_orders.fund_released`` is SIMULATED (§44) and named as such in the
column, the event, and the API response. Phase 14 records a decision to release;
no code in this system disburses.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.domain.lifecycle import WORK_ORDER_TERMINAL_STATUSES, EntityType
from nemesis.events.store import EventStore
from nemesis.observability import metrics
from nemesis.observability.logging import get_logger
from nemesis.outbox import writer as outbox
from nemesis.policy.documents import RateCard, RateCardItem
from nemesis.policy.resolver import Resolved, category_lineage
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.workflow import transitions
from nemesis.workflow.errors import BudgetError, WorkflowConflictError

log = get_logger(__name__)

#: Paise, matching ``db.models.work_order.MONEY``. Amounts are quantised to it
#: so the stored value and the event payload are the same number — a budget that
#: displays as ₹1,000.00 and sums as ₹999.9996 is a reconciliation ticket.
MONEY_EXPONENT = Decimal("0.01")

#: Rate-card rates carry four decimal places (``RateCardItem.rate``), so a
#: quantity does too: a per-square-metre rate times 12.5 m² has to be
#: expressible before it is rounded to paise.
QUANTITY_EXPONENT = Decimal("0.0001")

#: The largest quantity a line may carry. A bound rather than "whatever
#: ``Decimal`` can hold", because ``Decimal`` holds ``1E+400`` and ``Infinity``
#: quite happily and then raises ``InvalidOperation`` deep inside the
#: quantisation — which reaches the caller as a 500 rather than as the 422 a bad
#: field deserves. A million units of anything on one work order is already a
#: data-entry error; a number with 400 digits is not a quantity at all.
MAX_QUANTITY = Decimal("1000000")

MAX_LINES = 200


@dataclass(frozen=True, slots=True)
class LineRequest:
    """What a caller asks for: a code and a quantity. Never a price."""

    item_code: str
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class PricedLine:
    """What the card made of it."""

    item_code: str
    display_name: str
    unit: str
    quantity: Decimal
    rate: Decimal
    amount: Decimal
    tolerance_fraction: float

    def payload(self) -> dict[str, str | float]:
        return {
            "item_code": self.item_code,
            "display_name": self.display_name,
            "unit": self.unit,
            "quantity": str(self.quantity),
            "rate": str(self.rate),
            "amount": str(self.amount),
            "tolerance_fraction": self.tolerance_fraction,
        }


@dataclass(frozen=True, slots=True)
class BudgetResult:
    work_order_id: uuid.UUID
    currency: str
    lines: tuple[PricedLine, ...]
    total: Decimal
    rate_card_stamp: str
    event_sequence: int


@dataclass(frozen=True, slots=True)
class SpendResult:
    work_order_id: uuid.UUID
    currency: str
    lines: tuple[PricedLine, ...]
    total: Decimal
    budgeted_total: Decimal | None
    #: Signed: positive means overspend. ``None`` when nothing was budgeted, which
    #: is a different statement from "deviated by zero" and must not render as it.
    deviation_fraction: float | None
    within_tolerance: bool
    rate_card_stamp: str
    event_sequence: int


def parse_quantity(raw: str) -> Decimal:
    """A quantity from the wire, as an exact ``Decimal``.

    Parsed from a **string**, never from a float: ``0.1`` as a JSON number is
    already not 0.1 by the time Python sees it, and the whole point of the
    ``Decimal`` path is that the number an officer typed is the number that is
    stored. A client that sends a JSON number gets a 422 naming this, which is
    friendlier than silently accepting an approximation of their input.
    """
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError, ArithmeticError) as exc:
        raise BudgetError(
            f"quantity {raw!r} is not a decimal number. Send it as a string — a JSON "
            f"number cannot represent 0.1 exactly, and a budget line has to store what "
            f"was typed."
        ) from exc
    if not value.is_finite():
        # ``Decimal("NaN")`` and ``Decimal("Infinity")`` parse. Caught here
        # rather than at the comparison below, because ordering a NaN is itself
        # an ``InvalidOperation`` — a quantity that is not a number has to be
        # refused before anything tries to reason about its size.
        raise BudgetError(
            f"quantity {raw!r} is not a finite number. A budget line has to state an "
            f"amount of work, and neither infinity nor a missing value is one."
        )
    if value <= 0:
        raise BudgetError(f"quantity must be greater than zero, not {value}")
    if value > MAX_QUANTITY:
        raise BudgetError(
            f"quantity {value} exceeds the per-line limit of {MAX_QUANTITY}. A line this "
            f"large is a typo or a unit mistake; split the work or correct the unit."
        )
    if value != value.quantize(QUANTITY_EXPONENT):
        raise BudgetError(
            f"quantity {value} has more than four decimal places, which the rate card's "
            f"own precision cannot price"
        )
    return value


def price(
    card: RateCard, *, lines: Sequence[LineRequest], lineage: Sequence[str]
) -> tuple[PricedLine, ...]:
    """Apply the card to the requested lines, or refuse and say why.

    ``lineage`` is the incident's category and its ancestors. An item scoped to
    ``roads`` prices work on ``roads/pothole``, because that is what a taxonomy
    tree means; an item scoped to no categories prices anything, which is right
    for "supervisor hour" and the reason ``RateCardItem.categories`` is allowed
    to be empty.
    """
    if not lines:
        raise BudgetError("a budget entry with no lines is not a budget")
    if len(lines) > MAX_LINES:
        raise BudgetError(f"{len(lines)} lines exceeds the limit of {MAX_LINES}")

    duplicates = sorted(
        {line.item_code for line in lines if [x.item_code for x in lines].count(line.item_code) > 1}
    )
    if duplicates:
        raise BudgetError(
            f"item code(s) {', '.join(duplicates)} appear more than once. Two lines for one "
            f"code cannot be reconciled against an invoice — send one line with the summed "
            f"quantity, which is what the card prices anyway."
        )

    index = {item.code: item for item in card.items}
    allowed = set(lineage)
    priced: list[PricedLine] = []
    for line in lines:
        item = index.get(line.item_code)
        if item is None:
            raise BudgetError(
                f"{line.item_code!r} is not on the effective rate card. Its items are "
                f"{', '.join(sorted(index))}. A code that is not priced cannot be budgeted — "
                f"draft a new card revision instead."
            )
        if not _item_applies(item, allowed=allowed):
            raise BudgetError(
                f"{item.code!r} is priced for {', '.join(item.categories)} and this incident "
                f"is {lineage[0] if lineage else 'uncategorised'}. §17.2 compares an invoice "
                f"against the card that applied; pricing work with a line from another "
                f"category would make that comparison meaningless."
            )
        amount = (item.rate * line.quantity).quantize(MONEY_EXPONENT)
        priced.append(
            PricedLine(
                item_code=item.code,
                display_name=item.display_name,
                unit=item.unit,
                quantity=line.quantity,
                rate=item.rate,
                amount=amount,
                tolerance_fraction=item.tolerance_fraction,
            )
        )
    return tuple(priced)


def _item_applies(item: RateCardItem, *, allowed: set[str]) -> bool:
    return not item.categories or bool(set(item.categories) & allowed)


def total_of(lines: Sequence[PricedLine]) -> Decimal:
    return sum((line.amount for line in lines), Decimal(0)).quantize(MONEY_EXPONENT)


async def _card_for(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    card: Resolved[RateCard],
) -> tuple[RateCard, str, tuple[str, ...]]:
    from nemesis.workflow.assignment import category_of

    category = await category_of(session, tenant_id=tenant_id, work_order_id=work_order_id)
    lineage = (
        await category_lineage(session, tenant_id=tenant_id, category=category)
        if category is not None
        else ()
    )
    return card.body, card.stamp, lineage


async def allocate(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    card: Resolved[RateCard],
    lines: Sequence[LineRequest],
    funding_source: str | None,
    fiscal_year: str | None,
    actor_id: uuid.UUID | None,
    actor_label: str,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> BudgetResult:
    """Price the lines against the live card and append ``budget_allocated``.

    **A later allocation supersedes the earlier one rather than adding to it.**
    A budget is a statement of what the job is expected to cost, and revising an
    estimate is ordinary; two allocations that summed would make the total
    depend on how many times somebody opened the form. The history shows both,
    which is the point of recording it as an event.
    """
    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    if order.status in WORK_ORDER_TERMINAL_STATUSES:
        raise WorkflowConflictError(
            f"work order {work_order_id} is {order.status}; a budget cannot be entered "
            f"against finished work. Reopen it if the costing was wrong."
        )
    session.expunge(order)

    body, stamp, lineage = await _card_for(
        session, tenant_id=tenant_id, work_order_id=work_order_id, card=card
    )
    priced = price(body, lines=lines, lineage=lineage)
    total = total_of(priced)

    moment = now or datetime.now(tz=UTC)
    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="budget_allocated",
        payload={
            "currency": body.currency,
            "rate_card_version": stamp,
            "lines": [line.payload() for line in priced],
            "total": str(total),
            "funding_source": funding_source,
            "fiscal_year": fiscal_year,
            "actor_id": str(actor_id) if actor_id else None,
            "actor_label": actor_label,
        },
        tenant_id=tenant_id,
        actor_id=actor_id,
        correlation_id=correlation_id,
        occurred_at=moment,
    )
    await _materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    await outbox.enqueue(session, event)

    metrics.work_order_budget_entries_total.labels(kind="allocated").inc()
    log.info(
        "budget_allocated",
        work_order_id=str(work_order_id),
        total=str(total),
        currency=body.currency,
        rate_card_version=stamp,
        lines=len(priced),
        actor=actor_label,
    )
    return BudgetResult(
        work_order_id=work_order_id,
        currency=body.currency,
        lines=priced,
        total=total,
        rate_card_stamp=stamp,
        event_sequence=event.sequence,
    )


async def record_spend(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    card: Resolved[RateCard],
    lines: Sequence[LineRequest],
    invoice_ref: str | None,
    actor_id: uuid.UUID | None,
    actor_label: str,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> SpendResult:
    """Record what was actually spent, and how far that is from the budget.

    The deviation is computed and recorded; it is **not** judged here. Phase 17
    owns ``anomaly_flagged`` and the contractor-facing consequences, and §6.5
    requires an appeal path to ship with an accusation — so Phase 14 writes the
    measurement and the tolerance it was measured against, and stops there.
    """
    order = await transitions.load(session, tenant_id=tenant_id, work_order_id=work_order_id)
    budgeted = order.budgeted_cost
    session.expunge(order)

    body, stamp, lineage = await _card_for(
        session, tenant_id=tenant_id, work_order_id=work_order_id, card=card
    )
    priced = price(body, lines=lines, lineage=lineage)
    total = total_of(priced)

    deviation: float | None = None
    within = True
    if budgeted is not None and budgeted > 0:
        deviation = float((total - budgeted) / budgeted)
        # Compared against the *tightest* tolerance on the lines, not an average.
        # A fixed-price inspection with zero legitimate variance sitting beside a
        # materials line with 10% would otherwise be waved through at 5%.
        tolerance = min((line.tolerance_fraction for line in priced), default=0.0)
        within = abs(deviation) <= tolerance

    moment = now or datetime.now(tz=UTC)
    event = await EventStore(session).append(
        entity_id=work_order_id,
        event_type="budget_spent",
        payload={
            "currency": body.currency,
            "rate_card_version": stamp,
            "lines": [line.payload() for line in priced],
            "total": str(total),
            "budgeted_total": str(budgeted) if budgeted is not None else None,
            "deviation_fraction": deviation,
            "within_tolerance": within,
            "invoice_ref": invoice_ref,
            "actor_id": str(actor_id) if actor_id else None,
            "actor_label": actor_label,
        },
        tenant_id=tenant_id,
        actor_id=actor_id,
        correlation_id=correlation_id,
        occurred_at=moment,
    )
    await _materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    await outbox.enqueue(session, event)

    metrics.work_order_budget_entries_total.labels(kind="spent").inc()
    if not within:
        metrics.rate_card_deviations_total.inc()
    log.info(
        "budget_spent",
        work_order_id=str(work_order_id),
        total=str(total),
        budgeted=str(budgeted) if budgeted is not None else None,
        deviation_fraction=deviation,
        within_tolerance=within,
        actor=actor_label,
    )
    return SpendResult(
        work_order_id=work_order_id,
        currency=body.currency,
        lines=priced,
        total=total,
        budgeted_total=budgeted,
        deviation_fraction=deviation,
        within_tolerance=within,
        rate_card_stamp=stamp,
        event_sequence=event.sequence,
    )


async def _materialise(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> None:
    projection = await replay_entity(
        session,
        tenant_id=tenant_id,
        entity_type=EntityType.WORK_ORDER.value,
        entity_id=work_order_id,
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)


__all__ = [
    "MAX_LINES",
    "MAX_QUANTITY",
    "MONEY_EXPONENT",
    "QUANTITY_EXPONENT",
    "BudgetResult",
    "LineRequest",
    "PricedLine",
    "SpendResult",
    "allocate",
    "parse_quantity",
    "price",
    "record_spend",
    "total_of",
]
