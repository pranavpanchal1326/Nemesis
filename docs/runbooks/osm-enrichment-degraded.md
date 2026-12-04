# Runbook — OSM enrichment degraded

**Alerts:** `NemesisOsmEnrichmentUnreachable`, `NemesisOsmCacheBacklogStalled`
**Severity:** warning
**Owning function:** DATA
**Blueprint:** §13.1 severity components, §24.2 degraded-mode behaviour

**Dependency:** osm

---

> Read this first: **nothing is broken that requires urgency, and nothing is
> queued or lost.** Two of §13.1's four severity components come from a local
> cache of OpenStreetMap features. When the cache cannot answer, both are
> recorded as absent, take the rubric's `missing_component_score`, and are named
> in `missing_components` on every `severity_scored` event. Scores keep being
> produced, work keeps being routed, SLAs keep running. What degrades is the
> *precision* of a severity number, and every affected score says so in its own
> payload. Resist the reflex to restart the pipeline — the pipeline is fine.

## Symptoms

- `nemesis_system_degradation_total{dependency="osm"}` rising, with a `reason`
  of `overpass_unreachable`, `tile_fetch_failed`, `tile_cold`, or
  `enrichment_disabled`. **The reason is the whole diagnosis** — see the table
  under "How to confirm".
- `nemesis_osm_enrichment_total{outcome="absent"}` rising for `road_class` and
  `poi_proximity`.
- `nemesis_severity_missing_components_total{component="road_class"}` rising.
- `nemesis_osm_tiles_awaiting_fetch` flat or climbing instead of draining.
- Log events `osm_enrichment_unavailable`, `osm_tile_fetch_failed`, or
  `osm_cache_stale`, each naming the `(z, x, y)` square.

## How to confirm

The reason label tells you which of four different situations you are in, and
three of them are not faults:

| `reason` | What it means | Act? |
|---|---|---|
| `tile_cold` | A complaint arrived in a square nobody has fetched. The request has been recorded; the warmer will pick it up. | **No** — this is the designed cold-start path and the normal state of a new deployment. |
| `enrichment_disabled` | `NEMESIS_OSM__ENABLED=false`. The warmer is off and the cache will never fill. | Only if that was not deliberate. |
| `overpass_unreachable` | The warmer could not reach, or was refused by, the Overpass endpoint. | **Yes.** |
| `tile_fetch_failed` | A square was attempted `max_fetch_attempts` times and abandoned. | **Yes.** |

Read the backlog and the failures straight out of the cache — this is the one
query worth running first:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -c "
  SELECT status, count(*), max(attempts) AS worst_attempts, max(left(last_error, 120)) AS sample_error
  FROM osm_tiles GROUP BY status ORDER BY status;"
```

Then confirm the endpoint itself, from inside the container that calls it rather
than from the host — the two are different questions and the second is the one
that fails:

```bash
docker compose exec -T worker-io python -c "import httpx,os;print(httpx.post(os.environ.get('NEMESIS_OSM__OVERPASS_URL','https://overpass-api.de/api/interpreter'),content=b'[out:json][timeout:10];node(0,0,0.001,0.001);out;',timeout=30).status_code)"
```

Confirm the warmer is actually scheduled. A stalled backlog with no failures is
almost always this:

```bash
docker compose exec -T beat celery -A nemesis.worker.celery_app inspect scheduled
```

## Immediate mitigation

1. **Decide whether to act at all.** If the reason is `tile_cold` and
   `nemesis_osm_tiles_awaiting_fetch` is falling, the system is working as
   designed and the cache is filling. Close the alert.

2. **If Overpass is rate-limiting you, stop asking.** The public instance is run
   by volunteers under a fair-use policy, and a backlog being hammered is the
   one failure mode here that harms somebody else:

   ```powershell
   docker compose stop beat
   ```

   Then either point the warmer at your own instance and restart it, or leave it
   stopped — the enrichment degrades cleanly and says so on every score.

3. **If you have your own Overpass instance**, switch to it. The variable is
   substitutable in compose precisely so this does not need a file edit:

   ```powershell
   $env:NEMESIS_OSM__OVERPASS_URL = "http://overpass.internal:12345/api/interpreter"; docker compose up -d
   ```

4. **Reset abandoned squares once the cause is fixed.** A `failed` tile is never
   retried automatically — that is deliberate, and `enrichment.cache.request_tile`
   will not resurrect one — so clearing them is this step and nothing else does
   it:

   ```bash
   docker compose exec -T postgres psql -U nemesis -d nemesis -c "
     UPDATE osm_tiles SET status = 'pending', attempts = 0, last_error = NULL
     WHERE status = 'failed';"
   ```

5. **Do not delete tile rows to force a refetch.** A deleted row loses the
   `last_error` that explains why that area is unmeasured, and the next complaint
   from the square simply re-requests it and fails identically with no history.
   Reset the status instead, as above.

## Root cause investigation

Ordered by likelihood:

1. **Overpass rate-limiting or queueing.** It signals overload with an HTTP 429
   *and* with a 200 carrying a `remark` field. The second is the one that costs a
   morning: the body parses perfectly and contains no elements, which is
   indistinguishable from an unmapped square. `enrichment.overpass.fetch_tile`
   treats a `remark` as a failure for exactly this reason, so `last_error` will
   quote it — read the column rather than guessing.
2. **No egress from the worker container.** The enrichment is the only outbound
   dependency besides Ollama and webhooks, so a network policy change shows up
   here first. The container-side `curl` above distinguishes this from an
   Overpass problem; the host can reach it while the container cannot.
3. **Beat is not running, or `nemesis.enrichment.tasks` is not in
   `TASK_MODULES`.** A beat entry naming a task whose module is not imported
   registers nothing and *says nothing*, which is why `test_phase12_wiring.py`
   asserts the pairing. Symptom: a growing backlog with zero failures and no
   `osm_tile_fetched` log lines at all.
4. **A square that genuinely cannot be fetched.** A tile spanning a data-sparse
   area is fine and comes back `ready` with zero features; a tile Overpass
   refuses repeatedly usually means a malformed bbox, which would be a bug in
   `enrichment.scales.tile_bounds` and is covered by its tests.
5. **`poi_amenities` misconfigured.** `build_query` refuses a value containing
   anything but letters, digits and underscores, so an operator typo raises
   before a request is made — it will appear as a sweep that fails every tile
   with a `ValueError`, not as an Overpass problem.

## Prevention

- The degraded path is *shipped behaviour*, not an error path: `road_class` and
  `poi_proximity` were absent on every score in this system until B-12.4 landed,
  and the tests that pin the cold-cache case
  (`tests/test_osm_enrichment.py`, `tests/test_severity_stage.py`) are what keep
  it honest rather than silently defaulting to a middle value.
- Run your own Overpass instance before any deployment that covers more than a
  neighbourhood. `docs/runbooks/README.md` lists this page under the
  dependencies section for that reason, and `.env.example` says it at the point
  where somebody is configuring it.
- Phase 25's fault-injection suite is where "we think the degraded path works"
  becomes "the degraded path is verified on every commit" — this dependency is a
  natural `toxiproxy` target, because the failure is a timeout against one HTTP
  endpoint.
