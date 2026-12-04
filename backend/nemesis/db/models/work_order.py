"""Work orders and budget allocations — §9.2, projected from the log.

``NUMERIC`` for money, never ``FLOAT``. §17.2's rate-card deviation detector
compares a budgeted line against an effective-dated card and flags the
difference; binary floating point would make that comparison produce
sub-rupee ghosts, and a fraud signal that fires on rounding error is a fraud
signal that gets switched off.

``fund_released`` is **SIMULATED** and labelled as such in the column comment,
the API response, and the UI (§44). Phase 14 ships the workflow; no code in this
system moves money, and the schema says so where somebody reading it will look.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from nemesis.db.base import (
    Base,
    OptimisticVersionMixin,
    TenantScopedMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from nemesis.domain.lifecycle import WorkOrderStatus

#: Rupee amounts with paise. 14 integer digits is more headroom than any ward
#: budget needs and still far inside NUMERIC's exact range.
MONEY = Numeric(16, 2)


class WorkOrder(
    UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, OptimisticVersionMixin, Base
):
    __tablename__ = "work_orders"
    __table_args__ = (
        Index("ix_work_orders_tenant_id_status", "tenant_id", "status"),
        # The Phase 14 triage queue sorts by SLA deadline within a tenant, and
        # the Phase 12 sweeper scans for deadlines that have passed. Both are
        # this index; without it the sweeper degrades to a full scan on every
        # Beat tick, which is how a background job becomes an outage.
        Index("ix_work_orders_tenant_id_sla_deadline", "tenant_id", "sla_deadline"),
        # The §27.2 escalation sweep looks for rows that have a warning instant
        # and have not been escalated yet, which on a healthy system is a small
        # fraction of all work orders — so the index is partial. A full index on
        # `sla_escalate_at` would be mostly closed and already-escalated rows
        # the sweep never wants to read.
        Index(
            "ix_work_orders_sla_escalation_due",
            "tenant_id",
            "sla_escalate_at",
            postgresql_where=text("sla_escalate_at IS NOT NULL AND sla_escalated_at IS NULL"),
        ),
    )

    complaint_cluster_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("complaint_clusters.id", ondelete="RESTRICT", name="fk_work_orders_cluster"),
        nullable=False,
        index=True,
    )
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT", name="fk_work_orders_department"),
        nullable=True,
        index=True,
    )

    #: 'staff' | 'contractor' — see ``domain.lifecycle.AssigneeType``. A
    #: polymorphic reference rather than two nullable foreign keys, because the
    #: two are genuinely alternatives and a row with both set is meaningless.
    assigned_to_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    assigned_to_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=WorkOrderStatus.CREATED.value
    )
    sla_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: §27.2's *response* budget — time to acknowledge, as opposed to time to
    #: finish. ``SlaEntry`` has carried both since Phase 6 and only the second
    #: had a column, which made half of every approved matrix unenforceable
    #: while the document still displayed it.
    sla_response_deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: When §27.2's early warning is due: ``escalate_at_fraction`` of the
    #: working-time budget. **Stored rather than derived, because working time
    #: is not proportional to wall time** — three-quarters of a 48-hour budget
    #: spent across a weekend, a holiday and a monsoon multiplier does not land
    #: three-quarters of the way to the deadline. Computed once by the same
    #: calendar walk that produced the deadline; a Beat sweep cannot re-walk a
    #: calendar per work order on every tick.
    sla_escalate_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Set when an escalation has fired, so the sweep is idempotent. Without it
    #: one breach becomes an hourly alert stream until somebody closes the job.
    sla_escalated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Recorded when the deadline is computed, so a later calendar or policy
    #: change is visible as a difference rather than silently rewriting history.
    sla_policy_version: Mapped[str | None] = mapped_column(String(64), nullable=True)

    budgeted_cost: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    actual_cost: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    #: SIMULATED (§44). Phase 14 records the decision; nothing disburses funds.
    #: The event that sets it is called ``fund_release_simulated`` — the label is
    #: in the vocabulary, not only in this comment, because a comment is not
    #: carried into a dashboard query.
    fund_released: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    fund_released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: What *would* have been released. SIMULATED, as above.
    fund_release_amount: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)

    #: ISO 4217, from the rate card that priced the job. On the work order
    #: rather than assumed from the tenant because a card carries its own
    #: currency and a tenant can renegotiate in another one.
    budget_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    #: The stamp of the rate-card revision the lines were priced against. A
    #: budget is only auditable against the prices that were live when it was
    #: entered, and a card is effective-dated.
    rate_card_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The priced lines, as the event recorded them.
    #:
    #: **JSONB rather than a child table, and the reason is the log.** These rows
    #: are a *projection* of ``budget_allocated`` — the source of truth is the
    #: event, and ``projections.writer`` is the only writer. A child table would
    #: need the writer to diff and delete rows to stay convergent on replay,
    #: which is materially harder to make idempotent than overwriting one
    #: column, and nothing queries across budget lines: §17.2's comparisons are
    #: per work order. When Phase 23's warehouse needs them relationally, it
    #: derives them from the log, which is where that kind of reshaping belongs.
    budget_lines: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    spend_lines: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    #: Signed: positive is overspend. ``NULL`` when nothing was budgeted, which
    #: is a different claim from "deviated by zero".
    spend_deviation_fraction: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: Recorded, never recomputed — see ``BudgetSpentV1``. ``NULL`` until a
    #: spend is recorded, so three states are distinguishable: not spent, spent
    #: within tolerance, spent outside it.
    spend_within_tolerance: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    invoice_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    funding_source: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fiscal_year: Mapped[str | None] = mapped_column(String(16), nullable=True)

    #: Every milestone recorded, in order. A list and not only
    #: ``milestone_stage`` because the §15.5 release gate asks "is there
    #: evidence at completion", and a single column forgets everything but the
    #: most recent stage.
    milestones: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )

    #: The last state-machine move, for a board that has to explain why a card
    #: is where it is. Projected from ``work_order_transitioned``; the full
    #: history is the event chain, which is what the evidence trail reads.
    last_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_action_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_action_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    before_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Structural similarity between the two photos (§21.2). Phase 15's state
    #: machine — not the UI — refuses to reach `resolved` without it.
    ssim_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    milestone_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # ---------------------------------------------------------------- Phase 15
    #
    # **Every column below was already being projected and had nowhere to
    # land.** The Phase 2 catalog registered the four closure events and
    # ``projections.handlers`` has set ``ssim_passed``,
    # ``perceptual_hash_matched``, ``auto_confirmed`` and the rest into the
    # replayed state since then — but ``projections.writer._work_order_values``
    # mapped only ``ssim_score``, so the others were computed on every replay
    # and dropped on every write. The consequence was not cosmetic: §44 requires
    # an auto-confirmed closure to stay distinguishable from a real one *in the
    # API*, and the field that distinguishes them could not be read without
    # replaying the chain. Phase 15 is where the loop that writes them ships, so
    # it is where the columns arrive.

    #: The threshold the comparison was judged against, recorded with the score
    #: rather than looked up on read. A closure policy is effective-dated and
    #: editable; a score with no threshold beside it cannot be re-judged, and
    #: "this passed" would silently change meaning the next time somebody
    #: tightened the document.
    ssim_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: Whether the comparison passed. ``NULL`` means no verification has been
    #: attempted, which is distinguishable from one that was attempted and
    #: failed — the difference between a crew that has not finished and a crew
    #: whose evidence was rejected.
    ssim_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: §15's resubmission guard: the "after" photograph *is* the "before" one.
    #: A separate column from ``ssim_passed`` because a resubmitted photograph
    #: scores a near-perfect similarity — the two signals point in opposite
    #: directions and collapsing them loses the fraud case entirely.
    perceptual_hash_matched: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: dHash Hamming distance between the pair, 0-64. Carried alongside the
    #: boolean so a borderline refusal is arguable rather than only assertable.
    perceptual_distance: Mapped[int | None] = mapped_column(Integer, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    confirmation_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    confirmation_window_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Which hop of §21.1's chain carried the question, or the last one tried.
    confirmation_channel: Mapped[str | None] = mapped_column(String(16), nullable=True)

    #: §44's distinction, as a column a response can be built from.
    #:
    #: **Three states, and the nullability is the point.** ``NULL`` is "not
    #: confirmed"; ``false`` is "a citizen confirmed it"; ``true`` is
    #: "nobody answered and the window closed". A ``NOT NULL DEFAULT false``
    #: would make every unclosed job read as citizen-confirmed, which is the
    #: flattering direction — the same argument ``spend_within_tolerance``
    #: makes one screen up.
    auto_confirmed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: The confirming citizen, when there is a user to name. In practice always
    #: ``NULL`` in this phase: §22.1's posture collects no citizen accounts, so
    #: a confirmation is authorised by the reporting device (ADR-0078) and
    #: ``auto_confirmed`` is what carries the distinction. The column exists
    #: because the event payload has carried the field since Phase 2 and a
    #: projected field with nowhere to land is the defect this block fixes.
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    dispute_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    disputed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    disputed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BudgetAllocation(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    __tablename__ = "budget_allocations"
    __table_args__ = (
        Index(
            "ix_budget_allocations_tenant_id_ward_fiscal_year",
            "tenant_id",
            "ward",
            "fiscal_year",
        ),
    )

    ward: Mapped[str | None] = mapped_column(String(128), nullable=True)
    funding_source: Mapped[str] = mapped_column(String(128), nullable=False)
    #: A label, not a date range: fiscal years differ by tenant and by country,
    #: and "2025-26" is what appears on the document a citizen is shown.
    fiscal_year: Mapped[str] = mapped_column(String(16), nullable=False)
    allocated_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    spent_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")


class WorkOrderSavedView(
    UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, OptimisticVersionMixin, Base
):
    """A named triage-queue filter, saved by one person — §15.6.

    **The one table in this phase that is deliberately not event-sourced, and
    the reasoning matters more than the exception.** Every other row Phase 14
    writes is a fact about a city: who was dispatched, what it was costed at,
    what evidence was attached. Those belong in an append-only log that outlives
    the product. A saved view is a *personal query* — "my ward, overdue first" —
    and putting it on the hash chain would mean a permanent, unerasable record
    of somebody's UI preferences, which is both a DPDP liability under Phase 26's
    minimisation rule and a replay cost paid forever for nothing.

    So this is ordinary mutable state with an optimistic version column, and
    ``docs/adr/0073`` holds the argument. The consequence is accepted honestly:
    a deleted view is gone, and nobody can audit who changed a filter. Neither
    is a question anyone has.

    **Sharing is to a department, never to the whole tenant.** ``is_shared``
    with a null ``department_id`` would be a view every officer in a city sees,
    which turns one person's bookmark into an unowned piece of configuration. A
    shared view is shared with a unit that has a head who can delete it.
    """

    __tablename__ = "work_order_saved_views"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "owner_id", "name", name="uq_work_order_saved_views_owner_name"
        ),
        Index("ix_work_order_saved_views_tenant_id_owner_id", "tenant_id", "owner_id"),
        # The shared-view lookup: "which views may this officer see", which is
        # their own plus the shared ones in their department. Partial, because a
        # shared view is a small minority of rows and a full index would be
        # mostly private bookmarks the query never wants.
        Index(
            "ix_work_order_saved_views_shared",
            "tenant_id",
            "department_id",
            postgresql_where=text("is_shared IS TRUE"),
        ),
        CheckConstraint(
            "NOT is_shared OR department_id IS NOT NULL",
            name="shared_view_names_a_department",
        ),
    )

    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE", name="fk_work_order_saved_views_owner"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    #: The queue's own filter vocabulary, validated by ``workflow.views`` before
    #: it is stored. JSONB rather than columns because the set of filters the
    #: queue offers is going to grow, and a view that stored a filter the queue
    #: no longer understands must be *rejectable* rather than silently ignored —
    #: which needs the validation, not the schema.
    filters: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, server_default="{}")
    sort: Mapped[str] = mapped_column(String(32), nullable=False)
    is_shared: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "departments.id", ondelete="CASCADE", name="fk_work_order_saved_views_department"
        ),
        nullable=True,
    )
