# NEMESIS — Engineering Handover

**Audience:** the engineer picking up backend work on this repository.
**Status date:** 2026-12-09 · **Commit:** `9f61081` (Phase 15 merged, PR #25) · **Branch:** `main`

This document is the entry point. Read it once, end to end, before writing any
code. It will take twenty minutes and will save you a week — this codebase has
strong opinions that are not obvious from the file tree, and most of them exist
because somebody already made the mistake they prevent.

---

## 1. Ownership split

| Track | Owner | Scope |
|---|---|---|
| **E · Experience** (Phases 18–22) | **Project owner** | Next.js app shell, design system, i18n, Three.js geospatial engine, shader scenes, temporal replay, PWA/offline. **Not covered by this handover** — see [`NEMESIS-Frontend-Blueprint.md`](../NEMESIS-Frontend-Blueprint.md) for direction and [`FRONTEND-EXECUTION-PLAN.md`](FRONTEND-EXECUTION-PLAN.md) for sequence. |
| **Everything else** | **Adi** | Platform, control plane, intelligence, accountability, analytics, security, commercial, release. This document and [BACKLOG.md](BACKLOG.md) are yours. |

Where a backend phase has a UI counterpart, the backend contract (API, events,
policy) is still backend scope. Phase 14 "Department workflow" is the worked
example and is now done on the backend side: the work orders, the state machine
and the assignment rules exist and are gated; the kanban that renders them does
not, and **nothing subscribes to the five events it would render**, so the board
moves on a reload rather than on an envelope (§6).

Phase 15 cuts both ways on that split. Four of its five events light up
surfaces Track E had already built against the contract — `<EvidenceTrail>` and
the clay scene have carried §E27 rows for them since M5 — so this is the first
phase whose events arrive somewhere. **But the citizen's own side has no screen
at all**: nothing in the frontend calls `/closures/*`, so the confirmation
prompt, the in-app inbox and the streak are HTTP and nothing else, and the only
way a citizen can confirm a repair today is a request with a device header. And
one surface that *does* react renders the distinction wrongly — see §6.

---

## 2. Where you are

Twenty phases of thirty-one are complete. Fifteen are gated outright, five
(Track E) shipped through the frontend phase plan with two clauses openly
carried, and one (1b) is deferred on the deploy-target decision, which ADR-0080
now proposes. Ten have not started: 11, 16, 17 and 23–29.

**`main`'s CI was red on 2026-12-09 and is green again.** Seven jobs failed on
`9f61081`. The largest cause was not the code: CI resolved `pyproject.toml`'s
floors fresh on every run, picked up SQLAlchemy 2.1, and its `Result.tuples()`
deprecation failed 107 tests and the type check under warnings-as-errors. PR #27
installs hash-pinned locks and stops `uv run` re-resolving them; PRs #30 and #31
dealt with the Lighthouse budgets and the CVEs. Every job passed on `5cca7c7`
(2026-12-23). What comes next is in [`DELIVERY-PLAN.md`](DELIVERY-PLAN.md).

**Phase 12 closed on 2026-12-03.** It had carried ⚠️ for a month with its gate
passing 4/4, because a gate is four clauses and not a ship list: two of §13.1's
four severity components were unmeasurable. B-12.4 landed the OSM enrichment and
`gate_phase12.py` now verifies that ship line by node id, so the ✅ is executed
rather than asserted.

| # | Phase | State |
|---|---|---|
| 0 | Foundation & guardrails | ✅ gated |
| 1a | Engineering operating system | ✅ gated |
| 1b | Cloud environments & promotion | ⛔ deferred — trigger: a deploy target is chosen |
| 2 | Event store, schema registry, tenancy | ✅ gated |
| 3 | Ingestion, orchestration, realtime | ✅ gated |
| 4 | Public API, versioning, integrations | ✅ gated |
| 5 | Tenant, taxonomy, organisation | ✅ gated |
| 6 | Policy & rules engine | ✅ gated |
| 7 | Simulation & backtesting | ✅ gated |
| 8 | Trust & safety spine | ✅ gated |
| 9 | Perception & model registry | ✅ gated 32/32 |
| **10** | **Deduplication & clustering** | ✅ gate met on the second pass — read §6 before changing a radius |
| 11 | ML platform: labelling, drift, feedback | ❌ not started — **blocked**, see §7 G1 |
| **12** | **Severity, routing & SLA** | ✅ **gated 4/4** (`nem gate-phase12`) + the B-12.4 ship line — read §6 before changing a scale |
| **13** | **Identity, authorization & org modelling** | ✅ **gated 4/4** (`nem gate-phase13`), two carries — see §6 |
| **14** | **Department workflow & work orders** | ✅ **gated 3/3** (`nem gate-phase14`), two carries — see §6 |
| **15** | **Closure loop & evidence verification** | ✅ **gated** (`nem gate-phase15`) — two clauses outright, the third for every surface that exists; three carries — see §6 |
| **16** | **Investigation Agent** | 🟡 **first slice** (`nem gate-phase16`): unclear duplicates only. The real model scored 7 of 16, too poor to advise anyone, and takes 174 s from cold, so it is **off by default** — see `docs/reports/phase-16-gate.md` |
| 17 | Contractor transparency | ❌ not started |
| 18–22 | Experience | ✅ shipped via `docs/FRONTEND-PHASE-PLAN.md`; **A15/A16 carried** — **project owner's** |
| 23–29 | Analytics, experimentation, trust, commercial, release | ❌ not started |

**Phase 13 is the one that changes what you can build next.** It was the
longest-lead blocker in this repository: Track D (14–17), Phase 25, Phase 26 and
Phase 27 all sat behind it, and the only credentials the system had were a
per-consumer API key and one shared control-plane secret that identified nobody.
Start by reading `backend/nemesis/identity/__init__.py`, which is a reading order
rather than a module, then ADR-0063 to ADR-0067.

**Phase 15 is now closed, and it is the one the product exists for (§3.1).** A
repair is admitted by a structural comparison of two photographs that the server
performs and the citizen can re-run; a resubmitted photograph is refused by its
own guard with its own reason; and a closure nobody answered stays
distinguishable from one a citizen agreed to, everywhere either is read. Start
at `backend/nemesis/closure/__init__.py`, which is a reading order rather than a
module, then ADR-0076 to ADR-0078.

The next phases by dependency are the rest of **16** (the Investigation Agent) and **17**
(contractor transparency). 17 is the one with a debt waiting for it: Phase 15's
third gate clause names a contractor's computed rating as a surface where the
auto-confirmed case must stay distinguishable, and nothing computes a rating
yet. The input is on the work order and the gate asserts no closure writes
`contractors.computed_rating` — so the clause is Phase 17's to close, with the
appeal path §17 requires in the same phase.

### Health at this commit

| Metric | Value |
|---|---|
| Tests | **1979 passed**, 2 skipped (1981 collected) |
| Coverage | **87.00%** against an 85% floor |
| `ruff` / `ruff format` / `mypy --strict` | clean, 243 source modules |
| CI checkers (14) | all clean — **on Python 3.12**; see the note below |
| Migrations | 14, up/down reversible, `alembic check` clean |
| ADRs | 78 |
| Runbooks | 34 |
| Registered event schemas | 47 across 43 types, every one accounted for by `check_surface_traceability.py` |
| Declared permissions | 33, every one of 121 routes declaring its posture |
| Backend source | ~68k LOC across 28 packages |

**The host-side checkers need Python 3.12 and now say so.** They are
stdlib-only and parse the backend with `ast`, which can only read syntax the
*running* interpreter understands — and the backend uses PEP 695
(`type JSONValue = ...`, `class Resolved[BodyT: PolicyBody]`). On 3.11 each one
did something different with a file it could not parse, and the worst was
`check_env_parity.py` reporting that four modules carry a hard-coded
`NEMESIS_JWT_SECRET` default. They do not: failing closed is the right rule for
a secret scanner and it produced a completely wrong conclusion. All nine
AST checks now call `scripts/_interpreter.require()` first, so a wrong
interpreter is one diagnosis instead of four plausible findings. The api
container is not a workaround — it mounts `./backend`, so the root `scripts/`
is not in it.

**Reproduce all of it with one command:** `nem check`.

---

## 3. What the system does today

A citizen submits a report. It is accepted synchronously, then processed by an
event-sourced pipeline of stages, each of which appends events rather than
mutating rows.

```
ingest → safety_check → trust_verification → classification → dedup → severity_scoring → routing
                                                                          └→ agent_investigation (unclear duplicates, beside the pipeline)
   ✅         ✅                ✅                  ✅            ✅            ✅               ✅
```

Working end to end today:

- **Submission** with media quarantine, idempotency keys, and a transactional outbox.
- **Deterministic safety fail-safe** (§11.2). Runs on its own queue served by a container that has never imported torch, so a saturated ML queue cannot delay a gas-leak report. A trigger halts the pipeline entirely.
- **Trust verification** — EXIF cross-check, perceptual hashing, coordinated-abuse detection, and §22.1 face redaction that *fails closed*.
- **Perception** — CLIP zero-shot against tenant taxonomy prompt sets, multilingual-e5 text embeddings, faster-whisper transcription, a model registry with a single-flight load guard and memory ceiling, and confidence calibration per category and per modality. The `municipality` template ships the fitted text curves; photographs stay on the document defaults until **G1** closes (ADR-0084). Change a text prompt, the corpus or a curve and you owe a `nem f1`: it fails on `FIT DRIFT`, and `nem check` fails until the report matches.
- **Deduplication** — PostGIS candidate elimination then exact vector comparison, per-category policy bands, merge reversibility by compensating event.
- **Severity scoring** — §13.1's rubric evaluated against four measured components, with a breakdown that reproduces its own score from the log alone and no rubric, and §12.5's cluster-density rule as an explicitly-labelled threshold rule. Two of the components come from a local OSM cache (road class, proximity to schools and hospitals) filled by a background sweep; an uncached area scores on two components and says so.
- **Routing & SLA** — a scored incident opens one live work order against its *cluster*, routed by an approved ruleset to a real department, with a calendar- and season-aware deadline, a working-time early warning, and a minute-by-minute escalation sweep.
- **Control plane** — tenants, taxonomy, organisation hierarchy, calendars, translations. A solutions engineer can onboard a new vertical without opening an editor.
- **Policy engine** — severity rubrics, dedup bands, SLA matrices, safety rulesets, routing rules and rate cards as versioned, effective-dated, approvable documents evaluated by an AST interpreter (never `eval`).
- **Simulation & backtesting** — replay the log against a proposed policy before it goes live; shadow mode is read-only by construction.
- **Public API** — versioned, k-anonymous, with webhooks, API keys, rate limiting, and a locked OpenAPI contract.
- **Identity & authorization** — sessions with refresh rotation and reuse detection, local passwords (stdlib scrypt) *or* per-tenant OIDC, roles composed from a code-declared permission vocabulary and granted on a department, zone, taxonomy node, contractor or the holder themself, time-boxed delegation, and audited support impersonation that the impersonated tenant can see and end. Default-deny through one decision point, with a decision log.
- **Department workflow** — a role-scoped triage queue whose scope reaches the `COUNT(*)` and not just the page, a state machine in which every move is an event and no status is directly editable, assignment to staff or a ranked contractor with the rank recorded as the server computed it, rate-card budgeting in exact decimal with the card's stamp attached, milestone evidence that refuses an unredacted hash, a labelled **simulated** fund release, bulk operations with per-row partial success, saved views, and a contractor-distribution report read from the event log so reassignments are included.
- **Closure & evidence verification** — a before/after comparison the server performs and the citizen can re-run, using a first-party regional SSIM that reads the *lowest-scoring region* of the frame rather than its mean (a filled pothole is ~5% of a photograph and the mean drowns it), with the perceptual hash kept as a near-duplicate veto so the before photograph cannot be resubmitted as the after. `close` is gated on a passing comparison in the state machine, each report in a cluster records its resolution on *its own* chain, and a §21.2 confirmation window asks the reporting device — the only citizen identity this product holds — to confirm or dispute, with a dispute reopening the job and silence closing it as **unconfirmed** and never as agreement. The notification chain runs on a worker that cannot block a closure and ends at a row that was always there.
- **Observability** — OpenTelemetry traces, Prometheus metrics for the §41 KPI set, Grafana dashboards, Alertmanager rules, and a runbook per failure scenario.

- **Investigation Agent (first slice)** — when dedup cannot decide, the review item is raised at once and an agent then looks into it: earlier reports nearby, then the cached map. It leaves the reviewer a suggestion with reasons and never acts. Every step is an event, a run replays from the log alone, and Ollama being down is recorded and costs the reviewer nothing. Start at `backend/nemesis/agent/__init__.py`, then ADR-0087 and ADR-0088.

**Not built yet:** the rest of the Investigation Agent,
contractor transparency, the ML platform, analytics, DPDP compliance, and
billing. The frontend exists (Track E, phases 18–22) and
is the project owner's; its console still authenticates with ADR-0062's shared
passphrase rather than a Phase 13 operator session, which ADR-0066 schedules.

---

## 4. The nine rules

These are not style preferences. Every one is enforced by a test, a CI check, or
a gate, and violating one will fail your build.

1. **State changes and events land in one transaction.** No row mutates without an event explaining it. `projections/writer.py` is the only module that writes current-state tables — with exactly one documented exception (`perception/embeddings.py`, for the two vector columns), guarded by an AST walk in `tests/test_perception_embeddings.py`.

2. **Event schemas are immutable once locked.** `events/schema_lock.json` fingerprints every payload. Changing a released schema fails CI; register `v2` with an upcaster instead. After adding an event: `python -m nemesis.events.schema_fingerprint --write`.

3. **Every query is tenant-scoped, visibly.** `scripts/check_tenant_scoping.py` reads the AST at each `select()` call site. A tenant predicate hidden behind a variable is one it cannot see, and it will fail you — this happened during Phase 10 and the fix is to write the predicate inline in `.where()`.

4. **Configuration over code.** Anything a customer could plausibly want different is tenant data — versioned, effective-dated, auditable. `scripts/check_domain_literals.py` fails the build on a category, role, ward, or language tag hardcoded in a domain package. **Add your new package to `DOMAIN_PACKAGES` in both checkers on its first commit.**

5. **Deterministic ≠ hardcoded.** The safety fail-safe is a governed, hot-reloadable ruleset that still executes as a hard rule, in document order, first match wins, no regular expressions.

6. **Every external call degrades on the record.** Timeout, retry budget, fallback, and a `pipeline_stage_degraded` or `system_degradation` event. `StageOutcome.DEGRADED` is deliberately distinct from `FAILED`: correct degradation must not inflate the failure ratio that pages a human.

7. **Prove, don't log.** Every phase has a machine-checkable exit gate. A gate is never waived to make progress look faster — a skipped gate is technical debt with a false receipt.

8. **The honest number ships either way.** Phase 9 published four categories below its F1 floor. Phase 10 published a failing gate, then closed it only after building a held-out split to measure the fix on. Do the same. Tuning a threshold against the only corpus you have produces a number about the tuning, not about the system.

9. **Every non-obvious decision gets an ADR.** `docs/adr/`. Check the highest existing number before you claim one — Phase 10 collided with Phase 9 by not doing this.

---

## 5. Working here

### Setup

```bash
docker compose up -d
```

Then verify:

```bash
nem check
```

`nem` is a zero-install task runner (`./nem` on POSIX, `nem.cmd` on Windows). Run
`nem help` for the full list. The ones you will use constantly:

| Command | What it does |
|---|---|
| `nem up` / `nem down` | Start / stop the stack |
| `nem check` | Every quality gate CI runs — lint, format, types, tests, coverage, CI checkers |
| `nem test -- -k pattern` | Run a subset of the suite |
| `nem types` | `mypy --strict` |
| `nem migrate` / `nem makemigration` / `nem rollback` | Alembic |
| `nem doctor` | Diagnose a broken stack |
| `nem obs` / `nem obs-verify` | Observability profile, and prove a metric reaches Grafana |
| `nem gate-phase<N>` | Run a phase's exit gate against the live stack |
| `nem gate-phase18-locale` | A2: add a locale over HTTP and see it in the rendered UI. Needs the frontend running as well as the stack, and `NEMESIS_TENANT_ID` |
| `nem f1` | Reproduce the Phase 9 perception report |
| `nem dedup-eval` | Reproduce the Phase 10 dedup report |
| `nem gate-phase12` | Drill the Phase 12 gate (severity, routing, SLA sweep) |

### A trap that will cost you an afternoon

Running `pytest` inside the container **without** `NEMESIS_TEST_ADMIN_DSN` silently
skips ~400 database tests and exits 0. The container's `localhost` is not
Postgres. Always go through `nem test`, which injects it. If you see a suspiciously
fast green run, this is why.

### Two more, on the frontend side

**The console reads and cannot write without `NEMESIS_CONTROL_PLANE_TOKEN`.**
Every control-plane write the console makes — a review decision, a policy
activation, a tenant provisioning, a publication change — carries
`X-Control-Plane-Token`, and the BFF reads it from the environment. Leave it out
of `frontend/.env.local` and every screen renders, every list loads, and the
first decision comes back with the backend's *"Supply the X-Control-Plane-Token
header"* — a refusal that looks like a permissions bug and is a missing variable.
`frontend/.env.example` carries it; copy the whole file rather than the three
lines somebody quoted in a message.

**`nem seed-demo` on an existing tenant needs `--tenant-id`.** No control-plane
endpoint maps a slug to an id, and no *public* response publishes one — the
`tenant` field on the public index is the slug and always was. The script says so
and tells you where to find the id; it used to read that field as an id instead,
which turned a re-run into sixteen 400s that read like a broken control plane.

### Tests that need the app's own engine

`execute_stage` opens its own transaction through `session_scope()`, which
resolves its engine from process-global settings. A test that drives a pipeline
stage must request the `bound_session` fixture or it will silently exercise the
*application* database and then assert against the throwaway one. The symptom is
`complaint … has no events`, which sends you looking at the event store instead
of the fixture.

---

## 6. Phase 10's gate, and the split it rests on — read before touching dedup

Phase 10's gate passed on its **second** pass. The first one failed the
zero-false-merge clause and shipped the failing number, which is the behaviour
rule 8 below asks for; what closed it is worth understanding before you change
anything in `nemesis/dedup/`.

| Clause | Result |
|---|---|
| Measured precision/recall on a labelled fixture set | ✅ precision **1.000**, recall **0.765** on the **held-out half**, reproducible |
| **Zero false-positive merges** | ✅ **0**, on both halves |
| Stage 1 eliminates ≥90% before embedding comparison, by query plan | ✅ 98%, `EXPLAIN` names the GiST index |
| Decision latency within §27.1 | ✅ p95 ~13 ms against 10 s |

**No threshold was moved, and you must not move one either.** The first pass's
diagnosis still stands: the true-duplicate and false-merge confidence
distributions interleave completely (highest true 0.8781, lowest false 0.8661),
so no `merge_threshold` separates them, because `multilingual-e5` compresses
same-domain civic complaints into a 0.82–0.88 band in which "the same pothole"
and "another pothole on this street" are closer than the noise.

What closed the gate is **geometry**. `DedupBand` has been per-category since
Phase 6 and `policy/baselines.py` gave every category the same 50 m; five compact
defects now carry a fitted radius (`exposed_cable` 16 m, `streetlight_out` 18 m,
`garbage_pile` 19 m, `open_manhole` 19.5 m, `pothole` 20 m). Four categories are
deliberately **not** fitted and keep the default, because the evidence does not
support tightening them.

**Three things about this that will bite you if you do not know them.**

1. **The published number is the held-out half, and the gate checks that.** The
   radii were fitted against this corpus, so `nem gate-phase10` asserts
   `measured_on == "holdout"`, that the shipped radii equal what the calibration
   half fits, and that the calibration half is also clean. A number from the
   fitted half would be the gate grading its own homework.
2. **The radii are re-derived on every `nem dedup-eval` and compared to what
   ships.** Edit `dedup/corpora/municipality-dedup-v2.json` and the fit moves; if
   you do not update the `dedup_thresholds` document in
   `control_plane/templates/municipality.json` to match, the gate fails on drift.
   This exists because every number would keep reproducing perfectly while the
   report's "fitted on the calibration half" sentence became false.
3. **Do not hard-code a radius in a dedup test.** Two tests were standing on the
   50 m default. One broke outright; the other — the blind-encoder test whose
   whole purpose is proving the harness can *see* a false merge — went **vacuous**,
   because geography alone began separating the corpus's near-pairs and a blind
   encoder stopped producing any merge to detect. Read the radius from the
   resolved band, as `test_dedup_stage._pothole_radius_meters` now does, or build
   your own fixture geometry, as `tests/dedup_fixtures.two_incident_corpus` does.

The split unit is a **group**, not an incident, and **ADR-0068** records why —
splitting by incident tears a near-pair apart and leaves the hard case on neither
side, which makes the published number *better* and meaningless. `MIN_STRATUM_GROUPS`
is enforced at load, so adding one interesting pair means adding two.

**Where the radii live, and why it is not the baseline.** They are a
`dedup_thresholds` document on the **municipality template** (**ADR-0069**). The
platform baseline is seeded to every template and most have no `pothole`, so
`policy.service._validate_references` refuses a category it cannot resolve —
which is how this was found, by breaking campus and industrial-park provisioning.
A template may now carry `policies`, validated at template load and seeded
through the same draft → submit → approve → activate lifecycle as a baseline.
Consequently `nem dedup-eval` provisions a real municipality tenant and rolls the
transaction back: a bare tenant would resolve the category-free 50 m default and
publish a number about a configuration no customer is given.

**If you add another path that seeds baselines, it must apply template documents
too.** There are two today — provisioning, and `POST /policies/seed-baselines` for
tenants predating Phase 6 — and the second had to be fixed as part of this move.
A path that seeds only the baseline hands a legacy municipality tenant the 50 m
default while newer tenants get measured radii: nothing fails, and two tenants
dedup differently with no way to say why.

**Still open:** the image modality is unmeasured (**G1** / **B-10.1**) — it is no
longer what blocks this gate, but it is the only signal that separates two
different defects *inside* the radius. Full table and every limitation in
[`reports/dedup-precision-recall.md`](reports/dedup-precision-recall.md).

### Phase 12's scoring spine — read before adding a rubric component

All four gate clauses are met and so is the ship line. The severity rubric
Phases 6 and 7 govern is now actually *evaluated*: `nemesis/severity/` holds
`measure` (what can be measured), `score` (the rubric composed with §12.5's
rule), `stage` (the pipeline provider) and `rescore` (§12.5's trigger as a Beat
sweep). Two of the four components come from `nemesis/enrichment/`, whose
`__init__.py` is a reading order rather than a module — start there, then
ADR-0070. Before any of this, the declared `severity_scoring` stage had no
provider and its degradation path is `HALTED_FOR_REVIEW`, so every report in
every earlier build halted before routing.

**Five things that will bite you.**

1. **The breakdown must reproduce the score, and `reproduce` may not read
   anything else.** Gate clause 1 is that a scored complaint recomputes from its
   logged breakdown *alone* — no rubric, no settings, no database. If you add a
   term to the formula, it goes in the event payload, the `severity_breakdown`
   projection and the public `SeverityBreakdown` response, or the clause breaks
   silently for every complaint that hits the new term.
2. **`severity_scored` is at v2 and v1 must not be touched.** v1 could not keep
   clause 1: it recorded `components` and `weights` only, so a category with a
   floor or multiplier logged a table that did not add up. v2 adds the three
   adjustments plus `missing_components` and `reason`. Editing a released
   schema — **including its docstring**, because the fingerprint covers
   `model_json_schema()` and a docstring is its `description` — fails CI. That
   happened during this work.
3. **`road_class` and `poi_proximity` come from the OSM cache, and they are
   absent until it reaches the square.** `nemesis/enrichment/` is the package,
   ADR-0070 is the reasoning. A report in an unfetched square scores on two of
   four components and names the other two in `missing_components` — that is the
   cold-start path, not a fault, and it is the state of every new deployment
   until the warmer catches up. If you need a whole city warm, point
   `NEMESIS_OSM__OVERPASS_URL` at your own Overpass instance and raise
   `warm_batch_size`; the default is one square per five-minute tick because the
   public instance is run by volunteers.
4. **Nothing that decides a score may be configurable.** The road-class scale,
   the 50 m road radius and the 200 m POI radius are constants in
   `enrichment/scales.py`, and `_CLUSTER_COUNT_CAP` is a model default rather
   than a live settings read. A scoring input taken from the environment makes
   the same complaint score differently on two workers while the recorded
   `policy_version` explains neither number. `OsmSettings` holds endpoint,
   timeouts, tile size and retry budget — nothing else.
5. **`visual_damage` is still a proxy.** It reads classification confidence,
   which measures *what* the defect is rather than *how bad* it is. §13.2
   authorises that framing and it is still an approximation; closing it needs
   severity-labelled photographs, which is Phase 11's corpus work.

**Routing is shipped as well (§15.2, `nemesis/routing/`).** Two things to know
before touching it. *One*, a work order belongs to a **cluster**, not a complaint,
and the "one live job per incident" rule lives in `work_orders.py` as a predicate
over status — not as a unique index, because a reversal, a reopen and a re-done
repair are all legitimately a second job for one incident. *Two*, four of the five
outcomes create nothing and three of those look identical from a queue, so if work
is not arriving, read `nemesis_routing_decisions_total` by `outcome` before
reading anything else.

**The SLA half is shipped (§27.2, `nemesis/sla/`), and three things about it
will bite you.** *One*, the budgets are **working** hours, not wall-clock hours:
a 48-hour resolution budget on a five-day calendar can be most of a week, and
that is the matrix behaving as approved. *Two*, the clock starts at the
incident's **first report**, not when the work order opened — so a deadline that
looks unreasonably tight usually belongs to an incident reported days before
routing got to it, and the question is why routing took that long. *Three*,
`sla_escalate_at` is a *third* calendar walk and not an interpolation, because
`escalate_at_fraction` is a fraction of working time; if you ever find yourself
computing it from the start and the deadline, that is the bug.

Never `UPDATE work_orders SET sla_deadline` — the projection is derived, the edit
is overwritten on the next replay, and in the meantime the integrity sweep
reports it as a tamper. A deadline that should move gets a new `sla_assigned`.
Full triage in [`runbooks/sla-escalation.md`](runbooks/sla-escalation.md).

**§12.5's re-score is a sweep, not a stage re-run (`severity/rescore.py`).** The
orchestrator keys stage idempotency on `pipeline:{stage}:{complaint_id}`, so a
complaint is scored once by the stage; the density escalation for a cluster that
turns dense later comes from a Beat sweep with its own key, and it fires **once
per complaint, ever**. If you add another background writer, note that
`tenancy.guard` enforces scoping at runtime as well as statically: a
`# tenant-scope-exempt:` comment satisfies the CI check and the runtime guard
still needs `.execution_options(nemesis_tenant_scope_exempt=True)`. Both sweeps
were written with only the comment first, and both raised on their first
execution.

**An incident's severity comes from its own chain (ADR-0093).** Scoring appends
`severity_scored` to the report and `cluster_severity_recorded` to its incident,
in one transaction, and the incident takes the highest score among its current
members. If you add another path that changes a report's score or moves a report
between incidents, it must append the second event too, or the board will show
the old severity. `nemesis.severity.reconcile_incidents` repairs a missing score
every five minutes, but it cannot see a score that should have gone *down*.

**Nothing is open in Phase 12.** One obligation is carried out of it and is
*not* a backend item: OSM data is ODbL, so any public surface that displays a
severity is showing something partly derived from OSM and owes an
"© OpenStreetMap contributors" credit. That is a Phase 18 string and a Phase 19
map-attribution concern — no backend response carries OSM geometry — and it is
written down in `BACKLOG.md` because an obligation nobody records is one nobody
meets.

### Phase 13's two carries — read before touching authorization

All four gate clauses pass (`nem gate-phase13` drills them against a running
stack). Two things it ships are nonetheless incomplete, and both are recorded in
a *check* rather than only in prose so neither can quietly become permanent.

**1. No screen renders impersonation.** A tenant administrator can call
`GET /api/v1/access/impersonation` and see every support session with its
justification — that is the clause, and it holds. What does not exist is a
banner: an officer whose session is being driven by support is **not told so by
the product they are looking at**. The surface is Track E's and no console screen
owns it, so `scripts/check_surface_traceability.py` lists both impersonation
events in `UNSURFACED` with that reason. Whoever builds the console's session
chrome should close it.

**2. The shared control-plane token is deprecated, not removed.** 32 routes
accept *either* a session carrying the declared permission or Phase 5's
`X-Control-Plane-Token`; the token path logs `control_plane_token.deprecated` at
warning on every use, and `check_endpoint_permissions.py` prints the count so it
cannot grow. ADR-0066 holds the three-release removal schedule, and step two is
the console BFF signing in as an operator — until then ADR-0062's console
passphrase stays, and the frontend is unchanged by this phase.

**One consequence worth knowing before you grant anything:** a
*department*-scoped grant authorises nothing today, because nothing writes
`complaints.department_id` until Phase 12 routes a report. That is default-deny
working correctly on an attribute that does not exist yet, it is stated in
`identity/resources.py`, and Phase 12 fixes it by writing the column the resolver
already reads — no change in the identity package. The scopes that work now are
tenant, zone, taxonomy node, contractor and self.

### Phase 14's two carries — read before touching the workflow

All three gate clauses pass (`nem gate-phase14` drills them against a running
stack). Two things it ships are nonetheless incomplete, and both are recorded in
a *check* rather than only in prose so neither can quietly become permanent.

**1. None of the five new events is bound to a console surface.** The evidence
trail, the triage board and the assignment screen read through
`GET /api/v1/work-orders/...`; nothing subscribes to `work_order_transitioned`,
`work_order_assigned`, `budget_allocated`, `milestone_evidence_uploaded` or
`fund_release_simulated`. So the board moves when somebody reloads it, not when
the transition happens. All five are in `check_surface_traceability.py`'s
`UNSURFACED` with that reason. The §15.7 Kanban is reachable through the API
only.

**2. The distribution report is tenant-wide for every reader.** A department head
sees other departments' contractor volumes. That is deliberate — a favouritism
pattern is not department-shaped, and scoping the measure to the thing it
measures makes it flattering by construction — and ADR-0075 argues it. The
mitigation is that the response declares `scope: "tenant"` as a *field*, so the
figure cannot be quoted as a department's once it leaves the screen. The
per-department cut is Phase 23.

**Four production defects were found by writing the tests and the gate rather
than by review, and all four were fixed in production code.** Worth knowing
because three of them say something about where this codebase's blind spots are:

1. `parse_quantity("NaN")` escaped the `value <= 0` guard — ordering a NaN raises
   rather than compares — and blew up inside the quantisation as a bare
   `InvalidOperation`, which reached the caller as a **500** for what is plainly
   a bad field. `workflow/budget.py` now refuses non-finite and absurd
   quantities explicitly.
2. The triage queue's joins to `complaint_clusters` and `departments` carried no
   `tenant_id` predicate. A join scoped only on the driving table is correct by
   accident of the foreign keys.
3. **The tenant guard itself was rejecting correctly scoped statements.**
   `select(...).join(X, cond)` keeps the `ON` clause in `Select._setup_joins` and
   does not materialise a `Join` until compilation, so the guard was looking for
   predicates that were structurally absent at the moment it looked. ADR-0074
   records the fix and the rule: **a guard with false positives is worse than a
   strict one**, because the way round it is an exemption on a statement that
   never needed one. `test_tenancy.py` now asserts the private attribute is still
   there, so a SQLAlchemy rename fails loudly rather than silently restoring the
   false positives.
4. `assignment_policy` was added to `PolicyKind` without the migration widening
   the five `kind IN (...)` CHECK constraints, so `seed_baselines` raised inside
   provisioning and **no tenant could be created at all**. The suite builds its
   schema from the migrations and still missed it, because no test drafted that
   kind; the gate found it on its first run, with a 500 from
   `POST /control-plane/tenants`. `test_policy_lifecycle.py` now reads the
   constraints out of `pg_constraint` and compares them with the enum, which is
   the test that was missing.

### Phase 15's three carries — read before touching the closure loop

Two gate clauses pass outright (`nem gate-phase15` drills all three against a
running stack). The third is carried, and so are two things the loop ships
without.

**1. The citizen half of the loop is not reachable in this deployment.** §21.1's
chain is *push → SMS → in-app*, and only the last hop exists: push needs a
service-worker subscription (Track E) and SMS is ROADMAP in the blueprint with
nowhere to send it, because §22.1 collects no contact details at all. So every
confirmation request lands in an in-app inbox a citizen reads on their *next
visit*, and a citizen who reported a pothole three weeks ago has no reason to
visit. Nothing failed — the channel does not exist. The consequence is that a
healthy deployment will auto-confirm most closures, which is why the alert fires
on a six-hour **ratio** and why `closure-auto-confirmation.md` opens by saying
the common cause is not apathy. A channel that records `unavailable` is
deliberately not a channel that records `failed`.

**2. Clause 3 is carried, and only on the contractor's rating now.** The clause
is "auto-confirmed closures are distinguishable from citizen-confirmed in the
API, the UI, and the contractor's computed rating".

- *The API* carries it in three places — `confirmation_kind` on the operator
  record, the citizen's streak (which counts confirmations and reports
  auto-confirmations separately), and `auto_confirmed_resolutions` on the public
  ward summary — and nothing collapses it.
- *The UI* was wrong on the map until 2026-12-20 (**G18**, closed).
  `realtime/envelope.py` publishes `auto_confirmed` on `citizen_confirmed`
  precisely so a browser can tell the two apart, and the two things that draw
  that event, `frontend/src/clay/live.ts` and `frontend/src/ink/live-ink.ts`,
  both ignored it. Both now ask `frontend/src/lib/realtime/closure.ts`. **If you
  draw this event anywhere else, ask it too, and read ADR-0078 first** —
  rendering silence as agreement is §3.1's mechanism with an animation on it.
- *The contractor's computed rating* does not exist. Nothing computes one; it is
  Phase 17's (**G17**). The gate asserts the input is not collapsed and that no
  closure writes `contractors.computed_rating`, then **prints the gap** rather
  than passing quietly. Do not close the clause by computing a rating here: a
  number with no stated formula and no appeal path is the thing §17 exists to
  prevent.

**3. The §21.3 streak is half-shipped on purpose.** The visible streak ships;
the priority boost §21.3 also mentions does not. A queue-position lever driven by
a resettable, self-asserted device string is a fraud mechanism rather than a
loyalty mechanism — ADR-0078 has the argument, and
`scripts/check_closure_verification.py` fails the build if any module under
`severity/`, `sla/`, `routing/` or the workflow's queueing paths so much as
imports `closure.streaks`. If a later phase wants the boost, the citizen
identity has to change first.

**Seven production defects were found by writing the tests and the gate, not by
review.** Four were the same defect in four places; the other three are worth
reading for what they say about this codebase:

1. `closure.confirmation.respond`, `confirmation.sweep`,
   `notifications.deliver` and `notifications.mark_read` each mutated a mapped
   instance and flushed. The ORM emits `UPDATE … WHERE id = :id` with no tenant
   predicate, which `tenancy.guard` refuses at execution — and on this surface
   that matters more than most, because the id arrives from an unauthenticated
   caller. All four are now explicit tenant-scoped `update()` statements with an
   `expunge`, the shape `trust/review.py` already used. **If you touch a
   citizen-facing write, do not assign to a mapped attribute.**
2. `ClosurePolicy.min_perceptual_distance` shipped as 6 and would have rejected
   **every realistic municipal repair** as a resubmitted photograph. Measured, a
   re-encode or a rescale moves the hash 0 bits, a 4px crop 2, and a real repair
   4 — so the floor is 3, in the one-bit band between them. Review would never
   have caught it: a higher floor *looks* conservative and its failure mode is a
   silent rejection of honest work. The table is now a test, so it cannot be
   raised back.
3. **§41.1's closure-confirmation KPI was a tautology.**
   `nemesis:kpi_closure_confirmation_ratio` divided
   `nemesis_pipeline_events_total{event_type="citizen_confirmed"}` by
   `{event_type=~"citizen_confirmed|closure_auto_confirmed"}` — and there is no
   `closure_auto_confirmed` event type; it is a log key and a projected column.
   Both halves selected the same series, so the ratio read 1.0 for any traffic,
   which is the exact flattery its own comment claimed to have avoided. Nothing
   had fired because nothing appended the event; Phase 15 would have made it
   report a perfect score while every closure auto-confirmed. It now reads
   `nemesis_closure_confirmations_total{outcome}`. **`promtool check rules`
   passes a tautology happily**, so the fix came with a fourth drift check in
   `scripts/check_observability.py`: every `event_type` selector in the
   observability stack must name a registered event. It found a second instance
   on its first run — Phase 16's `agent_investigation_started` — which is
   harmless because it is a numerator read alone. Phase 16 shipped the event as
   `investigation_agent_invoked`, and the rule now selects that. **A selector matching nothing is
   safe alone and a perfect score in a denominator.**
4. Two measurements written into shipped docstrings no longer reproduced once
   the fixture generator was made JPEG-stable (an identical render was scoring
   0.786 instead of 1.000 because the asphalt was per-pixel noise). The fix was
   to re-measure and rewrite the claims, not to tune the fixture until the prose
   was true again. **A recorded measurement in this repository is a test or it
   is decoration.**

---

## 7. Carried-forward gaps

Debts the system currently owes. Each one is real, disclosed, and inherited by
whoever touches the relevant area next.

| # | Gap | Owed since | Consequence |
|---|---|---|---|
| **G1** | **No photograph corpus.** The image modality is completely unmeasured — CLIP prompt sets ship unvalidated, and dedup `image_weight` has never been exercised. | Phase 9 | No longer blocks Phase 10's gate, which closed geometrically. Still **the single highest-value item in the backlog**: it is the only signal that separates two defects inside one radius, and Phase 11's evaluation sets need it. |
| **G2** | ~~**§22.1 distant-face recall is 0.00 below 80 px.**~~ ✅ **Closed** by `trust/tiling.py`: 1.00 from 20 px, on one real face in photographs 1600 and 4032 px wide. The 80 px was a share of a 640 px frame; in a phone's photograph it was 444. Photographs redacted before it have not been redone — B-G2. | Phase 0 → 9 → D2 | Bystanders facing the camera in new photographs are blurred. Turned away or in shadow is unmeasured (G1), and photographs already stored are not redone. |
| **G3** | **Transcription quality unmeasured.** The gate proves faster-whisper decodes real audio and runs its front end, but the clip is a synthesised tone and the VAD correctly discards it, so the acoustic model never runs. | Phase 9 | §8.4's multilingual promise is unproven. Needs licensed spoken audio. |
| **G4** | **Marathi scores materially worse** than English and Hindi (macro F1 0.385 vs 0.638 / 0.630; 0.452 vs 0.782 / 0.570 on its own prompts alone, as the pipeline scores) and the corpus cannot say why — encoder coverage, prompt wording and corpus size are not separable at four examples per category. | Phase 9 | A language the product promises is measurably worse and nobody knows the cause. |
| **G5** | ~~**Whisper breaches the §27.1 stage budget past ~8 seconds of audio.**~~ ✅ **Closed**: a voice note is thirty seconds, ended by the recorder and enforced in the worker. The eight seconds was one two-second tone, stretched; the cost is 4 s a window and 32 ms a token (`docs/MODELS.md`). Nothing had ever read `MAX_AUDIO_SECONDS`. | Phase 9 → D2 | A full note in Hindi or Marathi should still outlast the 10 s given to classifying on this CPU, inside the 30 s given to the pipeline. Worked out, not timed: G3. |
| **G6** | **No cluster-to-cluster merge.** `ComplaintCluster.superseded_by_id` is filtered on but never written. Reversal removes one member; retiring a whole cluster in favour of another has no path. | Phase 10 | A reviewer resolving an ambiguous dedup has no action to take. **Phase 14 shipped without it** (B-14.6), and so did Phase 15 — which was supposed to be where the reconciliation landed. It is not: §21.2 closes a work order against the reports in *its own* cluster, so two clusters with two open jobs close independently and a citizen whose duplicate was never merged is asked twice. The merge is still unowned and the honest owner is now Phase 17 or Phase 23. |
| **G7** | **Engineering standards declared but not enforced:** no `mutmut` (mutation testing), no `k6` (load/SLO thresholds), no `toxiproxy` (fault injection), no consumer-driven contract tests. | Phase 0 | §27.1 latency budgets are unproven end to end after ten phases. |
| **G8** | **§44 REAL/SIMULATED/ROADMAP table** in the blueprint has not been reconciled since Phase 3 and drifts further each phase. | ongoing | Deferred to Phase 29 by plan, but the drift compounds. |
| **G9** | ✅ **Closed 2026-12-09.** ~~`CHANGELOG.md` `[Unreleased]` is stale~~. `nem changelog` now produces every phase from 3 to 15, and regenerating it on 2026-12-09 added only the two newest commits. It stays closed only if `nem changelog` runs as part of each phase's done (§9). | Phase 3 | The document itself says a wrong changelog is worse than none, because it is read as a record during an incident. |
| **G10** | **Impersonation has no user-visible disclosure.** The API read and the event chain carry it; no screen does, so an impersonated officer sees nothing. | Phase 13 | A vendor can read a customer's screen and the person at that screen is not told. Recorded in `check_surface_traceability.py`'s `UNSURFACED`; needs a Track E banner. |
| **G11** | **The shared control-plane token still works** on 32 routes, alongside real sessions. | Phase 5 → 13 | A deployment that never migrates keeps a credential that identifies nobody. Logged at warning on every use, counted by CI, removal scheduled in ADR-0066. |
| ~~**G12**~~ | ~~**Department-scoped grants authorise nothing.**~~ **Closed by Phase 12**, which writes `complaints.department_id`, and exercised by Phase 14 — the triage queue's department scoping is the surface that proves it, route by route, with the counts included. No change was needed in the identity package. | Phase 13 → closed Phase 12/14 | — |
| **G13** | **A drifted work-order status on an intact chain is found by a human noticing.** The detection paths are a 409 on the detail route (a row with *no* chain) and the nightly chain sweep (a chain that no longer recomputes). Neither sees a projection that simply disagrees with its log. | Phase 14 | The board and the log can differ without anything alerting. Procedure in `docs/runbooks/work-order-projection-drift.md`; the sweep that closes it is B-14.12, owned by Phase 23. |
| **G15** | **A citizen's identity is a bearer string with no revocation.** `X-Nemesis-Device` is the whole of the authorisation on four closure routes: §22.1 collects no accounts and no contact details, so there is nothing else to check. A cleared browser loses a reporter their own confirmation window permanently; a shared kiosk leaks it to the next user. | Phase 15 | Disclosed rather than mitigated — ADR-0078 states it in those words and bounds the blast radius to one work order's status, which is a limit on the damage and not a defence. It becomes expensive the moment Phase 17 attaches money to a confirmation outcome. |
| **G16** | **A citizen can answer now, and is still not told to come.** The question is on `/t/[id]` with an inbox and the §21.3 streak (`citizen/ClosureConfirm.tsx`, `ClosureInbox.tsx`, D1), and `nem journey` answers it in a browser. §21.1's chain still reaches only its in-app hop, so a confirmation request waits for a visit that may never happen. | Phase 15 (Track E owes both) | The §21.2 loop is *present* and barely *exercised*; most closures auto-confirm. The ratio is alerted on and the runbook says so. |
| ~~**G18**~~ | ~~**The clay scene renders both endings of the loop identically.**~~ **Closed 2026-12-20** (B-15.9, part a). Only a citizen's yes fires the resolved glaze; a window that ran out keeps the pin's severity, and the place list says the citizen did not answer. The figure fires `relief` only on a yes. The closure now also finds its pin: the event names a work order and a pin is a cluster, so until this was fixed neither ending reached the map. | Track E (M8) → reachable at Phase 15 → closed 2026-12-20 | — |
| **G17** | **Nothing computes a contractor rating**, so the third surface of Phase 15's §44 clause does not exist to carry the distinction. | Phase 15 → 17 | Phase 15's gate prints it as a declared gap and asserts no closure writes `contractors.computed_rating`. Phase 17 closes it, with the appeal path §17 requires in the same phase. |
| **G14** | **The tenant guard is untested against CTEs, `UNION` arms and `exists()` subqueries.** Phase 14 added the join arm after the guard was found rejecting correct statements (ADR-0074); the other shapes are unexamined. | Phase 2 → 14 | The expensive failure is the *false positive*: an exemption gets written on a statement that never needed one, and stays after the guard is fixed. B-14.13. |
| **G19** | **Nobody on the staff side can read or hear what a reporter said.** No API response carries `description_text` or a transcript, and no route serves the clip; the one exception is the text quoted in a safety review's evidence. Documents and comments here said that a human "plays the clip" when transcription fails. Nobody can. | Phase 8 → D2 | A spoken report that cannot be classified is parked for a person who is shown its location and nothing else. No decision is recorded either way, and it is a §22.1 question before it is a screen. |

---

## 8. Where the truth lives

| Question | File |
|---|---|
| What is the plan, and what is a phase's exit gate? | [`PHASES.md`](PHASES.md) — **the plan of record** |
| What remains, task by task? | [`BACKLOG.md`](BACKLOG.md) |
| What should we improve or upgrade? | [`UPGRADES.md`](UPGRADES.md) |
| Why was this designed this way? | [`adr/`](adr/) — 78 decision records |
| It is 2am and something is broken | [`runbooks/`](runbooks/) — 34 pages, one per failure scenario |
| What did we actually measure? | [`reports/`](reports/) — F1, dedup precision/recall, HNSW recall |
| What is the product supposed to be? | `NEMESIS-Blueprint-v2.md` — §-numbers throughout the code point here |
| How do I get the stack running? | [`GETTING-STARTED.md`](GETTING-STARTED.md) |
| Which models, and how are they cached? | [`MODELS.md`](MODELS.md) |
| How do we release? | [`RELEASE.md`](RELEASE.md) |
| How are secrets handled and rotated? | [`SECRETS.md`](SECRETS.md) |

Code comments carry the reasoning. This codebase writes long docstrings on
purpose — if a module explains why it exists and what it refuses to do, read that
before changing it. Several of them record a defect that was found the hard way.

---

## 9. Definition of done

A phase is complete when **all** of these hold. Not four of five.

1. `nem check` passes — lint, format, `mypy --strict`, tests, coverage floor, all CI checkers.
2. The phase's exit gate in `PHASES.md` passes as a script, against the running stack.
3. Migrations are reversible: `alembic downgrade -1 && alembic upgrade head && alembic check`.
4. An ADR exists for every non-obvious decision (check the highest number first).
5. Any new external dependency has a runbook and an alert.
6. `PHASES.md` records what shipped, what the gate measured, and **what the gate caught** — the defect log is the most useful part of that document.
7. Any shortfall is published as a number, not omitted.

If the gate cannot pass, ship the honest measurement and say so, then close it by
building the thing that lets you measure the fix somewhere you did not fit it —
Phase 10 is the worked example of both halves.

---

## 10. Recommended order

Reasoning, not just sequence:

1. **G1 — build the photograph corpus.** It retires the largest carried-forward gap and is a prerequisite for Phase 11's evaluation sets. Everything in Track C is downstream of it, and it is the one item on this list that cannot be done by reading code.
2. **Phase 15 — the closure loop.** The next phase by dependency, and the one the product exists for (§3.1). Phase 14 stops at `pending_verification` on purpose and several of its refusals name Phase 15 by name, so the seams are written down. `scikit-image` and `trust/phash.py` are both already dependencies.
3. **Phase 11 — ML platform.** Its premise is that human decisions become training labels, and the richest label sources — merge overrides, review outcomes, closure confirmations — only start accumulating once 15 exists. After 15, not before.
4. **Phases 16 → 17**, then Tracks F, G, H, and finally 29. Phase 17 is where Phase 14's distribution report stops being a measurement nobody acts on: it owns `anomaly_flagged`, the contractor's view of their own record, and the appeal path §6.5 requires to ship with any finding.

~~2. Phase 12 — severity, routing, SLA.~~ ~~3. Phase 13 — identity &
authorization.~~ Both done; 12 closed the gap between what the policy engine
governed and what it changed, and 13 was the longest-lead blocker in the
repository. Phase 14 is done too, and was the first consumer of both.

**Phase 1b stays deferred** until a deploy target is chosen. Do not start it
speculatively; the secret manager and the IaC target are coupled decisions.
