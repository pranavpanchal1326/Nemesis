"""Frozen, numbered sets of labels (Phase 11, ADR-0094).

The labels themselves are not stored: ``nemesis.labelling.labels`` derives them
from the event log. What is stored is a *version*, so a number published from it
can be reproduced after more judgements arrive or old partitions are archived.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from nemesis.db.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from nemesis.domain.constants import HASH_HEX_LENGTH


class TrainingDataset(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """One version of one kind of label set. Never edited; a change is a new version."""

    __tablename__ = "training_datasets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "kind", "version", name="uq_training_datasets_version"),
        CheckConstraint("kind IN ('category', 'incident', 'repair')", name="kind_is_known"),
        CheckConstraint("version >= 1", name="version_positive"),
        # A metric over no examples is not a low number, it is no number.
        CheckConstraint("example_count >= 1", name="has_examples"),
    )

    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The version this one replaced, so a changed number can be traced to the
    #: labels that changed under it.
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("training_datasets.id", ondelete="RESTRICT", name="fk_training_datasets_parent"),
        nullable=True,
    )
    #: Events recorded after this moment were not read.
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: ``LABEL_RULES_VERSION`` at build time.
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    #: SHA-256 over the kind, the rules and every example.
    content_hash: Mapped[str] = mapped_column(String(HASH_HEX_LENGTH), nullable=False)
    example_count: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Judgements that produced no label, counted by reason.
    unusable: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    built_by: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)


class TrainingExample(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """One label inside one version, with the events it came from.

    No foreign key to the complaint or the event: a version must stay readable
    after retention archives the partition its events were in.
    """

    __tablename__ = "training_examples"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "dataset_id", "label_event_id", name="uq_training_examples_label_event"
        ),
        CheckConstraint("split IN ('calibration', 'holdout')", name="split_is_known"),
        CheckConstraint(
            "(evidence_event_id IS NULL) = (evidence_event_hash IS NULL)",
            name="evidence_names_its_event",
        ),
    )

    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "training_datasets.id", ondelete="RESTRICT", name="fk_training_examples_dataset"
        ),
        nullable=False,
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    split: Mapped[str] = mapped_column(String(16), nullable=False)
    label: Mapped[str] = mapped_column(String(64), nullable=False)
    labelled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    label_event_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    label_event_hash: Mapped[str] = mapped_column(String(HASH_HEX_LENGTH), nullable=False)
    evidence: Mapped[dict[str, object] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    evidence_event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    evidence_event_hash: Mapped[str | None] = mapped_column(String(HASH_HEX_LENGTH), nullable=True)


__all__ = ["TrainingDataset", "TrainingExample"]
