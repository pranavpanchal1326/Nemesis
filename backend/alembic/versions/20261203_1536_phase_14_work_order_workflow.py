"""Phase 14: the columns a department workflow can be rendered from.

Revision ID: 0efbeeceb79e
Revises: 0b454ebd15de
Create Date: 2026-12-03 15:36:35.275407

**Every column added here is a projection of an event, and nothing but
``projections.writer`` writes any of them.** That is not a convention — the
Phase 14 gate clause is "every workflow transition is an event; no status is
directly editable", and ``scripts/check_work_order_status.py`` fails the build
on any module outside the writer that assigns ``WorkOrder.status``. These
columns exist so the triage queue can render a board without replaying four
hundred events per card, which is the same reason ``work_orders`` existed
before them.

**Money stays ``NUMERIC``.** ``fund_release_amount`` matches ``budgeted_cost``
and ``actual_cost`` at ``NUMERIC(16, 2)``: §17.2's deviation detector compares a
budgeted line against a rate card, and in binary floating point that comparison
manufactures sub-rupee discrepancies that are then raised against a contractor
who did nothing wrong.

**``budget_lines``, ``spend_lines`` and ``milestones`` are JSONB rather than
child tables, and the reason is the rebuild path.** The source of truth is the
event; these are a cache of it. A child table would require the projection
writer to diff and delete rows to stay convergent on replay — materially harder
to make idempotent than overwriting one column — and nothing queries across
budget lines, because §17.2's comparisons are per work order. Phase 23's
warehouse reshapes them relationally from the log, which is where that belongs.

**``spend_within_tolerance`` is nullable on purpose.** Three states have to be
distinguishable: no spend recorded, spent within tolerance, spent outside it. A
``NOT NULL DEFAULT true`` would make every un-costed job look compliant, which
is the flattering direction.

**``work_order_saved_views`` is the one table in this phase that is not
event-sourced.** A saved view is a personal query — "my ward, overdue first" —
not a fact about a city. Putting it on the hash chain would mean a permanent,
unerasable record of somebody's UI preferences: a Phase 26 minimisation
liability with no audit value. ADR-0073 holds the argument. The partial index
serves the shared-view lookup, which is a small minority of rows; a full index
would be mostly private bookmarks the query never reads. The check constraint
makes "shared with nobody in particular" unrepresentable, because a view shared
with a whole tenant is one person's bookmark promoted to unowned configuration.

**Five CHECK constraints are widened for ``assignment_policy``.** The §15.3
ranking formula — its weights, its concentration threshold, its exclusions — is
a governed document, so ``PolicyKind`` gains a ninth value and the ``kind IN
(...)`` predicate on ``policy_versions``, ``simulation_runs``,
``evaluation_sets``, ``policy_certificates`` and ``shadow_observations`` is
dropped and recreated with it, exactly as Phases 8 and 9 did for the seventh and
eighth. Forgetting this half is not a quiet mistake: ``seed_baselines`` runs
inside tenant provisioning, so a tenant could not be created at all, which is
how it was found — by the Phase 14 gate provisioning a throwaway tenant, not by
the suite, which builds its schema from the models rather than from the
migrations.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0efbeeceb79e"
down_revision: str | None = "0b454ebd15de"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Columns added to ``work_orders``, in the order the model declares them.
#: Expressed as data so ``downgrade`` drops exactly what ``upgrade`` added —
#: the reversibility test walks every migration both ways, and two hand-written
#: lists are two places for one to be forgotten.
_WORK_ORDER_COLUMNS: tuple[sa.Column[object], ...] = (
    sa.Column("fund_released_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("fund_release_amount", sa.Numeric(precision=16, scale=2), nullable=True),
    sa.Column("budget_currency", sa.String(length=3), nullable=True),
    sa.Column("rate_card_version", sa.String(length=64), nullable=True),
    sa.Column(
        "budget_lines",
        postgresql.JSONB(astext_type=sa.Text()),
        server_default="[]",
        nullable=False,
    ),
    sa.Column(
        "spend_lines",
        postgresql.JSONB(astext_type=sa.Text()),
        server_default="[]",
        nullable=False,
    ),
    sa.Column("spend_deviation_fraction", sa.Float(), nullable=True),
    sa.Column("spend_within_tolerance", sa.Boolean(), nullable=True),
    sa.Column("invoice_ref", sa.String(length=128), nullable=True),
    sa.Column("funding_source", sa.String(length=128), nullable=True),
    sa.Column("fiscal_year", sa.String(length=16), nullable=True),
    sa.Column(
        "milestones",
        postgresql.JSONB(astext_type=sa.Text()),
        server_default="[]",
        nullable=False,
    ),
    sa.Column("last_action", sa.String(length=32), nullable=True),
    sa.Column("last_action_reason", sa.Text(), nullable=True),
    sa.Column("last_action_at", sa.DateTime(timezone=True), nullable=True),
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
)
_KINDS_AFTER: tuple[str, ...] = (*_KINDS_BEFORE, "assignment_policy")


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
        "work_order_saved_views",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("owner_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "filters",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("sort", sa.String(length=32), nullable=False),
        sa.Column("is_shared", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("department_id", sa.UUID(), nullable=True),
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
        sa.Column("version", sa.BigInteger(), server_default="0", nullable=False),
        sa.CheckConstraint(
            "NOT is_shared OR department_id IS NOT NULL",
            name=op.f("ck_work_order_saved_views_shared_view_names_a_department"),
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name="fk_work_order_saved_views_department",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name="fk_work_order_saved_views_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_work_order_saved_views_tenant",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_work_order_saved_views")),
        sa.UniqueConstraint(
            "tenant_id", "owner_id", "name", name="uq_work_order_saved_views_owner_name"
        ),
    )
    op.create_index(
        "ix_work_order_saved_views_shared",
        "work_order_saved_views",
        ["tenant_id", "department_id"],
        unique=False,
        postgresql_where=sa.text("is_shared IS TRUE"),
    )
    op.create_index(
        op.f("ix_work_order_saved_views_tenant_id"),
        "work_order_saved_views",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_work_order_saved_views_tenant_id_owner_id",
        "work_order_saved_views",
        ["tenant_id", "owner_id"],
        unique=False,
    )

    for column in _WORK_ORDER_COLUMNS:
        op.add_column("work_orders", column.copy())


def downgrade() -> None:
    # Rows before the constraint, and for the reason Phase 9's downgrade gives:
    # re-narrowing a CHECK over a table that still holds the value being removed
    # fails on the ALTER, with an error about a constraint rather than about the
    # data. Deleting the documents is destructive and correct — an
    # ``assignment_policy`` cannot exist in a schema that does not admit the
    # kind, and leaving orphans would have the next upgrade resurrect documents
    # whose history this downgrade discarded.
    for table in ("shadow_observations", "policy_certificates", "simulation_runs"):
        op.execute(f"DELETE FROM {table} WHERE kind = 'assignment_policy'")
    op.execute("DELETE FROM evaluation_sets WHERE kind = 'assignment_policy'")
    op.execute("DELETE FROM policy_versions WHERE kind = 'assignment_policy'")
    _rewrite_kind_checks(_KINDS_BEFORE)

    for column in reversed(_WORK_ORDER_COLUMNS):
        op.drop_column("work_orders", column.name)

    op.drop_index(
        "ix_work_order_saved_views_tenant_id_owner_id", table_name="work_order_saved_views"
    )
    op.drop_index(op.f("ix_work_order_saved_views_tenant_id"), table_name="work_order_saved_views")
    op.drop_index(
        "ix_work_order_saved_views_shared",
        table_name="work_order_saved_views",
        postgresql_where=sa.text("is_shared IS TRUE"),
    )
    op.drop_table("work_order_saved_views")
