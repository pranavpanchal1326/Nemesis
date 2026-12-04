"""§21's closure loop — the two tables that are about *asking a citizen*.

Everything Phase 15 learns about a repair is event-sourced: the structural
comparison is ``ssim_verification_completed``, the question is
``citizen_confirmation_requested``, the answer is ``citizen_confirmed`` or
``citizen_disputed``, and the complaint's own chain records
``complaint_closure_recorded``. Those facts land on ``work_orders`` and
``complaints`` through ``projections.writer`` like every other projected
column, and this module adds none of them.

What it adds is the two pieces of *operational* state that the log cannot
serve, for two different reasons.

``closure_confirmations``
    The open question, indexed so a sweep can find the ones that expired. The
    facts are all in the log — and "which windows are still open at this
    instant" is a query across every work-order chain in the tenant, which the
    log answers only by replaying all of them. The §21.2 auto-confirm sweep
    runs on a Beat tick; a tick that replays every chain is an outage with a
    schedule. So this is a projection, written by the closure service from the
    same transaction that appends the event, and **it is authoritative for
    nothing**: ``outcome`` is a cache of what the chain says, and the
    reconciliation test proves the two agree.

    It also carries the one thing the log deliberately does not: the
    ``device_fingerprint`` the confirmation is answerable by. §11.3 collects it
    to detect coordinated abuse and §22 forbids it leaving the system, so it
    must not be written into an append-only record that outlives the complaint
    and is readable by every projector — see ADR-0078.

``citizen_notifications``
    §21.1's delivery record, and **deliberately not event-sourced**. A
    notification is not a fact about a city; it is an attempt to reach a phone.
    Putting the chain on the hash chain would mean a permanent, unerasable
    record of a citizen's delivery endpoints — a Phase 26 minimisation
    liability — in exchange for an audit nobody asks for. ADR-0077 holds the
    argument, which is the same shape as ADR-0073's for saved views and lands
    in the same place for a different reason.

    The row is also the **last hop of the chain itself**. §21.1 ends at "in-app
    log fallback (always available on next visit)", and this table *is* that
    fallback: a delivery that reached nobody still leaves a row the citizen's
    next visit reads. That is why ``state = exhausted`` is a recorded outcome
    rather than an error — the chain cannot fail in a way that loses the
    message, only in a way that fails to push it.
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
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from nemesis.db.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin
from nemesis.domain.lifecycle import (
    CLOSURE_TERMINAL_OUTCOMES,
    ClosureOutcome,
    NotificationChannel,
    NotificationState,
)


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


#: Restated here rather than imported into the CHECK, for the reason
#: ``db.models.policy`` restates ``POLICY_KINDS``: a constraint compiled from an
#: enum at migration time freezes whatever the enum said that day, and the
#: migration is then unreadable as a record of what the database actually
#: permits. Both lists are compared against their enum by a test.
_OUTCOMES: tuple[str, ...] = tuple(member.value for member in ClosureOutcome)
_CHANNELS: tuple[str, ...] = tuple(member.value for member in NotificationChannel)
_STATES: tuple[str, ...] = tuple(member.value for member in NotificationState)


class ClosureConfirmation(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """One §21.2 confirmation window: the question, and what became of it.

    **One open window per report, and a re-verification supersedes rather than
    races.** Two live questions about one repair would let a citizen answer the
    older one and confirm a closure that had since been returned for rework, so
    ``confirmation.request`` marks every open window on the job
    ``superseded`` before it opens the new ones. The unique key makes a
    duplicate request at the same instant impossible rather than merely
    unlikely.

    **``device_fingerprint`` is the whole of the authorisation, and that is
    stated rather than hidden.** This product collects no citizen contact
    details at all — §22.1's posture, and the reason §21.1's chain ends at an
    in-app row — so the only thing distinguishing the reporter from a passer-by
    is possession of the fingerprint their report was submitted with. It is a
    weak bearer identity: a cleared browser loses it, a shared kiosk leaks it,
    and the honest fix is a citizen account this product does not have. It is
    also not an *escalation*: the fingerprint was already required to submit the
    report, so anybody holding it could already read the complaint through the
    public API. ADR-0078 has the argument and the limits.

    **Nullable, because a report can arrive without one.** A complaint
    submitted through an integration (Phase 4) has no device, which means it has
    no citizen who can be asked — and the correct behaviour there is to record
    the window as unanswerable and let it auto-confirm as *unconfirmed*, which
    is exactly what §21.2 says silence means. The alternative, refusing to close
    such a job, would make every integration-sourced report permanently open.
    """

    __tablename__ = "closure_confirmations"
    __table_args__ = (
        # The sweep's query: this tenant, expired, not yet answered. Partial,
        # because on a healthy deployment the answered rows are nearly all of
        # them and the sweep never reads one.
        Index(
            "ix_closure_confirmations_due",
            "tenant_id",
            "expires_at",
            # The complement of the terminal set, named through the constant rather
            # than as ``= 'pending'``: a sixth outcome that the sweep kept
            # re-answering would send a citizen the same question forever.
            postgresql_where=f"outcome NOT IN ({_quoted(CLOSURE_TERMINAL_OUTCOMES)})",
        ),
        # The citizen's own read: "what am I being asked". By fingerprint
        # because that is the identity the request presents.
        Index(
            "ix_closure_confirmations_device",
            "tenant_id",
            "device_fingerprint",
            postgresql_where="device_fingerprint IS NOT NULL",
        ),
        Index("ix_closure_confirmations_work_order", "tenant_id", "work_order_id"),
        # One row per (job, report, request instant). The complaint is in the
        # key because a cluster of forty reports produces forty windows for one
        # verification — §21.2 asks *the citizen who reported it*, and forty
        # people each reported it. The instant is in the key because a job
        # returned for rework and verified again asks everybody a second time,
        # and the first question has to stay on the record as superseded rather
        # than be overwritten.
        UniqueConstraint(
            "tenant_id",
            "work_order_id",
            "complaint_id",
            "requested_at",
            name="uq_closure_confirmations_request",
        ),
        CheckConstraint(f"outcome IN ({_quoted(_OUTCOMES)})", name="outcome_is_known"),
        CheckConstraint(f"channel IN ({_quoted(_CHANNELS)})", name="channel_is_known"),
        CheckConstraint("expires_at > requested_at", name="window_has_width"),
        # An answered row has an instant, and an unanswered one does not. Two
        # columns that can disagree about whether the citizen replied is how a
        # dispute becomes invisible to a report that filters on one of them.
        CheckConstraint(
            f"(outcome = '{ClosureOutcome.PENDING.value}') = (responded_at IS NULL)",
            name="response_has_an_instant",
        ),
        # A dispute is the one outcome §21.2 requires a reason for: it reopens
        # work and escalates, and "the citizen disputed it" with no stated cause
        # is not something a department can act on or a contractor can answer.
        CheckConstraint(
            f"outcome <> '{ClosureOutcome.DISPUTED.value}' OR reason IS NOT NULL",
            name="dispute_states_a_reason",
        ),
    )

    work_order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("work_orders.id", ondelete="RESTRICT", name="fk_closure_confirmations_order"),
        nullable=False,
    )
    #: The report whose author is being asked. One complaint, not the cluster:
    #: a cluster of forty reports produces forty windows, because §21.2 asks
    #: *the citizen who reported it* and forty people each reported it.
    complaint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("complaints.id", ondelete="RESTRICT", name="fk_closure_confirmations_complaint"),
        nullable=False,
    )

    #: See the class docstring. Not an identifier of a person, and never served.
    device_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)

    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: ``requested_at`` plus the policy's window, resolved once and stored.
    #: Stored rather than computed on read for the reason
    #: ``WorkOrder.sla_escalate_at`` is: shortening the window in the policy must
    #: not retroactively expire a question a citizen is still inside.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Which hop of §21.1's chain actually carried the question — or the last
    #: one attempted, when none did.
    channel: Mapped[str] = mapped_column(String(16), nullable=False)

    outcome: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=ClosureOutcome.PENDING.value
    )
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class CitizenNotification(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """§21.1's delivery record — one message, and every hop it was tried on.

    **``attempts`` is JSONB and not a child table**, for the reason
    ``WorkOrder.budget_lines`` gives: nothing queries across attempts. The
    questions asked of this table are "what is waiting for this device" and "how
    often does the push hop fail", and the second is a metric
    (``closure_notification_attempts_total``) rather than a join.

    **There is no retry column and no next-attempt instant.** The chain runs
    once, in order, inside one task: §21.1's last hop cannot fail, so a message
    that reaches the end of the chain has been delivered to the only place that
    was ever guaranteed. Scheduling a retry of a push that failed would mean a
    second delivery of a question the citizen has already been able to read.
    """

    __tablename__ = "citizen_notifications"
    __table_args__ = (
        # The citizen's inbox read: this device's undelivered-and-unread rows,
        # newest first. Not partial on ``read_at``: a citizen who has read
        # everything still asks, and a partial index would make that the
        # unindexed case.
        Index(
            "ix_citizen_notifications_device",
            "tenant_id",
            "device_fingerprint",
            "created_at",
        ),
        Index("ix_citizen_notifications_complaint", "tenant_id", "complaint_id"),
        CheckConstraint(f"state IN ({_quoted(_STATES)})", name="state_is_known"),
        CheckConstraint(
            f"delivered_channel IS NULL OR delivered_channel IN ({_quoted(_CHANNELS)})",
            name="delivered_channel_is_known",
        ),
        # Delivered means a hop accepted it, so both halves of that fact are
        # present or neither is. A row that names a channel and no instant
        # cannot answer "when were they told", which is the §21.2 window's
        # starting gun.
        CheckConstraint(
            f"(state = '{NotificationState.DELIVERED.value}')"
            f" = (delivered_channel IS NOT NULL AND delivered_at IS NOT NULL)",
            name="delivery_is_complete_or_absent",
        ),
    )

    complaint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("complaints.id", ondelete="RESTRICT", name="fk_citizen_notifications_complaint"),
        nullable=False,
    )
    #: ``NULL`` for a message that is not about a job — none exist in this
    #: phase, and the column is nullable rather than the table being
    #: work-order-shaped because §21.1's chain is the notification transport for
    #: the whole product and the next caller will not be a closure.
    work_order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("work_orders.id", ondelete="RESTRICT", name="fk_citizen_notifications_order"),
        nullable=True,
    )
    device_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)

    #: What the message is about, as a stable key the client renders a localised
    #: string for. **Not a rendered sentence**: §19's i18n rule is that the
    #: backend sends keys and the browser owns the words, and a notification
    #: persisted in English is a notification that stays English after the
    #: citizen switches locale.
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Parameters for that string, plus the ids a client needs to deep-link.
    #: No free text from a citizen and no contact detail: see ADR-0077.
    body: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, server_default="{}")

    state: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=NotificationState.PENDING.value
    )
    #: One entry per hop: ``{"channel": ..., "at": ..., "result": ...}``.
    #: ``result`` is ``delivered``, ``failed`` or ``unavailable`` — the third
    #: being a channel this deployment has not implemented, which is a different
    #: fact from one that was tried and refused.
    attempts: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    delivered_channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


__all__ = ["CitizenNotification", "ClosureConfirmation"]
