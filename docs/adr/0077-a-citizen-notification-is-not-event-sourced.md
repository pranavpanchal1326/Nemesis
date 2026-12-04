# ADR-0077 — A citizen notification is not event-sourced

- **Status:** Accepted
- **Date:** 2026-12-04
- **Owner:** PLT · SEC
- **Blueprint:** §21.1, §9.1, §22, §26

## Context

§9.1 is the strongest rule in this system: a state change and its event are
written in one transaction, the `events` table is hash-chained, and nothing
mutates a row without a fact to explain it. Phase 15 added two tables, and the
first one — `closure_confirmations` — follows that rule exactly: it is a
projection of `citizen_confirmation_requested` / `citizen_confirmed` /
`citizen_disputed`, authoritative for nothing, and a reconciliation test proves
it agrees with the log.

The second table, `citizen_notifications`, is §21.1's fallback chain: *push →
SMS → in-app log fallback (always available on next visit)*, with the whole
chain required to be "decoupled from the main pipeline via a Celery-based
notification worker so a notification failure never blocks a work order".

Putting the chain on the event log is the consistent-looking move. Each hop
would be an event; the row would be a projection like everything else; the
audit trail would cover the delivery as well as the decision. And the default in
this repository is that a new table is event-sourced unless there is an argument
against it — ADR-0073 made the same decision for saved views, which is why this
one exists rather than being assumed.

Three things argue against it.

**A notification is not a fact about the city.** The events in this system are
claims a city can be held to: a report was submitted, a severity was computed, a
work order was closed with this evidence. "We tried to push to this endpoint and
it returned 503" is a fact about an *attempt to reach a phone*. It has no
bearing on what happened to the pothole, and six months later nobody disputing a
closure needs it.

**The log is append-only and permanent; delivery endpoints must not be.** §22's
posture is that this product collects no citizen contact details, and §26's
retention schedule erases what it does collect. An event payload is the one
place in this system that is deliberately immune to both: it is hash-chained, it
outlives the complaint it refers to, it is replayed into every projection, and
it is read by every projector. A push subscription or (when SMS ships) a phone
number written there is a minimisation liability that no retention job can
reach without breaking the chain.

**The chain's own last hop is a row, not a message.** §21.1 ends at an in-app
fallback "always available on next visit". That is this table. The row exists
from the moment the closure commits, before any transport is attempted, which
is exactly why a notification cannot be lost — and a row that is the delivery
cannot also be a projection of the delivery.

## Decision

**`citizen_notifications` is a plain, tenant-scoped, mutable table. No event
type describes a notification, and no projector writes one.**

- `closure.notifications.enqueue` writes the row inside the caller's
  transaction and returns. It opens no socket and cannot raise for a transport
  reason, so a closure that commits has its notification recorded as `pending`
  and a closure that rolls back has none.
- `closure.notifications.deliver` walks the policy's channel chain on a Celery
  worker, appends each hop's result to an `attempts` array, and stops at the
  first hop that accepts. It is idempotent on an already-delivered row, because
  Celery offers at-least-once and a redelivered task must not double-send.
- The terminal states are `delivered`, `read` and **`exhausted`** — not
  `failed`. A chain that reached no transport still left the row the citizen's
  next visit reads, so "nothing was pushed" is a recorded outcome and not an
  error.
- A channel this deployment does not implement records `unavailable` rather than
  `failed`. `failed` means a transport refused, which is an incident;
  `unavailable` means there is no such transport here, which is a roadmap item.
  A metric that collapsed the two would show a permanent 100% push failure rate
  and teach every operator to ignore the alert.
- **The body carries keys, not sentences.** `{work_order_id, confirmation_id,
  expires_at, window_hours}` and nothing else — no rendered prose, no citizen
  free text, no contact detail. Localisation is §12's and belongs to the client
  that renders it, and a notification body is the last place a city's three
  languages should be frozen. A test asserts the key set and that no value
  contains a space.
- What *is* event-sourced is every decision the notification is about:
  `citizen_confirmation_requested` carries the window and the policy version,
  and the confirmation or dispute that follows is a first-class event on the
  work order's chain. The audit covers the question and the answer. It does not
  cover the courier.

## Alternatives considered

**One event per hop.** Rejected on the minimisation argument. It also inverts
the §21.1 requirement it would be serving: an event per hop means the delivery
worker writes to the hash chain, and a chain write that fails is a chain write
that must be retried, which couples the notification path back to the thing it
was required to be decoupled from.

**One summarising event when the chain terminates.** Rejected as the worst of
both. It still writes endpoints to a permanent log (that is the summary's
content), it still couples the worker to the chain, and it buys an audit of an
attempt rather than of a decision. If a future requirement needs delivery
figures, they are a metric and a warehouse table — Phase 23's — not a fact
about a city.

**No table at all: push, and if it fails, nothing.** Rejected because it
contradicts §21.1's own last hop. The in-app fallback is the only channel this
deployment actually has today, and it *is* the row.

## Consequences

**Easy.** The closure path has no transport in it at all, which is the
requirement stated as a property rather than as a hope. Delivery can be
retried, redelivered, or run hours late with no effect on the work order, and
`test_closure_notifications.py` proves `enqueue` touches no transport by
registering a provider that raises on every channel.

**Hard.** Delivery history is now *erasable*, which is the point and also a
real loss: a dispute about "nobody told me" is answered by a mutable row rather
than by the hash chain. The mitigation is that the question the dispute actually
turns on — was a window opened, for how long, and did anybody answer it — is in
the log, with the policy version that set the window.

**Hard.** This is the second non-event-sourced table in the system (after saved
views, ADR-0073) and the pattern needs a stated boundary before it becomes a
habit. The boundary: a table may be plain if it records *this system's attempts
to act on the outside world*, or a user's own convenience state, and never if it
records what happened in the city. A third candidate should be argued against
that sentence.

**Committed to.** `citizen_notifications.state` and the `attempts` shape are
read by the citizen API, so they are a released contract even though they are
not events — and they get no upcaster if they change, only a migration.

## Revisit when

- Web Push ships (Track E). The row gains a real endpoint, which makes the
  minimisation argument above concrete rather than anticipatory, and §26's
  retention schedule needs an entry for this table.
- SMS leaves ROADMAP. A phone number is a contact detail this product does not
  currently hold at all; collecting one is a §22 decision well above this ADR's
  pay grade, and it should be made before the gateway is chosen, not after.
- Phase 23's warehouse wants delivery rates. That is where the figures belong,
  and this table is its source — which is an argument for keeping the `attempts`
  array shaped for aggregation rather than for reading.
