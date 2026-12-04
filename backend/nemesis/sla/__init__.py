"""§27.2 service-level agreements — the clock, and the sweep that watches it.

**What this package is.** ``compute`` turns an approved SLA matrix row into three
instants by walking the tenant's business calendar; ``sweep`` escalates the ones
that have passed. Neither invents a deadline: the budgets are policy, the working
week is control-plane data, and the arithmetic is Phase 5's.

**The split is by what can go wrong.** ``compute`` can be wrong about *which row*
or *which calendar*, and is testable without a clock. ``sweep`` can be wrong about
*when*, takes its clock as an argument for exactly that reason, and is testable
without waiting. ``tasks`` is the Beat binding and does nothing but pass the real
clock in.
"""

from __future__ import annotations

from nemesis.sla.compute import SlaPlan, plan
from nemesis.sla.sweep import (
    APPROACHING,
    BREACHED,
    SWEEP_BATCH_SIZE,
    Escalation,
    SweepResult,
    due,
    sweep,
)

__all__ = [
    "APPROACHING",
    "BREACHED",
    "SWEEP_BATCH_SIZE",
    "Escalation",
    "SlaPlan",
    "SweepResult",
    "due",
    "plan",
    "sweep",
]
