"""Crew evidence: a photograph uploaded to a job, and the media row it becomes.

Revision ID: 29068b6efa68
Revises: 55d148ea2c39
Create Date: 2026-12-23 17:56:47.806648

``submission_media`` gains a second possible owner. Every existing row has a
``complaint_id``, so the CHECK that exactly one owner is set holds for all of
them the moment it is created. See ADR-0083.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "29068b6efa68"
down_revision: str | None = "55d148ea2c39"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "evidence_uploads",
        sa.Column("work_order_id", sa.UUID(), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("quarantine_uri", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.UUID(), nullable=False),
        sa.Column("actor_label", sa.Text(), nullable=False),
        sa.Column("state", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("refusal", sa.String(length=32), nullable=True),
        sa.Column("resends", sa.Integer(), server_default="0", nullable=False),
        sa.Column("purge_raw_after", sa.DateTime(timezone=True), nullable=False),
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
            "(state = 'refused') = (refusal IS NOT NULL)",
            name=op.f("ck_evidence_uploads_refused_carries_its_reason"),
        ),
        sa.CheckConstraint(
            "refusal IS NULL OR refusal IN ('unreadable', 'job_moved_on', 'not_processed')",
            name=op.f("ck_evidence_uploads_refusal_is_known"),
        ),
        sa.CheckConstraint(
            "stage IN ('start', 'mid', 'complete')", name=op.f("ck_evidence_uploads_stage_is_known")
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'recorded', 'refused')",
            name=op.f("ck_evidence_uploads_state_is_known"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_evidence_uploads_tenant", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id"],
            ["work_orders.id"],
            name="fk_evidence_uploads_work_order",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evidence_uploads")),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_evidence_uploads_key"),
    )
    op.create_index(
        "ix_evidence_uploads_pending",
        "evidence_uploads",
        ["updated_at"],
        unique=False,
        postgresql_where="state = 'pending'",
    )
    op.create_index(
        op.f("ix_evidence_uploads_tenant_id"), "evidence_uploads", ["tenant_id"], unique=False
    )
    op.create_index(
        op.f("ix_evidence_uploads_work_order_id"),
        "evidence_uploads",
        ["work_order_id"],
        unique=False,
    )
    op.create_index(
        "ix_evidence_uploads_work_order_stage",
        "evidence_uploads",
        ["tenant_id", "work_order_id", "stage", "created_at"],
        unique=False,
    )
    op.add_column("submission_media", sa.Column("work_order_id", sa.UUID(), nullable=True))
    op.alter_column("submission_media", "complaint_id", existing_type=sa.UUID(), nullable=True)
    op.create_index(
        op.f("ix_submission_media_work_order_id"),
        "submission_media",
        ["work_order_id"],
        unique=False,
    )
    op.create_unique_constraint(
        "uq_submission_media_work_order_source",
        "submission_media",
        ["tenant_id", "work_order_id", "quarantine_sha256"],
    )
    op.create_foreign_key(
        "fk_submission_media_work_order",
        "submission_media",
        "work_orders",
        ["work_order_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_submission_media_has_exactly_one_owner"),
        "submission_media",
        "(complaint_id IS NULL) <> (work_order_id IS NULL)",
    )


def downgrade() -> None:
    # Rows before the column. A crew's photograph has no complaint, and the older
    # schema cannot hold it. The milestone event keeps its hash; the image it
    # names can no longer be served, which is what this downgrade costs.
    op.execute("DELETE FROM submission_media WHERE complaint_id IS NULL")
    op.drop_constraint(
        op.f("ck_submission_media_has_exactly_one_owner"), "submission_media", type_="check"
    )
    op.drop_constraint("fk_submission_media_work_order", "submission_media", type_="foreignkey")
    op.drop_constraint("uq_submission_media_work_order_source", "submission_media", type_="unique")
    op.drop_index(op.f("ix_submission_media_work_order_id"), table_name="submission_media")
    op.alter_column("submission_media", "complaint_id", existing_type=sa.UUID(), nullable=False)
    op.drop_column("submission_media", "work_order_id")
    op.drop_index("ix_evidence_uploads_work_order_stage", table_name="evidence_uploads")
    op.drop_index(op.f("ix_evidence_uploads_work_order_id"), table_name="evidence_uploads")
    op.drop_index(op.f("ix_evidence_uploads_tenant_id"), table_name="evidence_uploads")
    op.drop_index(
        "ix_evidence_uploads_pending",
        table_name="evidence_uploads",
        postgresql_where="state = 'pending'",
    )
    op.drop_table("evidence_uploads")
