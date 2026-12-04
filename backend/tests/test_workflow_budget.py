"""§15.4/§17.2 rate-card budgets and the spend recorded against them.

**One claim is tested harder than anything else here: the rate never comes from
the request.** A caller names an item code and a quantity; the amount is the
code's rate on the tenant's effective-dated card, multiplied by this module.
A client-supplied rate would let a console post ₹4,000 per square metre against
a card that says ₹900, the log would record it as priced work, and §17.2's
deviation detector would become a detector of nothing. So the tests assert the
*amount*, not merely that an amount was stored, and they assert it against the
card rather than against the number the test asked for.

**The second claim is exactness.** The arithmetic is ``Decimal``, the payload
carries decimal strings, and a round trip through JSON must come back equal. In
binary floating point, comparing an invoice against a card manufactures sub-rupee
discrepancies — and a fraud signal that fires on rounding error is a fraud signal
somebody switches off.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.db.models.event import Event
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import WorkOrderStatus
from nemesis.policy.documents import RateCard
from nemesis.tenancy.context import tenant_scope
from nemesis.workflow import budget
from nemesis.workflow.errors import BudgetError, WorkflowConflictError
from tests.conftest import postgres_required
from tests.workflow_fixtures import (
    RATE_CARD_BODY,
    build_org,
    force_status,
    instant,
    make_work_order,
    rate_card,
)

pytestmark = [postgres_required, pytest.mark.integration]

#: The card as a body object, for the pure pricing tests that need no session.
CARD = RateCard.model_validate(RATE_CARD_BODY)

#: ``roads/pothole``, most specific first — what ``policy.category_lineage``
#: returns for the fixtures' taxonomy.
POTHOLE_LINEAGE = ("pothole", "roads")


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def stage_environment(bound_session: None) -> AsyncIterator[None]:
    yield
    from nemesis.flags import close_flags

    await close_flags()


# ---------------------------------------------------------------------------
# Quantities off the wire
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", "1"), ("0.1", "0.1"), ("12.5000", "12.5000"), ("0.0001", "0.0001")],
)
def test_a_quantity_is_parsed_from_a_string_exactly(raw: str, expected: str) -> None:
    """Exactly, including trailing zeros.

    ``0.1`` as a JSON number is already not 0.1 by the time Python sees it. The
    whole point of the ``Decimal`` path is that the number an officer typed is
    the number that is stored, and that starts at the parse.
    """
    assert budget.parse_quantity(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", ["0", "-1", "-0.5"])
def test_a_quantity_must_be_positive(raw: str) -> None:
    with pytest.raises(BudgetError) as raised:
        budget.parse_quantity(raw)
    assert "greater than zero" in str(raised.value)


@pytest.mark.parametrize("raw", ["", "one", "1.2.3", "  ", "1,000"])
def test_a_quantity_that_is_not_a_decimal_number_is_refused_with_the_reason(raw: str) -> None:
    with pytest.raises(BudgetError) as raised:
        budget.parse_quantity(raw)
    assert "not a decimal number" in str(raised.value)


@pytest.mark.parametrize("raw", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_a_quantity_that_is_not_a_finite_number_is_refused_as_a_field_error(raw: str) -> None:
    """``Decimal`` accepts these; money does not.

    Found by this test rather than by a reviewer: before the check existed,
    ``NaN`` sailed past "greater than zero" (ordering a NaN raises rather than
    comparing) and blew up inside the quantisation as a bare
    ``decimal.InvalidOperation`` — which the API would have rendered as a 500
    for what is plainly a bad field.
    """
    with pytest.raises(BudgetError) as raised:
        budget.parse_quantity(raw)
    assert "finite" in str(raised.value)


@pytest.mark.parametrize("raw", ["1e400", "1000000.0001", "9" * 30])
def test_an_absurd_quantity_is_refused_rather_than_overflowing(raw: str) -> None:
    """A 400-digit quantity is not a quantity, and it is not a server error either."""
    with pytest.raises(BudgetError) as raised:
        budget.parse_quantity(raw)
    assert "limit" in str(raised.value) or "four decimal places" in str(raised.value)


def test_a_quantity_finer_than_the_card_can_price_is_refused() -> None:
    """Four decimal places, because that is the card's own precision.

    Accepting five would mean the stored quantity could not be multiplied back
    out of the recorded amount, and an invoice reconciliation that cannot
    recompute its own line is not a reconciliation.
    """
    with pytest.raises(BudgetError) as raised:
        budget.parse_quantity("1.00001")
    assert "four decimal places" in str(raised.value)


# ---------------------------------------------------------------------------
# Pricing against the card
# ---------------------------------------------------------------------------


def test_the_amount_is_the_cards_rate_times_the_quantity() -> None:
    """**The central claim.** 12.5 m² of asphalt at ₹900 is ₹11,250.00.

    Asserted against the card's rate, not against a number the caller sent —
    there is no way for a caller to send one.
    """
    lines = budget.price(
        CARD,
        lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("12.5"))],
        lineage=POTHOLE_LINEAGE,
    )
    assert len(lines) == 1
    line = lines[0]
    assert line.rate == Decimal("900.0000")
    assert line.amount == Decimal("11250.00")
    assert line.unit == "m2"
    assert line.display_name == "Hot mix asphalt"
    assert line.tolerance_fraction == pytest.approx(0.10)


def test_a_rounding_case_is_rounded_half_up_at_two_places() -> None:
    """₹350.50 x 3.3333 hours is ₹1,168.32, not 1168.3166...

    Money is quantized once, at the line, and the event's total is the sum of
    the quantized lines — so the stored total always equals the sum of what is
    displayed. A total computed from unrounded lines would differ from the sum
    of the rows an officer is looking at, by a few paise, forever.
    """
    lines = budget.price(
        CARD,
        lines=[budget.LineRequest(item_code="supervision", quantity=Decimal("3.3333"))],
        lineage=POTHOLE_LINEAGE,
    )
    assert lines[0].amount == Decimal("1168.32")
    assert budget.total_of(lines) == Decimal("1168.32")


def test_an_item_scoped_to_a_parent_category_prices_work_on_its_child() -> None:
    """``asphalt`` is scoped to ``roads`` and the incident is ``roads/pothole``.

    That is what a taxonomy tree means. The alternative is a card that has to
    enumerate every leaf, which goes stale the first time somebody adds a
    category.
    """
    priced = budget.price(
        CARD,
        lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("1"))],
        lineage=POTHOLE_LINEAGE,
    )
    assert priced[0].item_code == "asphalt"


def test_an_item_scoped_to_no_category_prices_anything() -> None:
    """Which is right for "supervisor hour" and the reason the field may be empty."""
    for lineage in (POTHOLE_LINEAGE, ("lighting",), ()):
        priced = budget.price(
            CARD,
            lines=[budget.LineRequest(item_code="supervision", quantity=Decimal("2"))],
            lineage=lineage,
        )
        assert priced[0].amount == Decimal("701.00")


def test_an_item_from_another_category_is_refused_and_says_why() -> None:
    """§17.2 compares an invoice against the card that applied.

    Pricing a pothole with a streetlight line would make that comparison
    meaningless — and it is the shape a padded invoice takes, so the refusal
    names both categories rather than saying "not allowed".
    """
    with pytest.raises(BudgetError) as raised:
        budget.price(
            CARD,
            lines=[budget.LineRequest(item_code="streetlight", quantity=Decimal("1"))],
            lineage=POTHOLE_LINEAGE,
        )
    message = str(raised.value)
    assert "lighting" in message
    assert "pothole" in message


def test_a_code_that_is_not_on_the_card_is_refused_with_the_codes_that_are() -> None:
    """A budget line at an unpriced code is an unaudited price.

    The refusal lists the card's codes, because the officer's next action is
    either to pick the right one or to ask for a new card revision — and
    guessing is how a "miscellaneous" line gets invented.
    """
    with pytest.raises(BudgetError) as raised:
        budget.price(
            CARD,
            lines=[budget.LineRequest(item_code="gravel", quantity=Decimal("1"))],
            lineage=POTHOLE_LINEAGE,
        )
    message = str(raised.value)
    assert "asphalt" in message and "supervision" in message
    assert "new card revision" in message


def test_two_lines_for_one_code_are_refused() -> None:
    """They cannot be reconciled against an invoice.

    The card prices the summed quantity anyway, so one line with the sum is both
    the same money and a statement somebody can check.
    """
    with pytest.raises(BudgetError) as raised:
        budget.price(
            CARD,
            lines=[
                budget.LineRequest(item_code="asphalt", quantity=Decimal("1")),
                budget.LineRequest(item_code="asphalt", quantity=Decimal("2")),
            ],
            lineage=POTHOLE_LINEAGE,
        )
    assert "more than once" in str(raised.value)


def test_a_budget_with_no_lines_is_not_a_budget() -> None:
    with pytest.raises(BudgetError):
        budget.price(CARD, lines=[], lineage=POTHOLE_LINEAGE)


def test_more_lines_than_the_limit_are_refused() -> None:
    with pytest.raises(BudgetError) as raised:
        budget.price(
            CARD,
            lines=[
                budget.LineRequest(item_code=f"code-{index}", quantity=Decimal("1"))
                for index in range(budget.MAX_LINES + 1)
            ],
            lineage=POTHOLE_LINEAGE,
        )
    assert str(budget.MAX_LINES) in str(raised.value)


# ---------------------------------------------------------------------------
# Allocating a budget
# ---------------------------------------------------------------------------


async def test_an_allocation_records_the_cards_version_with_the_money(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """A budget is only auditable against the prices that were live when it was entered.

    So the event carries the card's version stamp, the projection carries it,
    and both are asserted — a total with no stamp cannot be checked once the
    card has a second revision.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(
                session, tenant_id=tenant_id, department_id=org.departments["roads"]
            )

            result = await budget.allocate(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[
                    budget.LineRequest(item_code="asphalt", quantity=Decimal("10")),
                    budget.LineRequest(item_code="supervision", quantity=Decimal("4")),
                ],
                funding_source="ward-fund",
                fiscal_year="2026-27",
                actor_id=None,
                actor_label="officer",
                now=instant(1),
            )

            assert result.total == Decimal("10402.00")
            assert result.rate_card_stamp.startswith("rate_card@")
            payload = await _payload(
                session, tenant_id=tenant_id, entity_id=work_order_id, kind="budget_allocated"
            )
            assert payload["total"] == "10402.00"
            assert payload["rate_card_version"] == result.rate_card_stamp
            assert payload["currency"] == "INR"
            assert payload["funding_source"] == "ward-fund"
            assert payload["fiscal_year"] == "2026-27"
            assert [line["item_code"] for line in payload["lines"]] == ["asphalt", "supervision"]

            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.budgeted_cost == Decimal("10402.00")
            assert order.budget_currency == "INR"
            assert order.rate_card_version == result.rate_card_stamp
            assert order.funding_source == "ward-fund"


async def test_money_survives_the_round_trip_through_json_exactly(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**The reason the payload carries strings rather than numbers.**

    The line's amount is read back out of the stored event, parsed as a
    ``Decimal``, and compared for equality with the rate times the quantity.
    With JSON numbers this assertion fails by fractions of a paisa, which is
    precisely the size of discrepancy §17.2's detector would then report
    forever.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            await budget.allocate(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="supervision", quantity=Decimal("3.3333"))],
                funding_source=None,
                fiscal_year=None,
                actor_id=None,
                actor_label="officer",
                now=instant(1),
            )
            payload = await _payload(
                session, tenant_id=tenant_id, entity_id=work_order_id, kind="budget_allocated"
            )

    line = payload["lines"][0]
    assert isinstance(line["rate"], str) and isinstance(line["amount"], str)
    assert isinstance(line["quantity"], str)
    assert Decimal(line["rate"]) * Decimal(line["quantity"]) == Decimal("1168.32165000")
    assert Decimal(line["amount"]) == Decimal("1168.32")
    assert Decimal(payload["total"]) == Decimal("1168.32")


async def test_a_second_allocation_supersedes_the_first_rather_than_adding_to_it(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Revising an estimate is ordinary; summing two of them is a bug.

    Two allocations that added would make the total depend on how many times
    somebody opened the form. Both are in the history, which is the point of
    recording it as an event.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            for quantity, hour in ((Decimal("10"), 1), (Decimal("4"), 2)):
                await budget.allocate(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    card=card,  # type: ignore[arg-type]
                    lines=[budget.LineRequest(item_code="asphalt", quantity=quantity)],
                    funding_source=None,
                    fiscal_year=None,
                    actor_id=None,
                    actor_label="officer",
                    now=instant(hour),
                )

            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.budgeted_cost == Decimal("3600.00")
            assert len(order.budget_lines) == 1
            assert (
                len(
                    await _payloads(
                        session,
                        tenant_id=tenant_id,
                        entity_id=work_order_id,
                        kind="budget_allocated",
                    )
                )
                == 2
            )


async def test_a_budget_cannot_be_entered_against_finished_work(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Costing closed work after the fact is how a number gets changed quietly.

    The refusal says to reopen it, which puts a ``reopen`` event with a reason
    in front of the change — the audit trail the silent edit would not have.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            await force_status(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                status=WorkOrderStatus.CLOSED,
            )

            with pytest.raises(WorkflowConflictError) as raised:
                await budget.allocate(
                    session,
                    tenant_id=tenant_id,
                    work_order_id=work_order_id,
                    card=card,  # type: ignore[arg-type]
                    lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("1"))],
                    funding_source=None,
                    fiscal_year=None,
                    actor_id=None,
                    actor_label="officer",
                    now=instant(1),
                )
    assert "Reopen it" in str(raised.value)


# ---------------------------------------------------------------------------
# Recording spend, and the deviation
# ---------------------------------------------------------------------------


async def test_spend_within_the_lines_tolerance_is_recorded_as_within(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """₹9,900 against a ₹9,000 budget is 10% — exactly the asphalt tolerance.

    At the boundary rather than inside it, because a tolerance compared with
    ``<`` instead of ``<=`` flags every job priced to its own limit, and the
    first person to see the flag would not know whether it meant anything.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            await budget.allocate(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("10"))],
                funding_source=None,
                fiscal_year=None,
                actor_id=None,
                actor_label="officer",
                now=instant(1),
            )

            result = await budget.record_spend(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("11"))],
                invoice_ref="INV-1",
                actor_id=None,
                actor_label="officer",
                now=instant(2),
            )

            assert result.budgeted_total == Decimal("9000.00")
            assert result.total == Decimal("9900.00")
            assert result.deviation_fraction == pytest.approx(0.10)
            assert result.within_tolerance is True
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.actual_cost == Decimal("9900.00")
            assert order.invoice_ref == "INV-1"
            assert order.spend_within_tolerance is True


async def test_the_tightest_line_decides_whether_an_overrun_is_tolerable(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """**Not an average, and this is the case that shows why.**

    A fixed-price supervision line with zero legitimate variance sitting beside
    a materials line with 10% would otherwise wave a 5% overrun through. The
    averaging version of this function passes every other test in this file.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            lines = [
                budget.LineRequest(item_code="asphalt", quantity=Decimal("10")),
                budget.LineRequest(item_code="supervision", quantity=Decimal("10")),
            ]
            await budget.allocate(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=lines,
                funding_source=None,
                fiscal_year=None,
                actor_id=None,
                actor_label="officer",
                now=instant(1),
            )

            result = await budget.record_spend(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[
                    budget.LineRequest(item_code="asphalt", quantity=Decimal("10.5")),
                    budget.LineRequest(item_code="supervision", quantity=Decimal("10")),
                ],
                invoice_ref=None,
                actor_id=None,
                actor_label="officer",
                now=instant(2),
            )

            # 450 over 12505 is 3.6% — inside asphalt's 10%, outside
            # supervision's zero, and the zero is what decides.
            assert result.deviation_fraction == pytest.approx(0.036, abs=1e-3)
            assert result.within_tolerance is False
            order = await _order(session, tenant_id=tenant_id, work_order_id=work_order_id)
            assert order.spend_within_tolerance is False
            assert order.spend_deviation_fraction == pytest.approx(0.036, abs=1e-3)


async def test_spend_against_no_budget_records_no_deviation_rather_than_zero(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """ "No budget was entered" and "the spend matched the budget" are different facts.

    A zero deviation here would tell §17.2 that an uncosted job came in exactly
    on estimate, which is a claim nobody made. ``None`` is the honest answer and
    the column is nullable for it.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)

            result = await budget.record_spend(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("1"))],
                invoice_ref=None,
                actor_id=None,
                actor_label="officer",
                now=instant(1),
            )

            assert result.budgeted_total is None
            assert result.deviation_fraction is None
            payload = await _payload(
                session, tenant_id=tenant_id, entity_id=work_order_id, kind="budget_spent"
            )
            assert payload["budgeted_total"] is None
            assert payload["deviation_fraction"] is None


async def test_an_underrun_is_a_deviation_too(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Measured on the absolute value, because both directions are worth a look.

    A job delivered for a third of its budget is either good procurement or work
    that was not done, and §17.2 is not in a position to tell which. Phase 14
    records the measurement and stops — Phase 17 owns the accusation, and §6.5
    requires an appeal path to ship with one.
    """
    async with sessions() as session, session.begin():
        with tenant_scope(tenant_id):
            await build_org(session, tenant_id=tenant_id)
            card = await rate_card(session, tenant_id=tenant_id)
            work_order_id, _ = await make_work_order(session, tenant_id=tenant_id)
            await budget.allocate(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("30"))],
                funding_source=None,
                fiscal_year=None,
                actor_id=None,
                actor_label="officer",
                now=instant(1),
            )
            result = await budget.record_spend(
                session,
                tenant_id=tenant_id,
                work_order_id=work_order_id,
                card=card,  # type: ignore[arg-type]
                lines=[budget.LineRequest(item_code="asphalt", quantity=Decimal("10"))],
                invoice_ref=None,
                actor_id=None,
                actor_label="officer",
                now=instant(2),
            )

    assert result.deviation_fraction is not None
    assert result.deviation_fraction < 0
    assert result.within_tolerance is False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _order(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> WorkOrder:
    return (
        await session.execute(
            select(WorkOrder).where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
        )
    ).scalar_one()


async def _payloads(
    session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID, kind: str
) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(Event.payload)
            .where(
                Event.tenant_id == tenant_id,
                Event.entity_id == entity_id,
                Event.event_type == kind,
            )
            .order_by(Event.sequence)
        )
    ).scalars()
    return [dict(row) for row in rows]


async def _payload(
    session: AsyncSession, *, tenant_id: uuid.UUID, entity_id: uuid.UUID, kind: str
) -> dict[str, Any]:
    payloads = await _payloads(session, tenant_id=tenant_id, entity_id=entity_id, kind=kind)
    assert payloads, f"no {kind} event was appended"
    return payloads[-1]
