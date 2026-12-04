# A closure cannot be verified

- **Severity:** high — not for availability, for **throughput of finished
  work**. Nothing is down. Crews have repaired things and the closures cannot
  be recorded, so the queue fills with jobs that are done, and the department's
  own SLA report says they are late.
- **Owner:** PROD · DATA
- **Alerts:** a rising 5xx rate on
  `POST /api/v1/work-orders/{id}/closure/verification`, and
  `NemesisClosureVerificationUnavailable` when that route's error ratio stays
  above 5% for 15 minutes.

> **Read this first.** There are two completely different situations behind the
> same symptom, and the whole point of this page is to tell them apart before
> anybody changes anything:
>
> 1. **The comparison was performed and it failed.** The API answered **201**
>    with `passed: false` and a `failure_reason`. *This is the control working.*
>    There is no incident. Go to [Not this page](#not-this-page).
> 2. **The comparison could not be performed.** The API answered **4xx or
>    5xx**: a photograph that will not decode, or an artefact that is no longer
>    on disk. That is this page.
>
> §21.2's clause is that a closure cannot reach `resolved` without a *passing*
> comparison. So the one thing you must not do, at any point on this page, is
> close the work order to clear the queue. The state machine refuses it
> (`CLOSURE_GATED_ACTIONS`), `scripts/check_closure_verification.py` fails the
> build on any module that writes the verdict columns, and doing it in psql
> leaves a resolved report with no evidence behind it — which is the exact claim
> this system exists to be able to make.

## Symptoms

- `POST /work-orders/{id}/closure/verification` answering **422** with a detail
  naming "no redacted artefact with that content address" — the client sent an
  address this tenant does not have, or sent a *quarantine* address.
- The same route answering **500**, with
  `VerificationFailedError` in the api log and a detail naming §22.4's retention
  sweep. The row in `submission_media` exists; the file it points at does not.
- The same route answering **500** with `VerificationFailedError` naming an
  undecodable photograph — the artefact is on disk and Pillow will not open it.
- Several supervisors in one department reporting that "closing a job does
  nothing", with jobs piling up in `pending_verification`.

### Not this page

- **A 201 with `passed: false` and `failure_reason: "no_structural_change"`.**
  The photographs are of the same unrepaired scene. This is the gate doing its
  job. The work order went back to `in_progress` and the crew needs to go back
  or explain. If the crew insists the repair is real, go to
  [A verdict the crew disputes](#a-verdict-the-crew-disputes).
- **A 201 with `passed: false` and
  `failure_reason: "photograph_resubmitted"`.** The after photograph is the
  before photograph again — re-encoded, rescaled or cropped. Also the gate
  working. This one is a training or a fraud question and not an outage;
  `nemesis_closure_verifications_total{result="photograph_resubmitted"}`
  trending up in one department is the signal worth escalating.
- **A 422 on a request body containing `"passed": true`.** A client tried to
  assert its own verdict. The server decides; the field does not exist on the
  request model. Fix the client.
- **A 409 naming the missing verification on a `close` transition.** That is
  §21.2 enforced in the state machine. Record a passing verification first.
- **A 404 on a work order in another department.** Authorisation working.

## How to confirm

Find the correlation id in the 500's body, then the exception in the api log:

```bash
docker compose logs api --since 30m 2>&1 | grep -A 20 '<CORRELATION_ID>'
```

Then establish which of the two failure modes you have. Take the content
addresses from the request and ask the database what it holds:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT redacted_sha256, redacted_uri, captured_or_reported_at, purge_raw_after FROM submission_media WHERE tenant_id = '<TENANT>' AND redacted_sha256 IN ('<BEFORE>', '<AFTER>')"
```

- **No rows.** The client is sending an address this tenant does not have. That
  is a 422 and a client bug, not an incident — most often the console sending a
  quarantine checksum, which is refused deliberately so that an unredacted
  photograph of a street can never be served from behind an API.
- **Rows, and `purge_raw_after` in the past.** §22.4's retention sweep has
  taken the artefact. This is the expected cause and it is not a defect. Go to
  [A purged photograph](#a-purged-photograph).
- **Rows, `purge_raw_after` in the future.** The file should be there. Check:

```bash
docker compose exec -T api python -c "from nemesis.trust import stores; p = stores.redacted_store().resolve('<REDACTED_URI>'); print(p, p.exists(), p.stat().st_size if p.exists() else 0)"
```

A missing file whose retention has not expired, or a zero-byte file, is a
storage incident. Go to [A missing artefact](#a-missing-artefact).

## Immediate mitigation

**There is nothing to roll back and no switch to pull**, which is the shape of
this page: the loop is working and a specific closure cannot be recorded. What
follows is the action for each of the three causes *How to confirm* separates.
In all three, the work order stays where it is. A closure can be disputed and
reopened later, so the irreversible part is not the status — it is the log: a
report recorded as resolved with no comparison behind it is a claim the city
cannot substantiate afterwards, and substantiating that claim is the whole
reason this system exists.

### A purged photograph

**This is a decision, not a repair.** The before photograph is gone because the
tenant's retention policy said it should be, and no comparison can be performed
against it — ever. The closure has to be decided by a human, and the system
needs to record that it was.

Do not re-run anything. Do not restore the artefact from a backup to make the
comparison pass: that puts a photograph the tenant deleted back on disk to
satisfy a workflow, which is a §22 violation committed to clear a queue.

The path:

1. Confirm the report's age against the tenant's retention period. A closure
   being verified against a report older than the retention window is the normal
   case here, not an anomaly — it means the job sat in the queue longer than the
   city keeps photographs.
2. The work order stays in `pending_verification`. A department head decides the
   closure out of band, on the strength of the crew's own record, and the
   decision is recorded as a dispute or an escalation under §17 rather than as a
   verification.
3. **Raise it as a policy problem, because that is what it is.** A retention
   period shorter than the time a job spends in the queue guarantees this
   recurs. Either the retention period or the SLA is wrong, and the tenant has
   to pick. `docs/runbooks/sla-escalation.md` is the other half of that
   conversation.

### A missing artefact

Retention has not expired and the file is not there. Treat it as a storage
incident:

1. Check whether it is one file or many:

```bash
docker compose exec -T api python -c "
from nemesis.trust import stores
root = stores.redacted_store().root
print(root, root.exists())
print(sum(1 for _ in root.rglob('*.jpg')), 'artefacts on disk')"
```

Compare against `SELECT count(*) FROM submission_media WHERE purge_raw_after >
now()`. A large gap is a volume that is not mounted where the api expects it, or
a mount that came up empty — check the compose volume for `upload_dir` before
concluding anything was lost.

2. One missing file among many present is a different problem: an interrupted
   write, or a purge that ran against the wrong row. Check the purge job's own
   log (`nemesis.trust.retention`) for that checksum.
3. Either way, the closure itself follows [A purged
   photograph](#a-purged-photograph) — there is nothing to compare against, and
   the decision path is the same. The storage incident is tracked separately;
   do not let it hold the department's queue hostage.

### An undecodable photograph

Pillow will not open an artefact the redaction stage wrote, which should be
impossible — the redactor re-encodes everything it writes. Two real causes:

- A truncated file (interrupted write, full disk). `du -h` the file; a few
  hundred bytes is the tell. Check disk space on the volume.
- An artefact written by something that is not the redaction stage. That is a
  serious finding: `check_media_redaction.py` exists to make it impossible, and
  a file in the redacted root that the redactor did not write means somebody
  bypassed it. Escalate to SEC before anything else.

## Root cause investigation

Two different investigations live here, and which one you want depends on what
*How to confirm* told you. A missing artefact whose retention has not expired is
a storage problem: finish it in [A missing
artefact](#a-missing-artefact) above, which has the queries, and treat the
closure itself as decided out of band. A comparison that runs and keeps
refusing honest work is a measurement problem, and that is the rest of this
section.

### A verdict the crew disputes

A crew insists the repair is real and the comparison keeps failing with
`no_structural_change`. Before assuming either side is wrong, reproduce the
measurement yourself — the verdict is arithmetic and the event carries
everything needed to re-run it:

```bash
docker compose exec -T api python -c "
from nemesis.closure import imaging
from nemesis.db.models.trust import SubmissionMedia
from nemesis.trust import stores
BEFORE, AFTER = '<BEFORE_SHA256>', '<AFTER_SHA256>'
store = stores.redacted_store()
pair = [store.path_for(sha).read_bytes() for sha in (BEFORE, AFTER)]
print(imaging.compare(*pair))"
```

That prints the `Comparison` the verdict was computed from — `region_min` (the
decisive number), `frame_mean` (context), how many of the sixteen regions scored
at all, and the perceptual distance. Read the two scores together:
`region_min` 0.6 with `frame_mean` 0.98 is one patch of road repaired;
0.6 with `frame_mean` 0.62 is a photograph of somewhere else.

What to look at, in order:

1. **The repair's share of the frame.** `closure/imaging.py` reports the
   *lowest-scoring region* of a 4×4 grid, not the frame mean, precisely so a
   small repair is not drowned — but a repair much smaller than a sixteenth of
   the frame may still not separate. A photograph taken from across the road
   makes a real repair invisible to any measure. The fix is how the photograph
   is taken, and it is a training point, not a threshold change.
2. **Whether the two photographs frame the same scene at all.** A before taken
   portrait and an after taken landscape share almost no structure, which
   scores as a large change and *passes* — the opposite failure, and worth
   knowing the loop has it.
3. **The threshold.** `closure_policy.ssim_threshold` defaults to 0.90, and the
   fixture pair this repository ships separates 0.418 from 1.000, so there is a
   lot of room. Moving it is a policy change — draft, review, approve, activate
   — and it is a tenant-wide decision, so do not reach for it to unblock one
   job. ADR-0076 has the measurements and the reasoning.

## Prevention

- **`nemesis_closure_verifications_total{result=...}` is the signal, not the
  error rate.** A department whose `no_structural_change` ratio climbs has a
  supervision problem; one whose `photograph_resubmitted` ratio climbs has a
  training or a fraud problem. Neither shows up as an outage, and both are worse
  than one.
- **Watch retention against queue age.** The purged-photograph case is entirely
  predictable from `purge_raw_after` versus the age of the oldest job in
  `pending_verification`. If those two lines are converging, this page is in
  your future.
- Do not add a "force close" affordance. Every incident on this page has a path
  that keeps the evidence claim intact, and the one that does not is the one
  somebody will reach for at 2am.

## Related

- `docs/adr/0076-the-ssim-delta-is-a-regional-minimum-computed-in-house.md` —
  the measure, the threshold and the measurements behind both.
- `docs/runbooks/closure-auto-confirmation.md` — the other half of §21.2, for
  when verifications pass and nobody confirms them.
- `docs/runbooks/work-order-projection-drift.md` — if the status on the screen
  and the log disagree, that is a different page.
