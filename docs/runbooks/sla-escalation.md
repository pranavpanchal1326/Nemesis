# Runbook — SLA escalation

**Alerts:** `NemesisSlaBreachRate`, `NemesisSlaSweepStalled`
**Severity:** warning
**Owning function:** DATA (with the owning department for each breach)
**Blueprint:** §27.2 escalation matrix, §13.4 seasonal adjustment

---

## Symptoms

- `sla_escalated` events appearing on work-order chains, and
  `nemesis_sla_escalations_total{kind="breached"}` rising.
- `nemesis_sla_escalation_lateness_seconds` with a tail beyond the Beat interval
  (60s). **This is a different problem** — see *The sweep is late, not the work*.
- A department disputing a deadline: "that was never 48 hours".

`kind` separates the two things worth being woken by. `approaching` means the
§27.2 early warning fired and there is still time; `breached` means the
resolution deadline has passed. They are deliberately not one counter.

## How to confirm

**First question: is the work late, or is the sweep late?**

These look identical on a dashboard of breach counts and have nothing to do with
each other.

```powershell
docker compose logs worker-io | Select-String sla_sweep_completed | Select-Object -Last 5
```

Each line carries `scanned`, `breached`, `approaching` and
`worst_lateness_seconds`. If `worst_lateness_seconds` is under a few multiples of
60, the sweep is healthy and the breaches are real. If it is large or growing,
the sweep is falling behind and the escalations are stale — fix that first,
because every number below is measured from a clock that is already wrong.

## Immediate mitigation

### The sweep is late, not the work

The sweep is one indexed scan over `ix_work_orders_sla_escalation_due`, a partial
index on `(tenant_id, sla_escalate_at)` restricted to rows that have a warning
instant and have not escalated. If it is slow:

- Confirm the index is being used, not sequential-scanned, after any migration
  that touched `work_orders`.
- Check whether the batch cap is binding. `SWEEP_BATCH_SIZE` is 500; a sweep
  reporting `scanned == 500` every tick is draining a backlog, and escalations
  past the cap are deferred to the next tick by design. A persistent 500 means
  the backlog is growing faster than a minute's sweep clears it.
- Check Beat is actually running: `nemesis.sla.sweep_escalations` must appear in
  `celery inspect registered`. A beat entry whose task module is not imported
  registers nothing **and says nothing** — the failure mode `TASK_MODULES` exists
  to prevent.

## Root cause investigation

### Confirming a real breach

```powershell
docker compose exec api python -m nemesis.events.inspect --entity work_order --id <WORK_ORDER_ID>
```

The chain carries `sla_assigned` and then `sla_escalated`. `sla_assigned` is the
one to read: §6.1's rule is *prove, don't log*, so it records the budget, the
calendar it was spent against, the instant the clock started, and every seasonal
span that stretched it.

### When a department disputes the deadline

Read the `sla_assigned` payload and answer in its terms. The four fields that
settle almost every dispute:

| Field | What it answers |
|---|---|
| `started_at` | When the clock started — the incident's **first** report, not when the job opened |
| `resolution_hours` | The approved budget, in **working** hours |
| `calendar_code` | Which working week it was spent against (`null` = tenant default) |
| `adjustments` | §13.4 seasonal spans that stretched it, by label, with exact multipliers |

Two things people reliably get wrong:

- **The budget is working hours, not wall-clock hours.** A 48-hour resolution
  budget on a five-day calendar is not two days later; it is however long 48
  working hours takes, which across a weekend and a holiday can be most of a
  week. That is the matrix behaving as approved.
- **The clock starts at the citizen's first report.** A deadline that looks
  unreasonably tight usually belongs to an incident reported days before the
  work order opened. If the gap is large, the question is why routing took that
  long — not why the deadline is short.

If the deadline is genuinely wrong, the fix is a **policy revision**, not a
database edit: draft a new `sla_matrix`, have it approved, activate it. Existing
work orders keep the deadline they were assigned, because `sla_assigned` is
history; a reassignment or a recompute appends a *new* `sla_assigned` and the
chain shows the deadline moving.

## Prevention

- **The sweep interval is the promise.** The gate clause is "escalation fires
  within one sweep interval of the deadline", so `nemesis_sla_escalation_lateness_seconds`
  is the number to watch, not the breach count. Alert on its tail, not on its mean.
- **Keep the partial index.** `ix_work_orders_sla_escalation_due` is what makes
  the sweep one scan instead of a calendar walk per work order. A migration that
  drops or widens it turns a background job into an outage, which is the comment
  the index carries in the model.
- **Never store a deadline the calendar did not produce.** `sla_escalate_at` is a
  third calendar walk rather than an interpolation between the start and the
  deadline, because `escalate_at_fraction` is a fraction of *working* time.
  Interpolating is wrong by however much non-working time falls in the window,
  which is largest exactly when the budget is longest.
- **Seasonal spans belong in the matrix and the calendar, not in code.** A
  monsoon that needs a longer budget is a `CalendarException` with an
  `sla_multiplier`, which `sla_assigned` then records by label — so the next
  dispute is answered from the event instead of from somebody's memory.

## What this runbook does not authorise

- **Do not `UPDATE work_orders SET sla_deadline = ...`.** The projection is
  derived from the log. An edit is overwritten by the next replay, and in the
  meantime the chain and the row disagree — which the Phase 1a integrity sweep
  will report as a tamper, correctly.
- **Do not clear `sla_escalated_at` to silence an alert.** It exists to make the
  sweep idempotent; clearing it re-fires the same escalation on the next tick.
  A deadline that legitimately moves clears it as a side effect of a new
  `sla_assigned`, which is the only path that should.

## Escalation path

A breach is the owning department's to act on, not the platform team's. The
platform owns the *sweep*: if `worst_lateness_seconds` is the problem, it is
ours; if the deadlines are being missed, it is the department's, and the §27.2
matrix is what says who is told.
