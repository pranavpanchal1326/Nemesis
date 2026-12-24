# 0089 — A report is broadcast under a handle that opens nothing

- **Status:** Accepted
- **Date:** 2026-12-24
- **Owner:** SEC · PROD
- **Blueprint:** §9.1, §22.1, §26.2, §26.3, §26.4, §27.3 · §E14.3, §E16, §E17.4
- **Extends:** ADR-0016, ADR-0043 · **Related:** ADR-0022, ADR-0040, ADR-0045, ADR-0081

## Context

Two decisions were each right alone and wrong together.

ADR-0043 made a complaint's UUID the capability to read the complaint. It is
random, it is handed to one person, and, the ADR says, *"it is not
enumerable"*. ADR-0016 made the realtime payload default-deny. It decided what
an envelope may carry and never questioned the envelope's own `entity_id`, which
for a complaint is that UUID.

`/ws/pipeline-events` needs only a tenant id, which is not a secret. So the
stream enumerated the capability. ADR-0081 found this by reading the code and
left it undecided. `test_report_enumeration.py` was written first and confirmed
it against the unchanged code: a listener took a report's id off the stream, and
that id alone returned `18.520431, 73.856743`, the exact position §22.1 treats
as personal data, along with the report's cluster and work order. `?since=`
extended it to as much recent history as one replay carries.

Looking for the same mistake elsewhere found three more surfaces that gave out
report ids:

- **Webhooks** send the same envelope, and the receiver keeps it.
- **`GET /simulations/evaluation-sets/{code}/labels`** was `public()` and lists
  the complaints a set judges.
- **`GET /simulations/runs/{run_id}`** was `public()` and returns the stored
  report, which names each complaint the candidate would have treated
  differently.

The constraint that makes this more than a deletion: the film, the ink figure
and the citizen loop all recognise a report by its id on the stream, and a
citizen's tracking page has to go on working with no account.

## Decision

**1. The stream and the webhooks name a report by a handle.** `entity_id` on a
`complaint` envelope is `rpt_` plus 128 bits of a domain-separated SHA-256 of
the id. No route accepts a handle, and the id is 122 random bits, so a handle
cannot be searched back to one.

The substitution is inside `build_envelope`, which the relay, the replay and the
webhook dispatcher all call, so no caller can forget it. It is default-deny like
the payload shapers: a cluster and a work order go out under their own ids
because no unauthenticated route opens anything with either, and any chain
published later gets a handle until somebody argues otherwise.

**2. Whoever holds the id is told the handle.** `stream_handle` is on the 202,
on `GET /complaints/{id}` and on `GET /complaints/{id}/events`. The join goes one
way. From the id you can get the handle, and from the handle you can get
nothing.

**3. `GET /complaints/{id}` coarsens its coordinates to `GPS_DECIMALS`,** about
110 m, through ADR-0016's own function. This is not needed to close the stream,
and it is here because the stream was not the only way an id travels: it is in
the tracking URL, in browser history, and on a receipt people forward. ADR-0043
already withheld `latitude` and `longitude` from the history for that reason,
*"the id is a capability, not proof of who is holding it"*, and the projection
beside it contradicted that. No screen reads the exact values.

**4. The two simulation reads need `simulation:read`,** a permission that
already existed, was already granted, and that no route used. The lists of runs
and of sets carry no ids and stay open.

**5. ADR-0043's premise is now a test.**
`test_no_other_anonymous_route_names_a_report` walks every `public()` route's
declared response and fails if a `complaint_id` appears outside a short list of
routes where the caller supplied the id or is the reporter. It cannot see inside
an untyped `dict`, which is how the stored run report escaped a schema search;
the test says so.

### In the browser

The query cache is where the two names meet. The reconciler still marks
`envelope.entity_id` dirty, and `refetchReport` finds the cached read whose body
says that handle and refetches it by id. An event that beats the first read
waits for that read and then asks again, so the hint is not lost. The film keeps
both names from the receipt: it reads with the id and listens with the handle.

## Alternatives considered

**A read capability that is not the entity id**, such as a receipt token, with
the stream left alone. This is the other half of the same split, and it moves the
secret to a new value instead of moving the broadcast to a new name. Rejected
because the id is already the secret everywhere it matters: the receipt, the
tracking URL, the offline queue and the work-order screens. Every one would have
to change, a lost token would need a recovery path with no account behind it,
and the stream would still be publishing a durable key into every internal table.

**A random handle in a column.** Rejected because
`complaints` is a projection. A value that is not in the log does not survive a
rebuild, so it would have to be a new event field on every report, and older
reports would need a backfill. A derived value has none of that.

**An HMAC under a deployment key.** This was built first and taken out. The key
protects nothing. Everybody who holds an id is told its handle anyway, and what
stops the reverse search is the id's randomness. If ids were guessable, a guess
could be sent straight to the read path and no key on the handle would help. The
cost was real: another secret to rotate, shared by three processes, and if they
ever disagreed every tracking page would stop updating with nothing logged.

**Drop `entity_id` from complaint envelopes.** Rejected: a tracking page could
not tell its own report's event from anyone's, so §E14.3 would become "refetch on
every event in the city", and the figure could not be scoped at all.

**Coarsen or withhold the coordinates and stop there.** Rejected as the fix,
kept as part of it. The id would still open the status, the ledger, the cluster
and the work order of every report in the city.

**Require a sign-in to read a report.** Operator sign-in exists (ADR-0079,
ADR-0082). Citizens have none, and §E17 is a product a person can use without an
account. Rejected for this read. It remains the right answer for a staff read
that needs more than this one gives.

**Authenticate the stream.** Rejected for the same reason: the film and the
tracking page are read by people with no account.

## Consequences

- **A handle is a pseudonym, not anonymity.** It is stable, so a listener can
  still follow one unnamed report from filing to closure and correlate it by time
  with a coarse cluster centroid. That is what ADR-0016, ADR-0045 and ADR-0081
  accepted, and it is unchanged. What is gone is the step from there to the
  report.
- **A webhook subscriber can no longer open a report** from an event about it.
  The bulk export already leaves complaint ids out, so this takes away no
  supported join. Nothing is deployed, so no subscriber has to migrate.
- **The v1 contract grows by one field in three bodies** and loses none
  (ADR-0022). `latitude` and `longitude` keep their type and lose precision.
- **An exact position now takes a sign-in and a grant.** A crew gets its job's
  incident centre from `GET /work-orders/mine`, which needs
  `work_orders:evidence` (ADR-0083). An incident of one report is centred on
  that report, so the centre is not published without that grant.
- `GET /complaints/{id}` still publishes `work_order_id`, as §26.2 lists it.
  `events/disclosure.py` said nothing on that path did, and is corrected.

## Revisit when

- **Citizens get an identity.** An authenticated submitter could be shown their
  own exact pin, which is a second shape and not a loosening of this one.
- **Cluster or work-order ids start opening something without a sign-in.** Their
  place on the openly named list rests on that not being so.
- **A staff surface needs a report's own exact point**, not its incident's
  centre. Give it a permissioned read.
