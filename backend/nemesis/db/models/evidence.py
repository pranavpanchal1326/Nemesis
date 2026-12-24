"""A crew's photograph on its way to becoming evidence — ADR-0083.

**Operational state, and deliberately not event-sourced.** The row holds a
quarantine address, and a work order's chain is returned as stored to everybody
who may read the job. What is worth keeping for ever is already an event:
``milestone_evidence_uploaded``, appended once the photograph has been redacted.

The row exists from the upload, unlike ``submission_media``, which exists only
once redaction has run. That difference is the point of the table: it is how a
photograph that was *not* accepted can still be shown to the person who took it.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nemesis.db.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from nemesis.domain.lifecycle import EvidenceRefusal, EvidenceUploadState, MilestoneStage


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


_STAGES = tuple(member.value for member in MilestoneStage)
_STATES = tuple(member.value for member in EvidenceUploadState)
_REFUSALS = tuple(member.value for member in EvidenceRefusal)


class EvidenceUpload(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """One photograph, for one stage of one job, from one person."""

    __tablename__ = "evidence_uploads"
    __table_args__ = (
        # The phone writes the key before it sends (ADR-0056), so a retry after
        # a lost answer finds the first upload instead of making a second.
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_evidence_uploads_key"),
        # The jobs screen: the newest upload for each stage of a few jobs.
        Index(
            "ix_evidence_uploads_work_order_stage",
            "tenant_id",
            "work_order_id",
            "stage",
            "created_at",
        ),
        # The sweep. Partial, because on a healthy deployment it matches nothing.
        Index(
            "ix_evidence_uploads_pending",
            "updated_at",
            postgresql_where="state = 'pending'",
        ),
        CheckConstraint(f"stage IN ({_quoted(_STAGES)})", name="stage_is_known"),
        CheckConstraint(f"state IN ({_quoted(_STATES)})", name="state_is_known"),
        CheckConstraint(
            f"refusal IS NULL OR refusal IN ({_quoted(_REFUSALS)})", name="refusal_is_known"
        ),
        # A refusal nobody can explain is one nobody can act on.
        CheckConstraint(
            "(state = 'refused') = (refusal IS NOT NULL)", name="refused_carries_its_reason"
        ),
    )

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("work_orders.id", ondelete="RESTRICT", name="fk_evidence_uploads_work_order"),
        nullable=False,
        index=True,
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)

    #: The unredacted upload. Never returned by any route.
    quarantine_uri: Mapped[str] = mapped_column(Text, nullable=False)

    actor_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    actor_label: Mapped[str] = mapped_column(Text, nullable=False)

    state: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=EvidenceUploadState.PENDING.value
    )
    refusal: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: How many times the sweep has sent this to the worker again.
    resends: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    #: §22.4's clock on the raw image, stamped at upload. A refused photograph
    #: never reaches ``submission_media``, and would otherwise have no clock.
    purge_raw_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


__all__ = ["EvidenceUpload"]
