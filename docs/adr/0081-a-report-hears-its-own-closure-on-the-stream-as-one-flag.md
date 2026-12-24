# 0081 — A report hears its own closure on the stream, as one flag

- **Status:** Accepted
- **Date:** 2026-12-23
- **Owner:** SEC · PROD
- **Blueprint:** §9.1, §21.2, §22.1, §26.3, §26.4, §44 · §E8.1, §E14.3, §E27
- **Extends:** ADR-0016 · **Related:** ADR-0033, ADR-0039, ADR-0043, ADR-0045

## Context

§E8.1 binds the character to the log in one sentence: *when `citizen_confirmed`
arrives on the WebSocket, `relief` fires.* The film's figure is the person who
filed the report, so once the reader files, `StoryFigure` scopes the figure's
subscription to that report's id. `citizen_confirmed` is published against the
**work order**. A scoped figure never received it, and no fixture could have
changed that: the clause skipped in `tests/ink.spec.ts` would have failed with a
real closure in hand.

G18 found the same fault on the map, where a closure names a job and a pin is a
cluster, and joined the two through `work_order_created`, whose shaped payload
already carries `cluster_id`. A report has no such join on the stream. What it
has is its own record of the closure: `complaint_closure_recorded`, appended to
every report the job answers, in the same transaction as the job's
`citizen_confirmed`. It reached the browser as `{}`, because ADR-0016 is
default-deny and no shape had been decided for it.

So this ADR answers the question ADR-0045 answered for two other events: **what
may an unauthenticated stream say about a report's closure?**

## Decision

**`complaint_closure_recorded` publishes one field on `/ws/pipeline-events`:
`auto_confirmed`.**

| Field | Broadcast | History | Why |
|---|---|---|---|
| `auto_confirmed` | ✅ | ✅ | `false` is a citizen's yes, `true` is a window that ran out, and `null` is a step that ended nothing: verified, disputed, reopened, or closed by the department. The catalog sets the flag on `confirmed` and on nothing else, so one field carries all three readings. |
| `outcome` | ❌ | ✅ | Nothing that reacts to the envelope needs it. The ledger takes its words from the history, which is the authority anyway (§E14.3). |
| `ssim_score` | ❌ | ✅ | No repair score is on the stream anywhere: `ssim_verification_completed` publishes nothing. A score attached to a job is a statement about whoever did the job (§22.2, ADR-0039), and putting one on a public stream is a decision of its own. |
| `work_order_id` | ❌ | ❌ | It would state a join from every report id to a job, from the job through `work_order_created` to a cluster, and from the cluster through `cluster_created` to a place. That is the `merged_complaint_ids` ADR-0016 refused, reached by another road. |

**What this adds to the stream: no new fact.** A reader of the whole stream
learns that the report with this id closed on a citizen's yes, closed on
silence, or took a step that was neither. All of that was already on the stream
one entity over. The job's `citizen_confirmed` carries the same flag, and the
report's own envelope comes from the same transaction with the same microsecond
timestamp. The field turns an inference into a statement. The residual, that a
report's closure can be read off the stream at all, was accepted when Phase 15
began writing both events.

**The argument does not rest on the report's id being secret.** That matters,
because it is not secret (see *Found while deciding this*). The argument is
adjacency on the stream itself, and it holds for anyone who can read the
stream.

**What the flag means on a report's chain, stated so nobody over-reads it.**
`false` means a citizen confirmed the job that answers this report. It does not
mean this report's own reporter answered. The first yes closes the job, and
`record_complaint_closure` writes the same ending onto every report in the
cluster. The figure's words are *"it was confirmed"*, which is true of every one
of those reports.

The frontend binds it in `ink/live-ink.ts` as a second `relief` row, read
through `lib/realtime/closure.ts`. A figure scoped to a report hears only that
report's chain. A figure that stands for the system hears both chains, and
because `confirmed` is terminal for `relief`, one closure moves it once.

## What this ADR declines: a place for an abuse flag

The same review found the map's `flagged` pin state unreachable for the same
reason: `abuse_pattern_flagged` names a report, publishes `{}`, and the pins are
places. It is **not** given a link. The state, its branch and its strings are
removed instead, and `clay/live.ts` says why where the branch used to be:

- The link would be a report-to-place join on the stream, `complaint_clustered`'s
  `cluster_id`, which is the refusal above in a third shape.
- The backend does not let the flag change a report's status (ADR-0033). A pin
  that changed would say something the record does not.
- ADR-0039 puts a flag on screen only with its disclaimer and its appeal path,
  which a pin has no room for, and §E27 gives this event to the console, not the
  map.

## Alternatives considered

**Publish `work_order_id` on the report's closure,** so the figure can follow
the job's `citizen_confirmed`. Rejected: it is the report-to-place join in the
table above, and it would make the broadcast the surface that states it.

**Join on the client through the report's read path.** `GET /complaints/{id}`
returns `work_order_id`, so the film could read it once the report is routed and
widen the figure's subscription to the job, with no change to the stream at all.
Rejected, because it trades one field for a stateful join in the browser: a read
that has to land between routing and the closure, two ids per figure, and a
binding that silently stops working after a reload, or on any surface that never
made the read. The report's own chain already records the closure for exactly
this reader, which is why `ComplaintClosureRecordedV1` exists (§9.1), and the
stream should let a surface that follows one report hear it there.

**Publish the history's shape** (`outcome`, `auto_confirmed`, `ssim_score`).
Rejected. ADR-0043 refused one table with an audience flag because of the
coupling it hides, `outcome` has no consumer on the stream, and `ssim_score`
would be the first repair score on it.

**Drop `relief` from a scoped figure, and say so.** Rejected. §E8.1's sentence
is the character's whole claim, the reporter is the one person for whom relief
means anything, and the event already existed on the right chain. What was
missing was one field.

## Consequences

- `RealtimeShapedEventType` grows from ten members to eleven, regenerated into
  `frontend/src/generated/`.
- The film's figure can be relieved by its own report's closure.
  `tests/ink.spec.ts` keeps the clause skipped by name, for the one reason left:
  no fixture carries a filed report's repair as far as the reporter's answer.
  `docs/reports/character-relief-gate.md` records that.
- The broadcast and history tables both shape this type, differently: one field
  against three. That divergence is what ADR-0043 kept two tables for.
- A ledger row built from the socket still cannot say which closure it was,
  because `outcome` stays off. The ledger reads the history.
- `test_each_report_hears_how_its_own_closure_ended` asserts what the relay
  publishes after a real confirmation and a real expiry, so the shape is checked
  on the wire and not only in the shaper.

## Found while deciding this — not decided here

> **Decided in ADR-0089, 2026-12-24.** The stream now carries a handle, and the
> figure is scoped to that handle. The text below is the finding as it stood.

**Report ids are on the public stream, and a report id opens the report.** Every
complaint-chain envelope carries the report's UUID as `entity_id`, and
`/ws/pipeline-events` needs only a tenant id. `GET /complaints/{id}` and
`GET /complaints/{id}/events` are both `public()` and treat that UUID as the
capability, which ADR-0043 calls *"unguessable … and it is not enumerable"*.
Anyone listening to the stream can enumerate it. The first of those routes
returns the report's exact `latitude` and `longitude`, which §22.1 treats as
personal data, along with its `cluster_id` and `work_order_id`. For the same
reason, the claim in `events/disclosure.py` that *"nothing on a complaint's own
read path publishes"* `work_order_id` is out of date.

The film, the figure and the citizen loop's reconciliation all recognise a
report by its id on the stream, so the fix is a design decision of its own: an
opaque per-report handle on the stream, a capability that is not the entity id,
or authenticated reads. It is not taken here.

## Revisit when

- **The stream stops carrying report ids, or a report id stops opening the
  report.** The figure's scoping and this shaper both assume that a surface
  following one report can recognise that report's envelopes. Re-derive both
  against whatever handle replaces the id.
- **Phase 13 lands.** An authenticated submitter is a third audience, and
  `outcome` on their own report's stream is the row most likely to move.
- **A surface that reacts to the envelope needs `outcome`,** for example a
  dispute beat. Add it with a test beside it, and move the row.
