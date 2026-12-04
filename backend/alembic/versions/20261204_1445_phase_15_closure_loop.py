"""Phase 15: the closure loop — §21.2's verification, window and answer.

Revision ID: 55d148ea2c39
Revises: 0efbeeceb79e
Create Date: 2026-12-04 14:45:23.865721

**Fourteen of these columns existed as projected state with nowhere to land,
and that is a defect this migration fixes rather than a feature it adds.** The
four closure events have been registered since Phase 2 and
``projections.handlers`` has been setting ``ssim_passed``,
``perceptual_hash_matched``, ``auto_confirmed``, ``confirmation_window_hours``
and the rest into the replayed state ever since — while
``projections.writer._work_order_values`` mapped only ``ssim_score``. So they
were recomputed on every replay and discarded on every write. The consequence
was not cosmetic: §44 requires an auto-confirmed closure to stay
distinguishable from a citizen-confirmed one *in the API*, and the field that
distinguishes them could not be read without folding the whole chain.

**Every column added here is a projection of an event, and nothing but
``projections.writer`` writes any of them.** That is not a convention: the
Phase 15 gate clause is that a closure cannot reach ``resolved`` without a
passing SSIM delta, ``workflow.transitions`` refuses the ``close`` action by
reading ``ssim_passed`` and ``perceptual_hash_matched``, and
``scripts/check_closure_verification.py`` fails the build on any module outside
the writer that assigns either. A column the state machine trusts must have one
writer or the state machine trusts nothing.

**``auto_confirmed`` is nullable, and the three states are the §44
requirement.** ``NULL`` is "not confirmed", ``false`` is "a citizen confirmed
it", ``true`` is "nobody answered and the window closed". A ``NOT NULL DEFAULT
false`` would make every open job read as citizen-confirmed, which is the
flattering direction — the same argument ``spend_within_tolerance`` carries from
Phase 14.

**``closure_confirmations`` is a projection and is authoritative for nothing.**
Everything in it is in the log; what the log cannot answer cheaply is "which
windows are open at this instant", which is a question across every work-order
chain in the tenant. The §21.2 auto-confirm sweep runs on a Beat tick and a
tick that replays every chain is an outage with a schedule, so the sweep reads
this table instead. The partial index is the sweep's own predicate; a full index
would be mostly answered rows the sweep never reads. It also carries the
``device_fingerprint`` that the confirmation is answerable by, which is the one
thing deliberately kept *out* of the append-only log — §11.3 collects it to
detect coordinated abuse, §22 forbids it leaving the system, and an
append-only record outlives the complaint it belongs to (ADR-0078).

**``citizen_notifications`` is deliberately not event-sourced.** A notification
is not a fact about a city; it is an attempt to reach a phone. Putting the
chain on the hash chain would mean a permanent, unerasable record of a citizen's
delivery endpoints — a Phase 26 minimisation liability — in exchange for an
audit nobody asks for. ADR-0077 holds the argument, which is ADR-0073's shape
for saved views reaching the same conclusion for a different reason. The row is
also §21.1's guaranteed last hop: "in-app log fallback (always available on
next visit)" *is* this row, which is why ``state = 'exhausted'`` is a recorded
outcome rather than an error.

**Five CHECK constraints are widened for ``closure_policy``**, exactly as Phases
8, 9 and 14 did for the seventh, eighth and ninth governed kinds. Forgetting
this half is not a quiet mistake — ``seed_baselines`` runs inside tenant
provisioning, so a tenant could not be created at all. That is how Phase 14
found it, by running its gate against a real deployment rather than by the
suite, which builds its schema from the models. ``test_policy_lifecycle.py``
now reads the constraints out of ``pg_constraint`` and compares them against
``PolicyKind``, so this migration being forgotten is a test failure.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "55d148ea2c39"
down_revision: str | None = "0efbeeceb79e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Columns added to ``work_orders``, in the order the model declares them.
#: Expressed as data so ``downgrade`` drops exactly what ``upgrade`` added — the
#: reversibility test walks every migration both ways, and two hand-written
#: lists are two places for one to be forgotten.
_WORK_ORDER_COLUMNS: tuple[sa.Column[object], ...] = (
    sa.Column("ssim_threshold", sa.Float(), nullable=True),
    sa.Column("ssim_passed", sa.Boolean(), nullable=True),
    sa.Column("perceptual_hash_matched", sa.Boolean(), nullable=True),
    sa.Column("perceptual_distance", sa.Integer(), nullable=True),
    sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("confirmation_requested_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("confirmation_window_hours", sa.Integer(), nullable=True),
    sa.Column("confirmation_channel", sa.String(length=16), nullable=True),
    sa.Column("auto_confirmed", sa.Boolean(), nullable=True),
    sa.Column("confirmed_by", sa.UUID(), nullable=True),
    sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("dispute_reason", sa.Text(), nullable=True),
    sa.Column("disputed_by", sa.UUID(), nullable=True),
    sa.Column("disputed_at", sa.DateTime(timezone=True), nullable=True),
)

#: Tables carrying a ``kind IN (...)`` CHECK over ``PolicyKind``, and the
#: constraint name on each. Listed rather than discovered, for the reason the
#: Phase 8 migration gives: a loop over ``information_schema`` would silently do
#: nothing if a name ever changed, and a migration that silently does nothing is
#: the worst kind.
_KIND_CONSTRAINTS: tuple[tuple[str, str], ...] = (
    ("policy_versions", "ck_policy_versions_kind_is_known"),
    ("simulation_runs", "ck_simulation_runs_kind_is_known"),
    ("evaluation_sets", "ck_evaluation_sets_kind_is_known"),
    ("policy_certificates", "ck_policy_certificates_kind_is_known"),
    ("shadow_observations", "ck_shadow_observations_kind_is_known"),
)

_KINDS_BEFORE: tuple[str, ...] = (
    "severity_rubric",
    "dedup_thresholds",
    "safety_ruleset",
    "sla_matrix",
    "routing_rules",
    "rate_card",
    "trust_thresholds",
    "perception_calibration",
    "assignment_policy",
)
_KINDS_AFTER: tuple[str, ...] = (*_KINDS_BEFORE, "closure_policy")

#: The two vocabularies the new tables constrain, restated rather than imported.
#: A constraint compiled from an enum at migration time freezes whatever the
#: enum said that day and leaves the migration unreadable as a record of what
#: the database actually permits; ``test_closure_confirmation.py`` compares both
#: lists against their enums.
_OUTCOMES = "'pending', 'confirmed', 'auto_confirmed', 'disputed', 'superseded'"
_CHANNELS = "'push', 'sms', 'in_app'"
_STATES = "'pending', 'delivered', 'exhausted'"


def _rewrite_kind_checks(kinds: tuple[str, ...]) -> None:
    values = ", ".join(f"'{kind}'" for kind in kinds)
    for table, constraint in _KIND_CONSTRAINTS:
        # ``op.f`` on both, and it is not optional on either — see the Phase 8
        # migration, where omitting it produced a doubly-prefixed constraint name
        # the *next* migration could not find.
        op.drop_constraint(op.f(constraint), table, type_="check")
        op.create_check_constraint(op.f(constraint), table, f"kind IN ({values})")


def upgrade() -> None:
    _rewrite_kind_checks(_KINDS_AFTER)

    op.create_table(
        "citizen_notifications",
        sa.Column("complaint_id", sa.UUID(), nullable=False),
        sa.Column("work_order_id", sa.UUID(), nullable=True),
        sa.Column("device_fingerprint", sa.String(length=128), nullable=True),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column(
            "body",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("state", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column(
            "attempts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="[]",
            nullable=False,
        ),
        sa.Column("delivered_channel", sa.String(length=16), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(state = 'delivered') = (delivered_channel IS NOT NULL AND delivered_at IS NOT NULL)",
            name=op.f("ck_citizen_notifications_delivery_is_complete_or_absent"),
        ),
        sa.CheckConstraint(
            f"delivered_channel IS NULL OR delivered_channel IN ({_CHANNELS})",
            name=op.f("ck_citizen_notifications_delivered_channel_is_known"),
        ),
        sa.CheckConstraint(
            f"state IN ({_STATES})", name=op.f("ck_citizen_notifications_state_is_known")
        ),
        sa.ForeignKeyConstraint(
            ["complaint_id"],
            ["complaints.id"],
            name="fk_citizen_notifications_complaint",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_citizen_notifications_tenant",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id"],
            ["work_orders.id"],
            name="fk_citizen_notifications_order",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_citizen_notifications")),
    )
    op.create_index(
        "ix_citizen_notifications_complaint",
        "citizen_notifications",
        ["tenant_id", "complaint_id"],
        unique=False,
    )
    op.create_index(
        "ix_citizen_notifications_device",
        "citizen_notifications",
        ["tenant_id", "device_fingerprint", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_citizen_notifications_tenant_id"),
        "citizen_notifications",
        ["tenant_id"],
        unique=False,
    )

    op.create_table(
        "closure_confirmations",
        sa.Column("work_order_id", sa.UUID(), nullable=False),
        sa.Column("complaint_id", sa.UUID(), nullable=False),
        sa.Column("device_fingerprint", sa.String(length=128), nullable=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_hours", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(outcome = 'pending') = (responded_at IS NULL)",
            name=op.f("ck_closure_confirmations_response_has_an_instant"),
        ),
        sa.CheckConstraint(
            f"channel IN ({_CHANNELS})", name=op.f("ck_closure_confirmations_channel_is_known")
        ),
        sa.CheckConstraint(
            "outcome <> 'disputed' OR reason IS NOT NULL",
            name=op.f("ck_closure_confirmations_dispute_states_a_reason"),
        ),
        sa.CheckConstraint(
            f"outcome IN ({_OUTCOMES})",
            name=op.f("ck_closure_confirmations_outcome_is_known"),
        ),
        sa.CheckConstraint(
            "expires_at > requested_at", name=op.f("ck_closure_confirmations_window_has_width")
        ),
        sa.ForeignKeyConstraint(
            ["complaint_id"],
            ["complaints.id"],
            name="fk_closure_confirmations_complaint",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_closure_confirmations_tenant",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id"],
            ["work_orders.id"],
            name="fk_closure_confirmations_order",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_closure_confirmations")),
        sa.UniqueConstraint(
            "tenant_id",
            "work_order_id",
            "complaint_id",
            "requested_at",
            name="uq_closure_confirmations_request",
        ),
    )
    op.create_index(
        "ix_closure_confirmations_device",
        "closure_confirmations",
        ["tenant_id", "device_fingerprint"],
        unique=False,
        postgresql_where=sa.text("device_fingerprint IS NOT NULL"),
    )
    op.create_index(
        "ix_closure_confirmations_due",
        "closure_confirmations",
        ["tenant_id", "expires_at"],
        unique=False,
        postgresql_where=sa.text(
            "outcome NOT IN ('confirmed', 'auto_confirmed', 'disputed', 'superseded')"
        ),
    )
    op.create_index(
        op.f("ix_closure_confirmations_tenant_id"),
        "closure_confirmations",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_closure_confirmations_work_order",
        "closure_confirmations",
        ["tenant_id", "work_order_id"],
        unique=False,
    )

    for column in _WORK_ORDER_COLUMNS:
        op.add_column("work_orders", column.copy())


def downgrade() -> None:
    for column in reversed(_WORK_ORDER_COLUMNS):
        op.drop_column("work_orders", column.name)

    op.drop_index("ix_closure_confirmations_work_order", table_name="closure_confirmations")
    op.drop_index(op.f("ix_closure_confirmations_tenant_id"), table_name="closure_confirmations")
    op.drop_index(
        "ix_closure_confirmations_due",
        table_name="closure_confirmations",
        postgresql_where=sa.text(
            "outcome NOT IN ('confirmed', 'auto_confirmed', 'disputed', 'superseded')"
        ),
    )
    op.drop_index(
        "ix_closure_confirmations_device",
        table_name="closure_confirmations",
        postgresql_where=sa.text("device_fingerprint IS NOT NULL"),
    )
    op.drop_table("closure_confirmations")

    op.drop_index(op.f("ix_citizen_notifications_tenant_id"), table_name="citizen_notifications")
    op.drop_index("ix_citizen_notifications_device", table_name="citizen_notifications")
    op.drop_index("ix_citizen_notifications_complaint", table_name="citizen_notifications")
    op.drop_table("citizen_notifications")

    # Rows before the constraint, and for the reason Phase 9's downgrade gives:
    # re-narrowing a CHECK over a table that still holds the value being removed
    # fails on the ALTER, with an error about a constraint rather than about the
    # data. Deleting the documents is destructive and correct — a
    # ``closure_policy`` cannot exist in a schema that does not admit the kind,
    # and leaving orphans would have the next upgrade resurrect documents whose
    # history this downgrade discarded.
    for table in ("shadow_observations", "policy_certificates", "simulation_runs"):
        op.execute(f"DELETE FROM {table} WHERE kind = 'closure_policy'")
    op.execute("DELETE FROM evaluation_sets WHERE kind = 'closure_policy'")
    op.execute("DELETE FROM policy_versions WHERE kind = 'closure_policy'")
    _rewrite_kind_checks(_KINDS_BEFORE)
