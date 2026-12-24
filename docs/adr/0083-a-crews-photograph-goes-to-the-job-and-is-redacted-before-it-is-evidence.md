# 0083 — A crew's photograph goes to the job, and is redacted before it is evidence

- **Status:** Accepted
- **Date:** 2026-12-23
- **Owner:** PROD · SEC
- **Blueprint:** §11.1, §15.5, §21.2, §22.1, §22.4, §44 · §E20
- **Extends:** ADR-0031, ADR-0056 · **Related:** ADR-0079

## Context

A milestone names its photograph by the SHA-256 of the **redacted** copy
(§15.5). A crew member has no way to learn that hash: redaction runs in a worker
after the upload is acknowledged, and no response they may read carries it. So
`/field` could photograph a job and could not attach the photograph to it. The
D1 journey closed that gap with a script.

Three facts shaped the answer:

1. The face detector is installed only in the `worker-ml` image. The API cannot
   redact while the request waits.
2. What `/field` could do was file the photograph as a **citizen report**. Taken
   at the job, such a report can join the very incident being repaired: it
   raises the report count, and the crew is then asked to confirm its own repair.
3. A work order's trail is returned as stored to everybody who may read the job.
   A quarantine address put in an event there would be readable, for ever.

## Decision

**The photograph is uploaded to the job, and the server attaches it.**
`POST /work-orders/{id}/evidence` takes the image, the stage and an
`Idempotency-Key`, under `work_orders:evidence` on that job. It writes the image
to quarantine, writes one row in `evidence_uploads`, commits, and answers `202`
with an id and `pending`.

**Neither the upload nor the list returns a hash or an address.** The worker reads
quarantine through `trust.verification`, which stays the pipeline's one reader,
redacts with the same function a report's photograph goes through, and only then
calls `record_evidence` with the redacted hash, as the person who took it. An
image that could not be redacted is never evidence.

**`evidence_uploads` is not event-sourced.** It holds a quarantine address and
the state of a delivery. The fact worth keeping for ever, that evidence was
recorded at a stage and by whom, is still `milestone_evidence_uploaded`.

**`submission_media` belongs to a report or to a job, and never to both.**
`complaint_id` becomes nullable beside a new `work_order_id`, with a CHECK that
exactly one is set. Evidence carries no perceptual hash there, so the duplicate
search over citizens' photographs cannot match it, and no coordinates from the
file, because nothing reads them. An officer may open a job's photograph when
their review grant covers that job.

**A refusal is shown, not logged.** An upload ends as `recorded` or `refused`,
with a reason: the file could not be read, the job had moved on, or it was never
processed. `GET /work-orders/mine` carries the state of each stage, so the
person who can take the photograph again is the person told.

**"Mine" is a relationship as well as a grant.** The list holds live jobs
assigned to the person, or to the contractor firm their account belongs to, and
only where their evidence grant also covers the job. It returns three at most,
most urgent first, with the true total.

**The phone keeps one queue.** An evidence photograph is a row in the same
IndexedDB outbox as a report, with the job and stage beside it, under the same
key-before-send rule (ADR-0056). A signed-out phone keeps the photograph and
waits for a sign-in, because an expired session says nothing about the image.
Evidence is recorded as whoever is signed in when it arrives, so on a shared
phone a photograph also waits for the person who took it.

## Alternatives considered

- **Return the redacted hash to the crew, and let the phone call the milestone
  route.** Needs a phone to poll for minutes with a live session, in the places
  where phones have neither signal nor battery. It also hands out an address
  whose only use is to be sent straight back.
- **File it as a report, then link it.** Fact 2.
- **Accept the quarantine hash on the milestone route.** Breaks the rule that a
  quarantine address does not travel through an API (§22.1).
- **Redact in the API process.** Puts the detector, and its memory, in the
  process that answers every request.
- **An event for the upload.** Fact 3, and a purge could never reach it.

## Consequences

- A photograph becomes evidence some seconds after it is sent. The screen says
  "being checked" for that time and never claims more.
- If `worker-ml` is down, or the queue loses the task, the upload waits and a
  sweep sends it again: after a minute, then at growing gaps up to an hour. After
  about a day it is refused, so nobody waits on a photograph that will not arrive.
- The raw image of evidence has the same §22.4 clock as a report's, stamped at
  upload so that a refused one has it too. The purge itself is Phase 26's.
- The camera at the bottom of `/field` still files a plain report. It is for
  what a crew finds, not for the job it was sent to.

## Revisit when

The milestone set becomes tenant data (`docs/BACKLOG.md`), or a crew needs to
send something that is not an image.
