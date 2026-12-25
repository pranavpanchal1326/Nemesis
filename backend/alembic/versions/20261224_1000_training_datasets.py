"""Training datasets: frozen, numbered sets of labels.

Revision ID: 7c1e5a90b3d4
Revises: 29068b6efa68
Create Date: 2026-12-24 10:00:00

Two new tables and no change to an existing one. See ADR-0094.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "7c1e5a90b3d4"
down_revision: str | None = "29068b6efa68"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _common() -> list[sa.Column[object]]:
    return [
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
    ]


def upgrade() -> None:
    op.create_table(
        "training_datasets",
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.UUID(), nullable=True),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rules_version", sa.String(length=32), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("example_count", sa.Integer(), nullable=False),
        sa.Column("unusable", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("built_by", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        *_common(),
        sa.CheckConstraint(
            "kind IN ('category', 'incident', 'repair')",
            name=op.f("ck_training_datasets_kind_is_known"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_training_datasets_version_positive")),
        sa.CheckConstraint("example_count >= 1", name=op.f("ck_training_datasets_has_examples")),
        sa.ForeignKeyConstraint(
            ["parent_id"],
            ["training_datasets.id"],
            name="fk_training_datasets_parent",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_training_datasets_tenant",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_training_datasets")),
        sa.UniqueConstraint("tenant_id", "kind", "version", name="uq_training_datasets_version"),
    )
    op.create_index(op.f("ix_training_datasets_tenant_id"), "training_datasets", ["tenant_id"])

    op.create_table(
        "training_examples",
        sa.Column("dataset_id", sa.UUID(), nullable=False),
        sa.Column("subject_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("split", sa.String(length=16), nullable=False),
        sa.Column("label", sa.String(length=64), nullable=False),
        sa.Column("labelled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("label_event_id", sa.BigInteger(), nullable=False),
        sa.Column("label_event_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "evidence",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("evidence_event_id", sa.BigInteger(), nullable=True),
        sa.Column("evidence_event_hash", sa.String(length=64), nullable=True),
        *_common(),
        sa.CheckConstraint(
            "split IN ('calibration', 'holdout')",
            name=op.f("ck_training_examples_split_is_known"),
        ),
        sa.CheckConstraint(
            "(evidence_event_id IS NULL) = (evidence_event_hash IS NULL)",
            name=op.f("ck_training_examples_evidence_names_its_event"),
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["training_datasets.id"],
            name="fk_training_examples_dataset",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_training_examples_tenant",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_training_examples")),
        sa.UniqueConstraint(
            "tenant_id", "dataset_id", "label_event_id", name="uq_training_examples_label_event"
        ),
    )
    op.create_index(op.f("ix_training_examples_tenant_id"), "training_examples", ["tenant_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_training_examples_tenant_id"), table_name="training_examples")
    op.drop_table("training_examples")
    op.drop_index(op.f("ix_training_datasets_tenant_id"), table_name="training_datasets")
    op.drop_table("training_datasets")
