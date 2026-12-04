# Runbook index

A runbook is written for someone who is **tired, under pressure, and did not
build this component**. That reader shapes everything about the format: the
mitigation comes before the explanation, commands are copy-pasteable rather than
described, and every page says plainly whether the situation is urgent — because
"is this actually bad?" is the first question and the hardest one to answer from
a dashboard.

Several pages here open by telling you *not* to act quickly. That is deliberate.
§24.2 makes degrading a first-class behaviour, so a system taking a documented
fallback is working as designed, and the reflex to restart something is usually
wrong.

## How these are kept honest

`scripts/check_runbooks.py` runs in CI and fails the build when:

1. A `**Scenario:**` heading in Blueprint §27.3 has no page claiming it. The
   scenarios are parsed **from the blueprint**, not from a copied list, so a
   scenario added later fails immediately rather than being noticed never.
2. A declared `Dependency` the system can degrade against has no page.
3. A page is not linked from this index. An unlinked runbook will not be found
   under pressure, which is the same as not existing.
4. A page is missing a required section.

`scripts/check_observability.py` additionally fails when an alert's
`runbook_url` points at a file that does not exist. An alert whose runbook 404s
at 2am is worse than no alert.

This is the Phase 1a gate — *every §27.3 scenario has a runbook page* —
implemented rather than asserted, per the plan's own rule that every gate is a
test and not an opinion.

## Required sections

Every page carries these, in this order:

```markdown
## Symptoms
## How to confirm
## Immediate mitigation
## Root cause investigation
## Prevention
```

`## Prevention` is not filler. It is where a runbook records the phase and gate
that will make it obsolete — most pages here are bridges to an automated control
that lands later, and saying which one keeps them from ossifying into permanent
manual process.

## Index

### Blueprint §27.3 scenarios

The three the blueprint names explicitly. All three are exercised as automated
fault-injection tests in Phase 25.

| Page | Scenario | Severity |
|---|---|---|
| [ollama-unreachable.md](ollama-unreachable.md) | Ollama/LLM service unreachable | warning |
| [database-pool-exhausted.md](database-pool-exhausted.md) | Database connection pool exhausted | critical |
| [websocket-hub-disconnect.md](websocket-hub-disconnect.md) | WebSocket hub disconnects mid-demo | warning |

### Dependencies

| Page | Dependency | Severity |
|---|---|---|
| [dependency-down.md](dependency-down.md) | any — readiness failing | critical |
| [redis-unavailable.md](redis-unavailable.md) | `redis` — broker, results, flag store | critical |
| [osm-enrichment-degraded.md](osm-enrichment-degraded.md) | `osm` — the severity enrichment cache; a *precision* loss, never an outage | warning |

### Service level

| Page | Covers | Severity |
|---|---|---|
| [slo-latency-budget-breach.md](slo-latency-budget-breach.md) | §27.1 processing budgets | warning |
| [safety-path-degraded.md](safety-path-degraded.md) | §11.2 fail-safe latency | **critical** |
| [pipeline-stage-failures.md](pipeline-stage-failures.md) | A stage failing rather than degrading | warning |
| [outbox-relay-stalled.md](outbox-relay-stalled.md) | Realtime delivery stopped; nothing lost | warning |
| [http-error-rate.md](http-error-rate.md) | 5xx ratio | critical |
| [readiness-failing.md](readiness-failing.md) | 503 with healthy dependencies | warning |
| [system-degradation.md](system-degradation.md) | Catch-all for unclassified fallbacks | warning |

### Product health

| Page | Covers | Severity |
|---|---|---|
| [kpi-drift.md](kpi-drift.md) | §41 KPIs outside range | info |

### Event store (Phase 2)

The append-only log is the system of record, so both of these are about the
integrity of evidence rather than about availability.

| Page | Covers | Severity |
|---|---|---|
| [event-chain-integrity.md](event-chain-integrity.md) | A chain no longer recomputes, or the sweep that detects that has stopped | **critical** |
| [sla-escalation.md](sla-escalation.md) | A §27.2 deadline passed, or the sweep that watches deadlines fell behind | warning |
| [taxonomy-misconfiguration.md](taxonomy-misconfiguration.md) | A control-plane change made a tenant's complaints stop making sense | warning |
| [policy-rollback.md](policy-rollback.md) | A governed policy change made things worse; roll it back | warning |
| [policy-certification-blocked.md](policy-certification-blocked.md) | An activation was refused because the candidate has no passing certificate | info |
| [event-partition-maintenance.md](event-partition-maintenance.md) | Rows stranded in the DEFAULT partition; retention and archival | warning |

### Trust & safety (Phase 8)

Both pages open by saying that nothing is broken, and both mean it differently.
§22.1 failing closed is the system *refusing* rather than degrading, which looks
like an outage and is a control working. A review-queue backlog is neither — it
is the one place in §11 where inaction has a cost and no alarm rings on its own.

| Page | Covers | Severity |
|---|---|---|
| [media-redaction-unavailable.md](media-redaction-unavailable.md) | §22.1 face blur cannot run, so complaints with photographs halt | **critical** |
| [review-queue-backlog.md](review-queue-backlog.md) | The §11.4 queue is filling faster than it is worked | warning |

### Perception (Phase 9)

The third page in this family and the one that reads differently from the other
two, because the perception layer *degrades* where redaction *refuses*. Nothing
halts and nothing is lost; every report reaches a human with its evidence
intact, which is §24.2 working exactly as written. What makes it an incident
rather than a design note is volume — a human classifying every report by hand
is a queue that grows — and the second §11.2 safety pass, which is the one thing
that genuinely stops working while the models are down.

| Page | Covers | Severity |
|---|---|---|
| [perception-model-unavailable.md](perception-model-unavailable.md) | CLIP, e5 or Whisper will not load, so every report parks as `pending_classification` | high |

### Department workflow (Phase 14)

Neither page is an outage. The first is about *evidence* — the board and the log
disagreeing is the one failure that undermines the claim the whole system makes —
and the second is about *fairness*, which has no alarm and no deadline, and whose
whole procedure is "measure, then do not conclude". §6.5 is why: the contractor's
own view of their record and the appeal path ship in Phase 17, so nothing here
ends in a finding against a firm.

| Page | Covers | Severity |
|---|---|---|
| [work-order-projection-drift.md](work-order-projection-drift.md) | A work order's status and its event log disagree | **critical** |
| [assignment-concentration.md](assignment-concentration.md) | One contractor holds most of the work; thin market or pattern | info |

### The closure loop (Phase 15)

Neither page is an outage either, and the second one is the harder read: every
number on the dashboard is green while the only part of §21.2 that makes them
mean anything — somebody checking — has quietly stopped happening. §3.1 names
the mechanism, and a deployment that auto-confirms almost everything has
automated step two of it rather than fixed it. The first page's job is mostly
*triage*: a comparison that ran and failed is the control working and is not an
incident, and the page says so before anything else.

| Page | Covers | Severity |
|---|---|---|
| [closure-verification-unavailable.md](closure-verification-unavailable.md) | A before/after comparison cannot be *performed* — undecodable photograph, or an artefact §22.4 has purged | high |
| [closure-auto-confirmation.md](closure-auto-confirmation.md) | Closures are closing because nobody answered, not because anybody agreed | high |

### Public API & integrations (Phase 4)

§16.3 promises civil society and journalists a durable public interface, which
makes both of these pages about a *commitment* rather than about availability —
and both open by explaining why the reflex to act quickly is usually wrong.

| Page | Covers | Severity |
|---|---|---|
| [webhook-delivery-failing.md](webhook-delivery-failing.md) | A partner integration has gone quiet; nothing lost | warning |
| [public-api-abuse.md](public-api-abuse.md) | The §26.4 limiter is refusing requests | info |

### Procedures and the observability stack itself

| Page | Covers | Severity |
|---|---|---|
| [feature-flag-kill-switch.md](feature-flag-kill-switch.md) | Pulling and restoring an emergency handle | procedure |
| [credential-leak.md](credential-leak.md) | A secret reached somewhere it should not | critical |
| [compromised-operator-session.md](compromised-operator-session.md) | A session or an operator credential is in the wrong hands | critical |
| [alert-pipeline-heartbeat.md](alert-pipeline-heartbeat.md) | The alerting path itself stopped working | info |
| [scrape-target-down.md](scrape-target-down.md) | Prometheus cannot reach a target | critical |

## Writing a new page

1. Copy the section skeleton above.
2. If it covers a `Dependency` enum member, add `**Dependency:** <value>` on its
   own line. If it covers a §27.3 scenario, add `**Blueprint scenario:** <exact
   heading text>`. Both are parsed by the checker.
3. Link it from this index.
4. Point at least one alert's `runbook_url` at it — a runbook with no alert is a
   page nobody will ever be routed to.

## Related

- [Incident process](../incidents/README.md) — severity, roles, and the
  blameless post-mortem.
- [Secrets and rotation](../SECRETS.md)
- [Release policy](../RELEASE.md) — how to find out what changed, which is
  usually the second question in any incident.
