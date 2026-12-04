"""Phase 12: the SLA instants a sweeper can actually query.

Revision ID: a7c4e92d15b8
Revises: 3b91ce07af54
Create Date: 2026-11-25 09:00:00.000000

``work_orders`` has carried ``sla_deadline`` and ``sla_policy_version`` since
§9.2, and they are enough to say *when the job is due*. They are not enough to
run §27.2's escalation, which needs two more instants.

**``sla_escalate_at`` — the early warning, and why it cannot be derived.**
``SlaEntry.escalate_at_fraction`` is a fraction of the *working-time* budget, and
working time is not proportional to wall time: three-quarters of a 48-hour budget
spent across a weekend, a public holiday and a monsoon multiplier does not land
three-quarters of the way between the start and the deadline. The instant is
computable exactly once, at the moment the SLA is assigned, by the same calendar
walk that produced the deadline — and then it has to be *stored*, because a Beat
sweep cannot re-walk a calendar per work order on every tick.

**``sla_escalated_at`` — so the sweep is idempotent.** Without it the sweeper
would re-escalate the same work order on every tick until somebody closed it,
turning one breach into an hourly alert stream. The alternative was to look for a
prior ``sla_escalated`` event per work order, which is a query per row inside a
sweep whose whole point is to be one query.

**``sla_response_deadline`` — because §27.2 budgets two things.** ``SlaEntry``
carries ``response_hours`` *and* ``resolution_hours``, and the response budget —
time to acknowledge — had nowhere to live. Storing only the resolution deadline
would have made half of every approved SLA matrix unenforceable while the
document still showed it.

**The index is partial, and that is the point.** The sweep looks for rows that
have a warning instant and have not yet been escalated, which on a healthy system
is a small fraction of all work orders. A full index on ``sla_escalate_at`` would
be mostly closed and already-escalated rows the sweep never wants. The existing
``ix_work_orders_tenant_id_sla_deadline`` stays as it is — the triage queue sorts
on it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a7c4e92d15b8"
down_revision: str | None = "3b91ce07af54"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "work_orders",
        sa.Column("sla_response_deadline", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "work_orders",
        sa.Column("sla_escalate_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "work_orders",
        sa.Column("sla_escalated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_work_orders_sla_escalation_due",
        "work_orders",
        ["tenant_id", "sla_escalate_at"],
        unique=False,
        postgresql_where=sa.text("sla_escalate_at IS NOT NULL AND sla_escalated_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_work_orders_sla_escalation_due", table_name="work_orders")
    op.drop_column("work_orders", "sla_escalated_at")
    op.drop_column("work_orders", "sla_escalate_at")
    op.drop_column("work_orders", "sla_response_deadline")
