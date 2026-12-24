# ADR-0093 — An incident is as severe as its worst report, recorded on its own chain

- **Status:** Accepted
- **Date:** 2026-12-24
- **Owner:** PLT · PROD
- **Blueprint:** §9.1, §9.2, §12.5, §13, §14.3, §15.1

## Context

A report is scored; work is opened against an incident. The triage board shows
and sorts by `complaint_clusters.current_severity`, which §9.2 has declared
since the first schema. Nothing set it. The projection writer copied a
`current_severity` key out of the incident's projected state, and no projector
produced that key, because `severity_scored` is on the report's chain and an
incident's projector sees only its own.

So every card read "Not yet scored", and sorting by severity did nothing. In a
freshly seeded city 0 of 48 incidents had a value. The queue's tests passed
because their fixture writes the column by hand.

The blueprint asks for an "aggregated severity" when reports merge and does not
say how to aggregate.

## Decision

**Scoring a report also appends `cluster_severity_recorded` to its incident's
chain, in the same transaction.** The payload is the report's id, its score and
the rubric version. This is what `complaint_clustered` and
`complaint_closure_recorded` already do: when a fact concerns two entities, each
chain carries it, and no projector reads another entity's log.

**The incident's severity is the highest latest score among its current
members.** The reports describe one defect. A milder second report is a worse
photograph of it, not evidence that it is less dangerous, and an average would
let every duplicate push a severe job down the queue. How many people reported
it already counts, inside each score, through `cluster_count` and §12.5's
density rule. Adding it again here would count it twice.

**The event carries the report's score and not the combined figure.** Undoing a
merge (§14.3) takes that report's score away with it, which needs the scores
that remain. `dedup.merge.revert` also records the moved report's score on its
new incident, because the scoring stage will not run for it again.

**Incidents already scored are repaired by appending.** A sweep every five
minutes finds reports scored above their incident and records them. It is
idempotent per incident, report and score, so a rebuild reproduces the repair.
Incidents with no chain are skipped; only sandbox tenants have them.

## Consequences

- The board shows and sorts by severity, and a rebuild from the log gives the
  same value.
- After an upgrade a large backlog fills in at 500 scores per tick, worst first.
- One more event per scored report.
- The sweep detects an incident that is *less* severe than one of its reports.
  It cannot detect one that is too severe. Any future path that lowers a score
  must append to the incident itself, as the density re-score does.
- The event has no public shape, so it reaches the browser stream as a type with
  an empty payload (ADR-0016). A map pin created by the stream still arrives
  without a glaze. Publishing an incident's severity there is a separate
  decision.

## Alternatives considered

**Compute it in the queue query, as a maximum over the incident's reports.**
Less code and nothing to repair. It leaves `current_severity` declared and
always empty, which is the trap that caused this, and it cannot say what an
incident's severity was on a given date, which replaying the log can.

**Have the projection writer read the reports' rows.** The incident's row would
then depend on rows its own log does not explain, and on the order in which a
rebuild visits entities.

**Take the most recent score.** A severe job would drop when somebody reported
it again with a poor photograph.
