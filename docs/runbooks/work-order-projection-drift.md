# A work order and its event log disagree

- **Severity:** critical — not for availability, for **evidence**. The queue
  keeps rendering and work keeps flowing; what is in doubt is whether the status
  on an officer's screen is the status the log says, and that is the claim this
  whole system makes.
- **Owner:** DATA
- **Alerts:** `GET /api/v1/work-orders/{id}` returning
  `problems/work-order-chain-missing` (409), and `NemesisEventChainBroken` when
  the nightly integrity sweep finds a work-order chain that no longer
  recomputes.

> **Read this before doing anything.** The event log is the system of record and
> `work_orders` is a cache of it (§9.1). So the fix is almost never to correct
> the row — it is to **replay the log and let the projection writer rewrite it**,
> which is idempotent, needs no downtime, and is the same code path that wrote
> the row in the first place.
>
> Do not `UPDATE work_orders SET status = ...`. Not as a quick fix, not "just
> this once". `scripts/check_work_order_status.py` fails the build on any module
> that does it, and doing it by hand in psql has the same effect with no record:
> the next replay silently reverts it, and in between, the board and the log
> disagree in a way nobody can see.

## Symptoms

Any one of these:

- The work-order detail route answers **409** with
  `problems/work-order-chain-missing`. A row exists and has no events at all.
- The status on a triage card does not match the last `work_order_transitioned`
  event's `to_status` for that work order.
- The nightly chain sweep reporting a work order whose `event_hash` chain no
  longer recomputes. There is deliberately **no projection-lag metric** to look
  at: projections are written in the appending transaction, so a lag gauge would
  read zero in every state including this one. See *Prevention*.
- An officer reports a transition "did not take" — the 201 came back and the
  board still shows the old column.

Not this page:

- **A 404 on a work order another department owns.** That is authorisation
  working. An out-of-scope row inside the tenant answers 403; across tenants it
  answers 404 deliberately, so existence is not leakable.
- **A 409 naming the legal origin statuses.** That is `IllegalTransitionError` —
  the state machine refusing a move, which is the control working. No event was
  appended and nothing is wrong.
- **A stale board in one browser.** Check a second session before coming here;
  the realtime path has its own page (`outbox-relay-stalled.md`).

## How to confirm

Pick the work order and compare the two sources directly. The log first:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT sequence, event_type, payload->>'from_status' AS from, payload->>'to_status' AS to, occurred_at FROM events WHERE tenant_id = '<TENANT>' AND entity_id = '<WORK_ORDER>' ORDER BY sequence"
```

Then the projection:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT status, assigned_to_id, assignee_type, budgeted_cost, actual_cost, updated_at, version FROM work_orders WHERE tenant_id = '<TENANT>' AND id = '<WORK_ORDER>'"
```

The row's `status` must equal the last `work_order_transitioned`'s `to_status`,
or `open` if there is no transition yet. If the events list is **empty**, this is
the 409 case and it is the serious one — see *Root cause investigation*.

Is it one work order or many:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT count(*) FROM work_orders w WHERE w.tenant_id = '<TENANT>' AND NOT EXISTS (SELECT 1 FROM event_chain_heads h WHERE h.tenant_id = w.tenant_id AND h.entity_id = w.id AND h.sequence > 0)"
```

Zero is the expected answer. Anything else is the count of rows this system
cannot have produced.

Does the chain itself still recompute:

```bash
docker compose exec -T api python -m nemesis.events.inspect --tenant '<TENANT>' --entity-type work_order --entity-id '<WORK_ORDER>'
```

## Immediate mitigation

**If the chain is intact and only the row is wrong** — the common case, and the
benign one. Replay and rewrite the projection. Idempotent, safe to run live, and
it appends nothing:

```bash
docker compose exec -T api python -c "
import asyncio, uuid
from sqlalchemy import select
from nemesis.db.models.work_order import WorkOrder
from nemesis.db.session import session_scope
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope

TENANT = uuid.UUID('<TENANT>')
TARGETS = [uuid.UUID('<WORK_ORDER>')]

async def main():
    async with session_scope() as session:
        with tenant_scope(TENANT):
            for entity_id in TARGETS:
                result = await replay_entity(
                    session, tenant_id=TENANT, entity_type='work_order', entity_id=entity_id
                )
                await write_projection(session, tenant_id=TENANT, result=result)
    print('rebuilt', len(TARGETS))

asyncio.run(main())
"
```

That is a snippet rather than a command, and the reason is worth knowing before
you paste it at 2am: **there is no `projections rebuild` CLI yet.** The replay
path exists and is the same one the write path uses, so the snippet is the real
mechanism and not a workaround — but it is three lines of Python under pressure.
Read `TENANT` and `TARGETS` twice before running; the operation is idempotent and
safe on the right work order, and on the wrong *tenant* it does nothing at all,
because the replay finds no events. A first-class command is in
`docs/BACKLOG.md`.

Confirm with the two queries above, then tell the officer who reported it what
the status now is — they have been working from a wrong board and may have made a
decision on it.

**If many rows are affected in one tenant**, rebuild the entity type for that
tenant rather than one id at a time. Do it off-peak: it replays every chain.

```bash
docker compose exec -T api python -c "
import asyncio, uuid
from sqlalchemy import select
from nemesis.db.models.work_order import WorkOrder
from nemesis.db.session import session_scope
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope

TENANT = uuid.UUID('<TENANT>')

async def main():
    async with session_scope() as session:
        with tenant_scope(TENANT):
            targets = (
                await session.execute(
                    select(WorkOrder.id).where(WorkOrder.tenant_id == TENANT)
                )
            ).scalars().all()
            for entity_id in targets:
                result = await replay_entity(
                    session, tenant_id=TENANT, entity_type='work_order', entity_id=entity_id
                )
                await write_projection(session, tenant_id=TENANT, result=result)
    print('rebuilt', len(targets))

asyncio.run(main())
"
```

**If the chain does not recompute** — stop. Do not rebuild, do not delete, do not
"fix" the row. A chain that fails verification is a tampering or corruption
question before it is a projection question, and rebuilding destroys the
evidence of what the projection used to say. Go to
[event-chain-integrity.md](event-chain-integrity.md) and raise it as an incident.

**If the row has no events at all**, leave it in place and do not delete it. It
is the only artefact of however it got there. Record its id in the incident and
go on to the next section.

## Root cause investigation

Three causes, in order of likelihood:

1. **A failed projection write that was not retried.** The transition appended
   and the projection write did not land — a worker killed mid-transaction, a
   pool exhaustion at exactly the wrong moment. The log is correct, the row is
   stale, and the rebuild above is the whole fix. The signal is in the api logs
   around the event's `recorded_at` rather than in a metric — search for
   `write_projection` and for the correlation id the event carries.

2. **Something wrote the column outside the writer.** A row whose `status` was
   never any event's `to_status` was set by hand or by code that should not
   exist. Check the deployed revision against `scripts/check_work_order_status.py`
   passing in CI, then check for psql sessions:

   ```bash
   docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT usename, application_name, query_start, left(query, 120) FROM pg_stat_activity WHERE query ILIKE '%work_orders%' AND state <> 'idle'"
   ```

   If this is the cause, the exposure is wider than one row: anything that can
   write a status can write any of them. Treat it as an incident and audit the
   tenant's work orders with the count query above.

3. **A row inserted directly, bypassing routing** — the 409 case. Phase 12's
   routing appends `work_order_created` in the same transaction as the row, so a
   row with no chain came from a migration, a restore from a partial backup, a
   data-fix script, or a sandbox-seeding path pointed at a real tenant by
   mistake. `nemesis/sandbox.py` is the one module permitted to fabricate work
   orders and it is exempted in the status check *for the sandbox tenant*; confirm
   which tenant it ran against:

   ```bash
   docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT t.slug, count(*) FROM work_orders w JOIN tenants t ON t.id = w.tenant_id WHERE NOT EXISTS (SELECT 1 FROM event_chain_heads h WHERE h.tenant_id = w.tenant_id AND h.entity_id = w.id) GROUP BY 1"
   ```

   A real tenant in that output is a data-integrity incident. The honest
   remediation is not to invent a history: either the row is deleted and the
   complaints it was opened for are re-routed, producing a genuine
   `work_order_created`, or it is kept and marked as unverifiable. Inventing
   events to make an orphan row look audited is the one repair this system must
   never make.

## Prevention

- **Already enforced.** `scripts/check_work_order_status.py` runs in `nem check`
  and fails the build if any module outside `projections/writer.py` assigns
  `WorkOrder.status`, constructs one with a status, or names it in an `UPDATE`.
  Two modules carry a written exemption; both are listed in that script.
- **Already enforced.** `scripts/gate_phase14.py` clause 3 walks a whole
  lifecycle against the running stack and then asserts, in the database, that
  the projected status equals the last event's `to_status` and that the chain has
  no gaps. It also seeds the static check with a deliberate violation, so the
  check is known to fail when it should.
- **Phase 23** adds continuous projection-drift detection as a sweep rather than
  a sweep-on-suspicion: every entity type compared against its replay on a
  schedule, with the divergence count as a metric. That is the control that
  makes this page a confirmation step rather than a discovery one, and this page
  can lose its *Symptoms* list when it lands.
- Until then, the detection path is the 409 above plus the nightly chain sweep —
  which means a drifted *status* on an intact chain is found by a human noticing.
  That gap is recorded in `docs/BACKLOG.md`.
