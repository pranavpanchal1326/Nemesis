# ADR-0070 — The OSM cache is shared across tenants and filled off the critical path

- **Status:** Accepted
- **Date:** 2026-12-03
- **Owner:** DATA · PLT
- **Blueprint:** §13.1, §24.2, §27.1

## Context

§13.1 weighs four severity components. Two of them — `road_class` and
`poi_proximity` — are properties of the street network, and this repository had
no street network. Both took the rubric's `missing_component_score` and were
named in `missing_components` on **every score ever written**, which was the
designed degraded path and also half of §13.1 unbuilt (B-12.4). Closing it
needed OpenStreetMap, and OSM forced two decisions that were not obvious.

**The first is where the data lives relative to a request.** The severity stage
runs inside the orchestrator's transaction, on the critical path of a citizen's
submission, with §27.1 budgeting the full pipeline at thirty seconds. Overpass —
OSM's read API — routinely takes tens of seconds for a cold query and answers a
busy period with an HTTP 429 *or* with a 200 carrying a `remark` field. A stage
that called it synchronously would hand a volunteer-run third party the ability
to hold a worker slot open, which is the argument `integrations.delivery` and
`ollama` already settled for themselves.

**The second is tenancy, and it cuts against this schema's strongest rule.**
Every domain table in this system carries a `tenant_id`; `db/models/__init__.py`
registers tenant scoping *from the schema* rather than from a list precisely so
nobody can add a table that is silently exempt. A per-tenant OSM cache is the
default-correct shape by that rule. It is also, on inspection, three copies of
the same tarmac: two municipalities whose wards overlap are asking Overpass the
same question and storing byte-identical rows, and the thing being multiplied is
not storage but *outbound request volume against a service with a published
fair-use policy*.

## Decision

**The cache is three tenant-free tables, read-only from the pipeline, and filled
by a Beat sweep.**

- `osm_tiles`, `osm_roads`, `osm_pois` carry **no `tenant_id`**. They hold public
  geography: a `highway` tag and an `amenity` point, with no tenant-specific
  value stored, derived or inferable. A tile row records that somebody asked
  about a 2.4 km square, which is not a fact about a complaint.
- The pipeline path (`enrichment.cache`, `enrichment.osm`) performs **three
  indexed reads and one upsert, and cannot make an outbound request** — there is
  no HTTP client in its import graph.
- A square nobody has fetched produces **both components absent, with a reason**,
  and records a request. `enrichment.warm` fetches it on the next tick and the
  area is measured from then on. That is the cold-start fallback the ship line
  asks for by name, and it is the state of every new deployment.
- **Scoring inputs are constants, not settings.** The road-class scale, the 50 m
  road radius and the 200 m POI radius live in `enrichment.scales`.
  `OsmSettings` holds only where to fetch from, how long to wait, how big a
  square is, and when to stop retrying.

Checkable specifics:

- `nemesis/enrichment` is in **both** `check_domain_literals.py` and
  `check_tenant_scoping.py`'s package tuples. The second is there precisely to
  make the no-`tenant_id` claim *checked*: if any model the package reads ever
  gains a tenant column, its unscoped reads start failing CI instead of becoming
  a cross-tenant leak.
- `Dependency.OSM` is a declared member, so `check_runbooks.py` requires a
  recovery page and `check_observability.py` requires every alert selecting it to
  resolve to one.
- A refresh **replaces** a square's features rather than merging them, because
  OSM edits delete things and a merged cache drifts one way towards "more things
  nearby than there are" — which for `poi_proximity` means scores that only ever
  rise.

## Alternatives considered

**A per-tenant cache, keeping the schema rule unbroken.** Rejected on the
request volume, not the storage. Ten tenants in one metropolitan area would make
ten identical Overpass queries per square, which is the behaviour the one-square
per-tick default exists to avoid. The schema rule exists to stop a *leak*, and
there is nothing here to leak; writing the argument down and putting the package
under the static check is the honest way to take the exception.

**A synchronous Overpass call in the severity stage, with a short timeout.**
Rejected. A five-second timeout against an API that answers in tens of seconds
is a component that is absent most of the time *and* costs five seconds of a
citizen's submission to find out. It also makes a third party's load shedding
into our latency, which §27.1 budgets and §24.2 requires us to degrade against
rather than absorb.

**A pre-loaded regional extract (a `.osm.pbf` import at provision time).** The
better answer at scale and explicitly not rejected forever — it is in "revisit
when". Rejected *now* because it needs an extract pipeline, a ~100 MB artefact
per region in the build or the volume, and `osmium`/`imposm` in an image that
currently has neither. The tile cache needs none of that and degrades honestly
in the meantime, which is the trade this phase could actually land.

**Road-class ranking as a Phase 6 policy document.** Rejected. §13.1's *weights*
are already a tenant-editable document, which is where a tenant who thinks
service lanes matter more should express it. The ranking of OSM's own global tag
vocabulary is not a tenant's domain data, and making it governed would let a
tenant approve a rubric whose mapping disagreed with the one the cache was
fetched under — with no way to tell the two apart in a recorded breakdown.

**Defaulting an unrecognised `highway` tag to mid-scale.** Rejected, and it is
the same decision `severity.measure` was built around: a defaulted 5.0 and a
measured 5.0 are the same float. An unranked tag is an absent component naming
the tag, which is visible in `missing_components` and findable in a log.

## Consequences

**Easy.** A tenant onboarded in an already-mapped city is measured immediately,
because the cache is shared. Adding a `highway` value to the scale is a two-line
change with a log line already pointing at it. Switching to a self-hosted
Overpass is one environment variable, substitutable in compose. The whole
degraded path is reachable in tests without a network, because the fetcher is
injectable.

**Hard.** The cache fills slowly by design — one square per five-minute tick —
so a new region scores on two components for a while, and that window is visible
to citizens as a lower-precision severity. `NEMESIS_OSM__OVERPASS_URL` now has a
working default that is the *wrong* value for any real deployment, which is why
it is classified `POLICY` in the deployment contract and says so in
`.env.example`: nothing fails, it just quietly rate-limits a community service.

**Committed to.** One more outbound dependency, with a runbook, two alerts and a
`Dependency` member. A narrowed `poi_amenities` takes effect on *fetch*
immediately and on *scoring* only as tiles expire, because the queries read what
was cached rather than filtering on today's configuration — the alternative would
make a score depend on an environment variable.

## Revisit when

- A deployment covers a whole metropolitan area and the warmer cannot keep up
  with the backlog, or `NemesisOsmCacheBacklogStalled` fires for capacity rather
  than for a fault. The answer then is the regional extract rejected above, and
  this ADR's tile grid becomes the query layer over it rather than a cache.
- A tenant disputes the road-class ranking itself rather than its weight. That is
  a policy document and a migration, not an edit to `enrichment.scales`.
- Phase 11's feedback loop produces resolution-outcome labels. At that point
  `road_class` and `poi_proximity` can be *fitted* rather than ranked by
  judgement, and so can `visual_damage`, which is still a proxy.
