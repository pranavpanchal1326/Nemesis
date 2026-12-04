# ADR-0078 — The reporting device is the citizen's only identity

- **Status:** Accepted
- **Date:** 2026-12-04
- **Owner:** SEC · PROD
- **Blueprint:** §21.2, §21.3, §22.1, §11.3, §13

## Context

§21.2 requires that the citizen who reported a problem be asked whether the
repair is real, and that their answer close or reopen the work order. §22.1
requires that this product collect no citizen accounts and no contact details —
no email, no phone number, no name. Those two requirements have to be satisfied
at the same time, by the same request.

The only thing the system holds that connects a person to a report is the
`device_fingerprint` recorded in `complaint_submitted`. §11.3 collects it for a
different purpose — detecting coordinated abuse, several reports from one device
— and §22 forbids it leaving the system. Phase 15 needs it to answer a question
nobody anticipated when it was introduced: *is the caller the person who
reported this?*

The alternatives are all worse, and most of them are worse in the same way:
they require collecting something. A magic link needs an email address. An SMS
code needs a phone number. An account needs both plus a password reset path and
a §26 retention schedule for the account itself. Every one of them trades the
whole §22.1 posture for an authentication story, and a city that cannot promise
anonymous reporting gets fewer reports about the things that matter most.

## Decision

**A citizen is authorised by presenting the device fingerprint their report was
submitted with, in the `X-Nemesis-Device` header, and by nothing else. The
weakness of that is stated in the code, in the API documentation and here, in
those words.**

- Every citizen-facing closure route (`/closures/pending`,
  `/closures/{id}/response`, `/closures/messages`, `/closures/streak`) takes the
  fingerprint from a **header, never a query string** — §22's rule, because a
  query string lands in access logs, browser history and referrers.
- No route carries a `requires(...)` dependency. These are not operator routes
  and there is no session: the fingerprint *is* the authorisation, and a
  permission check on top of it would be theatre. A test asserts that no citizen
  route declares one, so the two never drift.
- **Every unanswerable case returns one identical `404`**: an unknown
  confirmation id, a confirmation belonging to another device, one belonging to
  another tenant, and one that has already expired. A distinguishable response
  would turn the endpoint into an oracle for "does this confirmation exist", and
  the id is a UUID in a URL a citizen might paste anywhere.
- **It is not an escalation, and that is the load-bearing argument.** The
  fingerprint was already required to *submit* the report, and the complaint is
  readable through the public API, so anybody holding it could already see
  everything these routes reveal. What the fingerprint newly authorises is one
  action — confirming or disputing a repair — whose worst-case abuse is that a
  work order is reopened or closed a day earlier than silence would have closed
  it anyway. The blast radius is a work order's status, and every change to it
  is an event with the device recorded.
- **The fingerprint stays out of the event log.** It is written to
  `closure_confirmations` and `citizen_notifications`, which are tenant-scoped
  rows under §26's retention schedule, and never into an event payload — which
  is hash-chained, permanent, replayed into every projection, and readable by
  every projector. The log records *that* a device confirmed; the row records
  *which*.
- **The streak is a display, not a lever.** §21.3 also mentions a priority
  boost for citizens with a verification streak. That half is deliberately not
  shipped: a queue-position lever driven by a resettable, self-asserted string
  is a fraud mechanism, not a loyalty mechanism. `closure/streaks.py` computes
  the number on read from closed work orders, stores nothing, and
  `check_closure_verification.py` fails the build if any module under
  `severity/`, `sla/`, `routing/` or the workflow's queueing paths imports it.
- **A report can have no device at all.** A complaint that arrived through a
  Phase 4 integration has no fingerprint, so it has no citizen who can be
  asked. The window is recorded as unanswerable and auto-confirms as
  *unconfirmed* when it expires — which is exactly what §21.2 says silence
  means, and strictly better than the alternative of leaving every
  integration-sourced report permanently open.

## Alternatives considered

**A citizen account.** Rejected on §22.1, which is a product promise and not a
technical preference. It is also the only alternative that would genuinely fix
the problem this ADR documents, which is why the "revisit when" below names it.

**A magic link to an email address, collected at submission time, optional.**
Rejected. "Optional" splits the citizen population into two authentication
paths, one of which is much weaker, and the weaker one still has to work — so
the system carries both and is as strong as the weaker. It also makes an email
address a thing this product stores, which changes its answer to "what do you
hold about me" from "nothing" to "it depends".

**A signed token issued at submission and stored client-side.** Rejected as
security theatre over the same secret. Possession of the token would be exactly
as transferable as possession of the fingerprint; the signature proves the
server issued it, which was never the thing in doubt. It would add a key, a
rotation story and an expiry argument to buy nothing — and it would hide the
weakness this decision needs to keep visible.

**Refuse to let a citizen confirm at all; auto-confirm everything after the
window.** Rejected because it deletes §21.2's loop. Auto-confirmation is the
*absence* of an answer, and a system where the absence is the only possible
outcome has no citizen verification in it — only a delay.

## Consequences

**Easy.** No credentials, no sessions, no reset flows, nothing to breach. A
citizen clears their browser and loses their streak, which is a feature nobody
will thank us for and a liability nobody can be harmed by.

**Hard — and this is the honest cost.** It is a bearer identity with no
revocation. A shared kiosk leaks it to the next user. A cleared browser loses it
permanently, with no recovery path, so a genuine reporter can be shut out of
their own confirmation. Someone who obtains a fingerprint can answer that
device's windows. All three are real, none is mitigated by anything in this
design, and the mitigation that exists — the blast radius argument above — is a
limit on the damage rather than a defence.

**Hard.** §44's distinction between a citizen-confirmed closure and an
auto-confirmed one now rests on a weak identity. A city reading
"citizen-confirmed" is reading "somebody holding the reporting device said
yes". That is why `confirmation_kind` is a three-valued field rather than a
boolean, and why the auto-confirmed case is reported separately everywhere it
surfaces instead of being folded into a single satisfaction figure.

**Committed to.** `X-Nemesis-Device` is a released API contract on four routes.
A real identity arriving later must be *added* alongside it, not swapped in, or
every device that has ever reported loses its pending windows.

## Revisit when

- §22.1's no-accounts posture is revisited for any reason. This decision is
  downstream of it and should be reopened in the same conversation, not after.
- Phase 17 attaches a contractor's rating to confirmation outcomes. The moment a
  confirmation affects somebody's money, the cost of a transferable bearer
  identity changes by an order of magnitude, and the appeal path §17 requires
  has to account for "a device said so".
- §21.3's priority boost is proposed again. The answer is in
  `closure/streaks.py` and in this ADR; if the answer changes, the identity must
  change first.
