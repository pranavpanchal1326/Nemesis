# Too many closures are auto-confirmed

- **Severity:** high — and **nothing is broken**, which is why this page exists.
  Every number on the dashboard is green: jobs close, SLAs are met, the
  resolution rate climbs. What has failed is the only part of §21.2 that makes
  any of it mean something — somebody checking.
- **Owner:** PROD · SRE
- **Alerts:** `NemesisClosureConfirmationRateLow` — §41.1's own KPI, firing
  when actively-confirmed closures fall below 60% of all closures for six hours
  — and `NemesisClosureNotificationsFailing` when more than half of an hour's
  notification hops were *refused by a transport* (a channel this deployment has
  not implemented records `unavailable` and is excluded, or this would have been
  firing permanently since the day Phase 15 shipped).

  **That KPI rule was wrong until Phase 15 and this page is where you will
  notice.** Its recording rule selected the same series in both halves of its
  ratio — there is no `closure_auto_confirmed` *event*; `auto_confirmed` is a
  payload field on `citizen_confirmed` — so it reported a healthy 100% for any
  traffic at all. It is now computed from
  `nemesis_closure_confirmations_total{outcome}`, whose label separates the two
  endings by design. If you are looking at a dashboard older than this commit,
  the number on it was 1.0.

> **Read this first, because the instinct here is the wrong one.** §21.2 says a
> window that nobody answers auto-confirms. So a high auto-confirmation rate is
> not an error state; it is the system doing exactly what it was told, and the
> temptation is to close the page. Do not.
>
> §3.1 names the trust-collapse mechanism this whole product exists to break:
> *a city reports work as done, nobody checks, the report becomes the truth.*
> A deployment where 95% of closures are auto-confirmed has not fixed that
> mechanism. **It has automated step two of it.** The loop is intact, the
> evidence is real, the SSIM comparison passed — and no citizen is in the loop
> at all.
>
> This page is about finding out *why* nobody is answering. In the common case
> it is not apathy: it is that nobody was ever actually told.

## Symptoms

- `nemesis_closure_confirmations_total{outcome="auto_confirmed"}` dominating the
  same counter's `confirmed` and `disputed` values.
- `nemesis_closure_notification_attempts_total{result="unavailable"}` equal to
  the number of closures — the chain is reaching its in-app fallback every
  time, because nothing else is implemented.
- A ward summary reporting a high resolution count with
  `auto_confirmed_resolutions` almost equal to it.
- A citizen complaining that a problem they reported was marked resolved and
  they were never asked. (This is the symptom that arrives first and through
  the wrong channel.)

### Not this page

- **A handful of auto-confirmations.** Some reporters will not answer. The
  window exists so that a job is not held open forever by silence, and
  `auto_confirm_unconfirmed` defaults to on for that reason.
- **Auto-confirmations on reports with no device.** A complaint that arrived
  through a Phase 4 integration has no citizen to ask; the window is recorded
  as unanswerable and auto-confirms. Check how many of your closures are
  integration-sourced before reading the rate as a product failure:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT device_fingerprint IS NULL AS no_device, count(*) FROM closure_confirmations WHERE tenant_id = '<TENANT>' GROUP BY 1"
```

- **A high *dispute* rate.** That is the loop working hard, and it is a
  different problem — crews closing jobs citizens do not accept. Not an
  incident; a supervision conversation, with §17's appeal path attached.
- **The sweep not running at all.** If windows are expiring and *nothing*
  happens, the jobs sit in `pending_verification` forever. That is a Beat
  problem, not this one: see [The sweep is not
  running](#the-sweep-is-not-running).

## How to confirm

Get the split for the tenant, over a window you choose:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT outcome, count(*) FROM closure_confirmations WHERE tenant_id = '<TENANT>' AND requested_at > now() - interval '14 days' GROUP BY 1 ORDER BY 2 DESC"
```

Then ask the question this page is really about — were they *reachable*:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT state, delivered_channel, count(*) FROM citizen_notifications WHERE tenant_id = '<TENANT>' AND kind = 'closure.verified' AND created_at > now() - interval '14 days' GROUP BY 1, 2 ORDER BY 3 DESC"
```

Read the two together:

| What you see | What it means | Where to go |
|---|---|---|
| `delivered_channel = in_app` on nearly everything | Nobody was pushed anything. The message is sitting in an inbox nobody opens. | [Nobody was told](#nobody-was-told) |
| `state = read` on many, `outcome = auto_confirmed` on the same jobs | They were told, they read it, they did not answer. | [They were told and did not answer](#they-were-told-and-did-not-answer) |
| `state = exhausted` | The chain ran out of hops. Expected today, since the in-app hop cannot fail — if you see this, something is wrong with the chain configuration. | [Nobody was told](#nobody-was-told) |
| Few rows at all | Notifications are not being enqueued. | [No notification was written](#no-notification-was-written) |

## Immediate mitigation

**Only one thing on this page is a fault, and it is first.** If windows are
expiring and *nothing* is closing, the sweep is not running and that is an
ordinary worker problem. Everything after it is the opposite: the loop is
working exactly as specified and the mitigations are about giving citizens
longer to answer and stopping the figure being read as a satisfaction rate.
Neither is a fix. The fix is a transport that reaches people, which is Track
E's.

### The sweep is not running

Windows expire and nothing closes. That is Beat, not the closure loop:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT count(*) FROM closure_confirmations WHERE outcome = 'pending' AND expires_at < now()"
docker compose logs beat --since 1h 2>&1 | grep -i "sweep-closure-confirmations"
docker compose logs worker-io --since 1h 2>&1 | grep -i "closure_sweep_completed"
```

The Beat entry is `sweep-closure-confirmations` at 300 s on the `io` queue. A
backlog with no sweep log is a worker problem —
`docs/runbooks/review-queue-backlog.md` has the queue triage — and a sweep
that logs a scan of zero while the query above returns a backlog is a tenancy
or clock problem worth escalating, because the sweep's scan is deliberately not
tenant-scoped and reads the real clock in exactly one place.

To clear a backlog once the worker is healthy, run the real task rather than
writing statuses:

```bash
docker compose exec -T api python -c "from nemesis.closure.tasks import sweep_confirmations; print(sweep_confirmations())"
```

### Nobody was told

**This is the common case and it is not a bug in Phase 15.** §21.1's chain is
*push → SMS → in-app log fallback*, and today only the last hop exists:

- **Push** needs a stored Web Push subscription, produced by a service worker in
  the browser. That is Track E's and the console does not subscribe to anything
  yet.
- **SMS** is marked ROADMAP in §21.1, and there is nowhere to send one: this
  product collects no contact details at all (§22.1).

So every notification lands in the in-app inbox, which a citizen sees on their
*next visit* — and a citizen who reported a pothole three weeks ago has no
reason to visit. The window expires, silence auto-confirms, and the metric goes
up. Nothing failed. The channel does not exist.

What to do, in order:

1. **Say so, rather than treating the rate as noise.** A tenant reading a
   resolution figure needs to know that the citizen half of §21.2 is not
   reachable in this deployment. `auto_confirmed_resolutions` is reported
   separately on the ward summary and `confirmation_kind` is a three-valued
   field in the API for exactly this reason (ADR-0078, §44) — make sure whoever
   reads the city's dashboard knows which number is which.
2. **Lengthen the window, as a stopgap.** `closure_policy.confirmation_window_hours`
   defaults to 48; a city whose citizens visit weekly gets more answers at 168.
   It is a policy change through the ordinary lifecycle (draft → review →
   approve → activate) and it does not touch code:

```bash
curl -s -X POST http://localhost:8000/api/v1/policies/closure_policy/draft -H "Authorization: Bearer <TOKEN>" -H 'Content-Type: application/json' -d '{"body": {"confirmation_window_hours": 168}, "change_reason": "citizens are not reachable by push yet"}'
```

   Longer windows mean jobs stay in `pending_verification` longer, which the
   department will feel. That trade is the tenant's to make, not SRE's.
3. **Consider turning auto-confirmation off for a pilot ward.**
   `auto_confirm_unconfirmed: false` leaves unanswered jobs open instead of
   closing them. This is the honest setting and the expensive one: it tells the
   truth about how many closures nobody checked, and it fills the queue with
   them. Do not do it tenant-wide without the tenant's agreement in writing.
4. **Escalate Web Push as the actual fix.** Everything above is mitigation. The
   chain is built, the provider interface is registered, and a deployment that
   implements push picks it up with no change to the closure path
   (`closure.notifications.register_provider`). This is Track E work and it is
   the only thing that moves the number.

## Root cause investigation

### They were told and did not answer

Notifications read, windows expired unanswered. Now it is a product question,
and the data to ask it with is in the same table.

- **Check the window against the read time.** A notification read 40 hours into
  a 48-hour window gives a citizen eight hours. Lengthening the window helps
  here for a different reason than above.
- **Check what the notification says.** The body carries keys and not prose
  (`{work_order_id, confirmation_id, expires_at, window_hours}`) — rendering is
  the client's, by design (ADR-0077), so a message that does not explain that
  silence counts as agreement is a client bug, not a server one. The
  `silence_auto_confirms` field is on every pending confirmation in the API
  precisely so the client can say it.
- **Check whether answering is reachable in one tap.** A citizen with no account
  has to arrive from a notification into a device-scoped list; if the console
  asks them to find their own report, they will not.
- Resist the conclusion that citizens do not care. The population that reports
  a pothole is self-selected for caring.

### No notification was written

Few or no rows in `citizen_notifications` while confirmations are being
created. The two are written in the same transaction, so this should be
impossible. Check the api log for the closure path:

```bash
docker compose logs api --since 2h 2>&1 | grep -E "closure_confirmation_requested|notification_enqueue"
```

If confirmations exist with no matching notification row, that is a real defect
and `test_closure_confirmation.py` has a test asserting one window produces one
notification per reporter — reproduce it there before changing anything.

## Prevention

- **Alert on the ratio, not the count.** The count tracks volume; the ratio
  tracks whether anyone is checking. `NemesisClosureConfirmationRateLow`
  deliberately has a six-hour window and `info` severity, because this is a
  trend and not a spike — paging somebody at 3am about it would teach them to
  silence it, and there is nothing to do at 3am anyway.
- **A ratio whose halves can select the same series is worse than no alert.**
  That is how this one spent three phases reading 100%. When you add a rule over
  a label set, check that the two selectors can actually differ on real data —
  `promtool check rules` validates syntax and will pass a tautology happily.
- **Put the two numbers next to each other wherever either is shown.** §44's
  requirement is that the auto-confirmed case stays distinguishable, and the
  reason is this page: a single "resolution rate" is the number that lets the
  mechanism in §3.1 run unobserved.
- **Review the rate when onboarding a tenant**, not after the first quarterly
  report. A city that cannot reach its citizens should know on day one that the
  citizen half of its closure loop is a roadmap item.

## Related

- `docs/adr/0077-a-citizen-notification-is-not-event-sourced.md` — why delivery
  is a mutable row, and why `unavailable` is not `failed`.
- `docs/adr/0078-the-reporting-device-is-the-citizens-only-identity.md` — why
  there is no email to send to, and what "citizen-confirmed" is actually
  claiming.
- `docs/runbooks/closure-verification-unavailable.md` — the other half of
  §21.2, for when the comparison cannot be performed at all.
