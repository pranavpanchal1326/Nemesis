# NEMESIS — Backend Backlog

**Companion to [HANDOVER.md](HANDOVER.md).** That document tells you where the
system is and how to work in it. This one tells you what is left, broken into
items you can start on a Monday morning.

**Scope:** backend only. Track E (Phases 18–22 — app shell, design system, i18n,
3D engine, shader scenes, temporal replay, PWA) belongs to the project owner and
is deliberately absent. Where a backend item exists *to serve* a Track E phase,
it is listed here and marked **[serves FE]**.

**Effort scale.** S = under a day. M = 2–4 days. L = 1–2 weeks. XL = 2 weeks+.
Estimates assume one engineer already familiar with the codebase; add
significantly for the first item you touch.

---

## Priority 0 — do these first

### B-10.1 · Build the photograph corpus · **XL** · unblocks G1, Phase 11 · **[serves FE]**

Still the single highest-value item in this backlog, and **no longer a blocker
for Phase 10's gate** — see B-10.2, which closed it geometrically instead. The
image modality is still entirely unmeasured.

The frontend's landing film asserts that its merge scene renders nothing until a
real `cluster_match_found` arrives — and the case that would watch one arrive
cannot run, because the only committed test photograph is procedurally drawn and
scores 0.142 against the classifier's 0.150 floor, so the report parks before
deduplication. Two *photographed* images of one defect would take that gate.
See [`reports/story-merge-gate.md`](reports/story-merge-gate.md); the frontend
needs a handful of images from this corpus, not the whole of it, so a partial
delivery is genuinely useful here.

CLIP prompt sets ship unvalidated and dedup's `image_weight` has never been
exercised. What the text modality cannot do is separate two defects of one
category *inside* the fitted radius — two potholes a metre apart rather than
thirty — and no radius can, because they are at the same place. That is the case
the image modality is for, and the corpus is the only way to measure it.

**Do**
- Source a licence-clean set of photographed civic defects. Options, in order of preference: (a) an open municipal dataset with a redistributable licence; (b) a commissioned shoot in one city with model releases; (c) a partner municipality's archive under a data agreement. **Record the licence in the corpus file.**
- Do not render synthetic street scenes. That measures the renderer, and the repository has already declined this once for exactly that reason.
- Label two ways, because two phases need different things: **category** (extends `perception/corpora/municipality-v1.json`, for Phase 9's F1) and **incident identity** (extends `dedup/corpora/municipality-dedup-v2.json`, for Phase 10's precision/recall).
- ~~Add a calibration / held-out split to the dedup corpus.~~ **Done** in `municipality-dedup-v2`: the split unit is a *group*, stratified by (hardness, category). Photographed incidents join an existing group or add a new one, and the loader refuses a stratum with fewer than two groups — so a handful of photographs can be added without re-cutting the split.
- Re-run `nem f1` and `nem dedup-eval`; publish both.

**Done when** the image modality has a published per-category F1, dedup precision/recall is measured with image embeddings live, and both reports state their corpus licence.

---

### B-10.2 · Re-tune the point-defect dedup radius · **S** · ✅ **done**

Closed in Phase 10's second pass, and it is what met the gate. Five compact
defects carry a fitted radius — `exposed_cable` 16 m, `streetlight_out` 18 m,
`garbage_pile` 19 m, `open_manhole` 19.5 m, `pothole` 20 m — fitted on the
calibration half of `municipality-dedup-v2` and measured on the held-out half:
precision 1.000, recall 0.765, **zero false merges**. No threshold moved. Four of
the nine categories are deliberately *not* fitted and keep the 50 m default,
because the calibration half carries no same-category near-pair for them.

It did **not** go where this item said it should. `policy/baselines.py` is seeded
to every tenant, so a `pothole` band there is refused for campus and
industrial-park tenants by `policy.service._validate_references` — correctly. The
radii live in `control_plane/templates/municipality.json` instead, beside the
taxonomy whose keys they name; see **B-10.3**, now closed, and ADR-0069.

---

### B-10.3 · Give tenant templates their own policy documents · **M** · ✅ **done**

`provisioning.py` had carried a comment since Phase 5 saying "the baselines name
none, but a template that carries its own policy documents will". Phase 10 is
where that became true, and it is now implemented — ADR-0069.

`TenantTemplate.policies` carries `{kind, reason, body}` documents, validated at
template load through `policy.documents.validate_body` and seeded by
`seed_baselines(overrides=...)` through the same draft → submit → approve →
activate lifecycle as a baseline, with the template's own `reason` on the
document instead of `SEEDED_REASON`. The platform baseline is category-free
again and a test keeps it that way; the `seed_baselines` narrowing that B-10.2
had added is gone. `nem dedup-eval` now provisions a real municipality tenant
through `control_plane.provision` and rolls the transaction back, so it measures
what a municipality customer is actually governed by — and the hand-written
teardown it used to need, which left rows behind on any failure between the
commit and the delete, went with it. Gate numbers are unchanged.

**The layering turned out to be a non-issue.** This item claimed `control_plane`
could not import `policy.documents` back. It can: neither `control_plane/__init__`
nor `schemas` imports anything from `policy`, so there is no cycle to break. Both
import orders are now asserted in a subprocess rather than left to luck.

**Not done, and deliberately out of scope:** a shared "policy pack" two templates
can both reference, and per-tenant parameterised bodies. Neither has a second
caller yet; ADR-0069's "revisit when" records the signals.

---

### B-C1 · `.env.example` could not start the application · ✅ **done**

**Found by the stack failing to restart, not by any check.** Every service
refused to boot with `SettingsError: error parsing value for field
"cors_allow_origins" from source "EnvSettingsSource"`. The committed
`.env.example` ships `NEMESIS_CORS_ALLOW_ORIGINS=http://localhost:3000`, and
`pydantic-settings` reads a `tuple[str, ...]` from the environment as **JSON** —
so the documented value was a parse error and an operator following
`GETTING-STARTED.md` hit a crash naming a field they had set exactly as told.

`check_env_parity.py` passed throughout: it compares *key names* against the
`Settings` fields and never tries to load them. Key-level parity is precisely
the check that stays green while the file cannot boot.

**Fixed** with `Annotated[..., NoDecode]` on all six sequence-typed settings plus
a shared parser that accepts a bare value, a comma-separated list, or JSON — a
`mode="before"` validator alone does *not* work, because the decode happens in
`EnvSettingsSource` before field validation runs. `tests/test_config_env_parsing.py`
loads the committed file and asserts it constructs `Settings`; `docker-compose.yml`
mounts `.env.example` read-only into the api container so that test can see the
file it is about. Verified by running the new test against the pre-fix config and
watching it fail.

---

### B-G2 · Close the §22.1 distant-face gap · **M** · ✅ **done**

Closed by a tiled pass with the same model, `trust/tiling.py`: all of every
face from 20 px at 1600 and 4032 px wide, in 0.6 s and 4.6 s a photograph.

**The gap was about five times worse than this item said.** "80 px" was measured in
a 640 px frame and is really a share of the frame, so in a 4032 px photograph
nothing under 444 px was being blurred. `docs/MODELS.md` has the numbers and what
they do not show.

**Left over:** photographs redacted before this are still as they were. Their
`detector_id` has no `+tiled:` in it, so a re-run can find them, and can redo each
one until its raw is purged (§22.4). Nothing does yet.

---

## Priority 1 — Track C · Intelligence

### Phase 12 · Severity, routing & SLA engine · **XL** · no image dependency

**Closed.** Every row below is shipped and `nem gate-phase12` passes 4/4 against
the running stack, plus a fifth section that verifies B-12.4's ship line by node
id and reads the cache warmer out of the running image. B-12.4 was the last row
and it needed the sourcing decision this register asked for: the source is
Overpass, the licence is ODbL (attribution is a Phase 18 surface obligation —
see the carry below), and the `Dependency` member, the runbook
(`runbooks/osm-enrichment-degraded.md`) and the two alerts all landed with it.
ADR-0070 records the two decisions that were not obvious: the cache is read-only
from the pipeline and filled by a Beat sweep, and it carries no `tenant_id`.

**One thing is carried out of this phase rather than silently absorbed.** OSM
data is ODbL, which obliges attribution wherever the derived data is shown. The
severity score is now partly derived from OSM, so **the public surfaces that
display a severity owe an "© OpenStreetMap contributors" credit** — that is a
Phase 18 string and a Phase 19 map-attribution concern, not a backend one, and it
is listed here because an obligation nobody wrote down is an obligation nobody
meets. Nothing in the backend ships OSM geometry to a client, so there is no
attribution surface in this track to add one to.

| Item | Effort | Notes |
|---|---|---|
| ~~**B-12.1** Rubric evaluation stage~~ ✅ | M | Shipped. `nemesis/severity/` — `measure` gathers what this build can measure, `score` composes the rubric with §12.5's rule, `stage` is the provider. `severity_scored` needed a **v2 with an upcaster**: v1 recorded `components` and `weights` only, so any complaint in a category with a floor or multiplier logged a breakdown that did not add up to its own score. |
| ~~**B-12.2** Score reproducibility property test~~ ✅ | S | **Gate clause 1 met.** `score.reproduce` recomputes from a mapping and reads no rubric, settings or database — the word in the clause is *alone*. 500 generated rubrics per run. |
| ~~**B-12.3** Policy-version immutability test~~ ✅ | S | **Gate clause 2 met.** Retunes a rubric through the full approval lifecycle and asserts the earlier complaint is unchanged in the projection *and* in a fresh replay — the replay is what would catch a projector re-deriving severity from today's document. Paired with a test that the retune does change the *next* complaint, so immutability cannot pass by scoring having stopped working. |
| ~~**B-12.4** OSM road-class + POI enrichment~~ ✅ | L | Shipped. `nemesis/enrichment/` — `scales` is the arithmetic (OSM's `highway` taxonomy ranked 0-10, metres turned into proximity, the slippy-tile grid), `cache` is the read path the pipeline touches and **contains no HTTP client**, `osm` returns the two components or says which of five reasons it could not, `overpass` is the client, `warm` is the Beat sweep that fills squares one at a time. Three tables, **no `tenant_id`** — public geography, argued in ADR-0070 and *checked* by listing the package in `check_tenant_scoping.py`. `Dependency.OSM`, `runbooks/osm-enrichment-degraded.md`, and two alerts scoped to the *failure* reasons rather than to the dependency: alerting on `dependency="osm"` would page continuously for a week on every new deployment, because `tile_cold` is the designed cold-start path. **Nothing that decides a score is configurable** — the scale and both radii are constants, `OsmSettings` is endpoint, timeouts, tile size and retry budget. |
| **B-12.5** Cluster-density re-scoring (§12.5) | ~~M~~ S left | Half shipped. `ClusterDensityRule` is on the rubric document (threshold, window, multiplier, `enabled`, off by default) and fires at scoring time, labelled `reason="cluster_density"` on the event and counted by a metric that is deliberately not shared with any agent metric. **What is left is the trigger — see B-12.10.** |
| ~~**B-12.6** Routing rule evaluation~~ ✅ | M | Shipped. `nemesis/routing/` — `facts` gathers the fact mapping, `work_orders` owns the one-live-job-per-incident rule, `stage` is the provider. `work_order_created` carries `routing_rule_id` and the log carries *every* rule that matched, not only the winner. **Also closes a Phase 4 carry-forward**: `zone_code` is now resolved by `ST_Covers` against the stored boundary rather than by string-matching a ward label. |
| ~~**B-12.7** Calendar/season-aware SLA (§13.4)~~ ✅ | ~~L~~ | Shipped, and much smaller than L because Phase 5 had already built the arithmetic: `resolve_deadline` walks the working week with holidays, seasonal multipliers and DST. `nemesis/sla/compute.py` resolves *which* row and *which* calendar and calls that walk **three** times — the third for §27.2's warning instant, because `escalate_at_fraction` is a fraction of *working* time and interpolating between start and deadline is wrong by whatever non-working time falls in the window. |
| ~~**B-12.8** Beat-driven SLA sweeper + auto-escalation~~ ✅ | M | Shipped. `nemesis/sla/sweep.py` takes `now` as an argument — nothing sleeps — and runs every 60s on the `io` queue. One indexed scan over a *partial* index built for its predicate. `approaching` and `breached` are separate kinds because they are different things to be woken by. Runbook: `runbooks/sla-escalation.md`. |
| ~~**B-12.9** Gate script `gate_phase12.py` + `nem gate-phase12`~~ ✅ | S | Shipped and passing 4/4. Each clause names **exact test node ids**, not a `-k` pattern: a pattern that matches nothing after a rename passes silently, which would be a receipt for work nobody is checking. Verified by pointing a clause at a renamed test and watching the gate fail. It also reads the beat schedule out of the running image, because "within one sweep interval" is a claim about a number no test can see. It now also runs B-12.4's ship-line tests by node id under their own heading and reads the warmer out of the running image — a ship line that holds a phase open should be executed, not asserted in a planning document. The pass output names what the gate still does **not** cover: `visual_damage` is a proxy, and an uncached area legitimately scores on two components. |
| ~~**B-12.10** Re-score a cluster's earlier members when it turns dense~~ ✅ | M | Shipped. `nemesis/severity/rescore.py` is a Beat sweep (5 min, `io` queue) with a key of its own — `severity:rescore:density:{complaint_id}` — because the orchestrator keys stage idempotency on `pipeline:{stage}:{complaint_id}` and a second severity scoring of one complaint is unappendable by construction. **One density re-score per complaint, ever**: the multiplier is a step rather than a function of the count, so a key carrying the count would append identical events as the cluster grew. The key is the correctness guard; the rubric/window/breakdown filtering before it is only there to avoid attempting no-op writes. |

**Gate:** score reproducible from its own breakdown; policy change never rewrites
history; escalation fires within one sweep; holiday and monsoon windows
measurably shift deadlines.

---

### Phase 11 · ML platform: labelling, drift & feedback · **XL** · after 12–15

Deliberately sequenced late. Its premise is that human decisions become training
labels, and the richest sources — merge overrides, review outcomes, citizen
disputes, closure confirmations — only accumulate once Phases 12–15 exist.
Building it now means building against empty tables.

| Item | Effort | Notes |
|---|---|---|
| **B-11.1** Labelling pipeline — *part done, ADR-0094* | L | Labels are derived from the log (`nem labels status`). Still to do: a console control for `category_judged`, a defined answer on a possible duplicate, and an operator action that calls `dedup.merge.revert`. Fed automatically from `review_decisions`, dedup reversals (`nemesis_dedup_merge_reversions_total` is already instrumented), citizen disputes, closure confirmations. |
| **B-11.2** Versioned datasets with lineage — *built, ADR-0094* | M | `nem labels build`, `verify` and `export`. Still to do: `nem f1` reading a version. Any published metric reproducible from an exact snapshot. Extend the corpus pattern in `perception/corpus.py` and `dedup/corpus.py`. |
| **B-11.3** Drift detection | L | On input *and* confidence distributions. Gate clause: injected drift alerts within one detection window. |
| **B-11.4** Champion/challenger with shadow evaluation | L | `simulation/shadow.py` is read-only by construction (ADR-0030) — reuse it. Promotion gated on measured improvement against a frozen regression set. |
| **B-11.5** Active learning queue ordering | M | Rank review candidates by margin. `classification_scored@2` already records `margin` and `raw_similarities` for exactly this. |
| **B-11.6** Growing regression set | M | Never allowed to shrink; enforce with a test. |
| **B-11.7** Per-tenant model performance reporting | M | Accuracy is not uniform across geographies. |

**Gate:** a month of review decisions demonstrably improves a held-out metric;
injected drift alerts within one window; a challenger cannot be promoted without
beating the champion; every published number reproduces from a versioned snapshot.

---

## Priority 2 — Track D · Accountability

### Phase 13 · Identity, authorization & org modelling · ✅ **done** · gate 4/4

Shipped. `nem gate-phase13` drills all four clauses against a running stack.
Everything in Track D, Phase 25, Phase 26 and Phase 27 was behind this.

| Item | Effort | Outcome |
|---|---|---|
| **B-13.1** OIDC-capable identity, JWT, refresh rotation, revocation | L | ✅ `identity/tokens.py`, `sessions.py`, `oidc.py`. Strict single-algorithm JWT (ADR-0063), stdlib scrypt passwords (ADR-0065), authorization-code + PKCE with no in-process signature verification and an argument for why that is sound (ADR-0064). Refresh reuse tears down the family. **No new dependencies.** |
| **B-13.2** ABAC/ReBAC authorization | XL | ✅ 26 permissions declared in code, roles composed freely by the tenant, grants scoped to a department, zone, taxonomy node, contractor or the holder themself. Containment is prefix containment over Phase 5's materialised paths. Critique-log defect #7 closed. |
| **B-13.3** Delegation & temporary grants with expiry | M | ✅ 90-day cap, reason required, attributed to the delegator, and bounded by one property-tested invariant: never more than the delegator holds, never on a scope they do not cover. |
| **B-13.4** Contractor organisations with sub-users | M | ✅ `users.kind` + a contractor-scoped grant; a lead manages their own crew and cannot create a municipal operator. |
| **B-13.5** Audited impersonation | M | ✅ ADR-0067. Read-only by default, capped at two hours, justification length-floored in the database, event on the **impersonated tenant's** chain, endable by the customer. **Carries G10:** no screen renders it. |
| **B-13.6** Centralised decision point + decision log | M | ✅ `identity/decisions.py`. Default-deny; every denial logged, audited allows logged, retention-bounded at 90 days for Phase 26's sweep. |
| **B-13.7** CI check: an endpoint without a declared permission fails the build | S | ✅ `scripts/check_endpoint_permissions.py` in `nem check`. All 99 routes declare one of five postures; it also enforces that a scopable permission is narrowed in the handler. |
| **B-13.8** Negative-authorisation test per role pair | L | ✅ Over HTTP in `tests/test_identity_api.py` and live in the gate. Counts included — the filter reaches the `COUNT(*)`, not the response. |

**What Phase 13 left for somebody else**

| Item | Effort | Notes |
|---|---|---|
| **B-13.9** Retire the shared control-plane token | M | **G11.** 32 routes still accept it; every use logs `control_plane_token.deprecated` and CI prints the count. ADR-0066 holds the three-release schedule, and step one is the console BFF signing in as an operator instead — which also retires ADR-0062's passphrase. The remaining `public()` control-plane *reads* become `requires(...)` in the same change. |
| **B-13.10** An impersonation banner and a support-session screen | M | **G10. [serves FE]** The read exists (`GET /api/v1/access/impersonation`); no surface renders it, so an impersonated officer is not told. Recorded in `check_surface_traceability.py`'s `UNSURFACED`. |
| **B-13.11** A breach-corpus check for passwords | S | `credential_policies.refuse_known_breached` is a column nothing reads, because the corpus is not shipped. Current guidance makes this worth more than any complexity rule. |
| **B-13.12** MFA / WebAuthn for platform operators | L | Not in the Phase 13 ship lines and deliberately not invented. The accounts that can impersonate any customer are the ones that want a second factor first. |

---

### Phase 14 · Department workflow & work orders · ✅ **done** · gate 3/3 · **[serves FE]**

Shipped. `nem gate-phase14` drills all three clauses against a running stack.
The kanban itself is the project owner's; everything it reads from exists.

| Item | Effort | Outcome |
|---|---|---|
| **B-14.1** Triage queue, role-scoped, SLA+severity ordered | M | ✅ `workflow/queue.py`. The scope is a SQL condition, so it bounds the `COUNT(*)` as well as the page. Three sort clauses, NULLS LAST in both directions, and the card carries the *cluster's* severity and report count rather than one reporter's. |
| **B-14.2** Assignment with workload/rating-ranked contractor selection | M | ✅ `workflow/assignment.py`. Certification walks the taxonomy tree, so a firm certified on `roads` can take `roads/pothole`; an uncategorised incident certifies nobody. The rank is the server's and a client cannot send one. Two hypothesis properties: the score is in [0,1] for every reachable policy, and it falls as workload rises. |
| **B-14.3** Rate-card budget entry | M | ✅ `workflow/budget.py`, against the effective-dated card, with the card's stamp recorded on the allocation. `Decimal` end to end, decimal strings on the wire, ROUND_HALF_UP at exactly two places, and the **tightest** line's tolerance decides the entry. |
| **B-14.4** Milestone evidence workflow | M | ✅ `workflow/milestones.py`. A quarantined media hash cannot be attached, only a redacted one. Fund release is SIMULATED in the data model, the event name, the response and the UI contract — and a test walks the package's AST to assert no disbursement path exists. |
| **B-14.5** Bulk operations and saved views | M | ✅ Partial success per row, a refusal appending nothing, duplicates collapsed. Saved views validate every filter key against the queue's own signature, and are **not** event-sourced (ADR-0073). |
| **B-14.7** The §15.3/§17 distribution report | M | ✅ `workflow/distribution.py`, not in the original ship lines and needed by the gate's second clause. Read from the event log, so reassignments survive; shares, an HHI against the policy threshold, and a passed-over count. Tenant-wide and says so (ADR-0075). |

**What Phase 14 left for somebody else**

| Item | Effort | Notes |
|---|---|---|
| **B-14.6** Cluster-to-cluster merge (closes **G6**) | M | **Not built.** Still the action a reviewer resolving an ambiguous dedup needs; `ComplaintCluster.superseded_by_id` is filtered on in `dedup/candidates.py` and written by nothing, which `dedup/merge.py` says in its own docstring. It was listed under Phase 14 because work orders are what a merge has to reconcile — two clusters with two open work orders is the case — and that reconciliation was expected to be Phase 15's. **It was not**: §21.2 closes a work order against the reports in its *own* cluster, so two clusters with two open jobs close independently, and a citizen whose duplicate was never merged is asked to confirm twice. Still unowned; the honest candidates are Phase 17's repeat-defect work or Phase 23. It does not block the kanban. |
| **B-14.8** Bind the five new events to console surfaces | M | **[serves FE]** `work_order_transitioned`, `work_order_assigned` v2, `budget_allocated`, `milestone_evidence_uploaded` and `fund_release_simulated` are registered, projected and shaped for the wire; no screen binds any of them, so the board moves on an API read rather than on an envelope. All five are in `check_surface_traceability.py`'s `UNSURFACED` with that reason. |
| **B-14.9** A configurable milestone stage set | S | `MilestoneStage` is a code enum. A department whose work has four stages rather than three cannot say so, and the honest home for it is a Phase 6 policy document rather than a column. Nothing is blocked; the stages ship as the common case. |
| **B-14.10** A department head cannot delete a shared view they do not own | S | Deletion is owner-only, which is right for a private bookmark and wrong for a departmental one: a shared view whose author has left cannot be removed by the department that depends on it. Asserted as a known limit in `tests/test_workflow_views.py` rather than left to be discovered. |
| **B-14.11** A first-class projection-rebuild command | S | `docs/runbooks/work-order-projection-drift.md`'s mitigation is a three-line Python snippet pasted into the api container, because there is no `projections rebuild` entry point. The replay path is the real mechanism and the snippet is honest, but three lines of Python at 2am is the wrong ergonomics for the one procedure that touches evidence. |
| **B-14.12** Continuous projection-drift detection | M | The only detection path today is a 409 on the detail route (a row with no chain at all) plus the nightly chain sweep. A *drifted status* on an intact chain is found by a human noticing the board looks wrong. Phase 23 owns the sweep; until then the runbook's *Symptoms* list is the control. |
| **B-14.13** Guard tests for the remaining statement shapes | S | ADR-0074 fixed the tenant guard's blind spot for `Select._setup_joins` and added the join arm. CTEs whose predicate lives in the CTE body, `UNION` arms and `exists()` subqueries are untested, and the failure mode is the expensive one: a *false positive* that gets an exemption written on a statement that never needed one. |

**Gate:** ✅ all three. Evidence trail scoped route-by-route to three roles with
the counts included; contractor distribution auditable, proved by seeding the
pattern and requiring the report to catch it, with a negative control; every
transition an event, enforced at runtime by the state machine and statically by
`scripts/check_work_order_status.py`, which the gate seeds with a violation.

---

### Phase 15 · Closure loop & evidence verification · ✅ **done** · gate 2/3 + 1 carried

Shipped. `nem gate-phase15` drills all three clauses against a running stack: two
close outright, and the third closes for every surface that exists. The citizen
app and the console that would render any of this are the project owner's;
everything they read from exists.

| Item | Effort | Outcome |
|---|---|---|
| **B-15.1** Before/after SSIM structural verification | M | ✅ `closure/imaging.py` + `closure/verification.py`, gating `pending_verification`. **The note on this row was wrong and the work proved it**: `scikit-image` is a dependency of the `ml` extra, which the api image does not install, and the statistic it provides is the frame mean — which scores a real repair 0.924 against 1.000 and separates nothing. First-party, pure-Python over Pillow, reading the minimum over a 4×4 grid: 0.418 against 1.000. ADR-0076. |
| **B-15.2** Perceptual-hash guard on resubmission | S | ✅ `trust/phash.py` reused, as planned — but as a **near-duplicate veto rather than a change detector**, because 64 bits cannot see a 5%-of-frame repair. Measured: re-encode 0 bits, rescale 0, 4px crop 2, real repair 4. The floor ships at 3 and the table is a test. |
| **B-15.3** Citizen confirm / dispute / auto-confirm-**unconfirmed** | M | ✅ `closure/confirmation.py`. `confirmation_kind` is three-valued and never a boolean; the citizen's streak counts confirmations and reports auto-confirmations separately; the public ward summary carries `auto_confirmed_resolutions` on its own line — and that figure stopped being a proxy, see below. The contractor's rating is **B-17.1** and declared as a gap by the gate rather than claimed. |
| **B-15.4** Notification fallback chain on a decoupled worker | M | ✅ `closure/notifications.py` + `closure/tasks.py`. `enqueue` writes a row in the caller's transaction and opens no socket, so a closure that commits has its notification recorded and nothing in the request awaits a transport. The chain's last hop *is* that row. Not event-sourced — ADR-0077. |
| **B-15.5** Dispute reopening and escalation | M | ✅ A dispute reopens the work order even after somebody else confirmed it, and needs a reason. `dispute_reopens_work_order` is policy, so a tenant can turn it off — and then it is a recorded dispute on a closed job rather than a silent one. |
| **B-15.6** Resolution-streak retention mechanic (§21.3) | M | ✅ as a **display**, computed on read with nothing stored. The priority boost §21.3 also mentions is deliberately not built: a queue lever driven by a resettable device string is a fraud mechanism. `check_closure_verification.py` fails the build if any prioritising module imports it. ADR-0078. |
| **B-15.7** `auto_confirmed_resolutions` from the flag, not a proxy | S | ✅ Not an original ship line. Phase 4 published this figure by counting closures with *no recorded SSIM verification*, honestly labelled as an approximation — and once verification existed the approximation went the **flattering** way round, because a job verified and then auto-confirmed stopped being counted. The predicate is now `work_orders.auto_confirmed IS TRUE`. |

**Gate** — `nem gate-phase15`:
- ✅ A closure cannot reach `resolved` without a passing SSIM delta, enforced in
  the state machine. The gate attempts `close` three times on one job — nothing
  recorded, after a *failed* verification, after a passing one — and the static
  check is **seeded with all three violations** it claims to catch.
- ✅ An identical or near-identical after-photo is rejected, by different code
  for different reasons: the same content address is a 422 before any
  comparison, and a re-encode is a 201 whose verdict names the hash.
- ⚠️ Auto-confirmed is distinguishable in the API, the UI, **and the
  contractor's computed rating**. Carried: the first is proven in three places,
  the second was Track E's and closed with **G18**, and the third does not
  exist — see **B-17.1** and **G17**.

| Carried | Effort | Notes |
|---|---|---|
| **B-15.8** A notification a citizen will actually see (closes **G16**) | M | **[serves FE]** §21.1's chain reaches only its in-app hop: push needs a service-worker subscription from the console and SMS is ROADMAP with nowhere to send it (§22.1 collects no contact details). Until then most closures auto-confirm, which is alerted on as a ratio and explained in `docs/runbooks/closure-auto-confirmation.md`. `register_provider` is the seam; the closure path needs no change. |
| **B-15.9** The citizen's side of the loop, and one scene that reads it wrongly (closes **G18**) | M | **[serves FE]** Two different jobs. (a) ~~**A bug that Phase 15 made reachable**: `clay/live.ts` restates an entity to `resolved` on `citizen_confirmed` and never reads the `auto_confirmed` the envelope carries for exactly that purpose, so the signature scene plays silence as agreement — §44's distinction holds in the API and breaks on the screen.~~ ✅ **Closed 2026-12-20.** Only a citizen's yes fires the resolved glaze. A window that ran out leaves the pin the glaze its severity gave it, and the place list says *Auto-confirmed — the citizen did not answer*, in both languages. The figure had the same fault and now fires `relief` only on a yes. Two more faults were underneath: `citizen_confirmed` names a work order and a pin is a cluster, so no closure of either kind reached a pin until the reducer joined them through `work_order_created`; and the flat map repainted a changed pin only when somebody panned. (b) **Screens that do not exist**: nothing in `frontend/src` calls `/closures/*`, so the confirmation prompt, the in-app inbox and the streak are HTTP only. Not a gap: `<EvidenceTrail>` has had §E27 rows for the four work-order closure events marked `driven: stream` since M5, and Phase 15 is what makes them arrive. `complaint_closure_recorded` was in `check_surface_traceability.py`'s `UNSURFACED`, because a report's status was already rendered from the read path, until a report's own ledger began naming its closure on 2026-12-23; it is a §E27 row now. Also unblocks §E17.5's closure dissolve — which must not dissolve a closure nobody answered. |
| **B-15.10** The §21.3 priority boost | M | Not built, and not a missing feature: ADR-0078 argues a queue-position lever on a resettable device string is a fraud mechanism, and a check script enforces the absence. If a later phase wants it, the citizen identity has to change first. |
| **B-15.11** A grid finer than 4×4, as policy | S | The regional minimum separates a ~5%-of-frame repair comfortably. A single cracked kerbstone may not, and the honest answer is a per-category grid set by a `closure_policy` field rather than a constant. Nothing is blocked; ADR-0076 records the revisit condition. |

---

### Phase 16 · Investigation Agent & agent platform · **XL**

The single genuinely agentic component (§12.4). Built to survive "walk me through
what it decided."

| Item | Effort | Notes |
|---|---|---|
| **B-16.1** ~~LangGraph~~ state machine over local `llama3.1:8b` | L | ✅ 2026-12-24 without LangGraph (ADR-0087). |
| **B-16.2** Tool registry | M | Tools declared with typed schemas, permissions, timeouts and cost budgets — **not wired inline**. ✅ 2026-12-24, `nemesis.agent.registry`. |
| **B-16.3** Tools: additional photo, OSM utility proximity, location history | M | Sequencing decided from prior results — that is the actual difference between an agent and a function with an LLM call in it. 🟡 History and map distance shipped 2026-12-24. Left: additional photo (needs G16), utility lines (needs data the cache lacks). |
| **B-16.4** Structured conclusion + logged natural-language justification | M | ✅ 2026-12-24 with reasons from a fixed list instead of free text (ADR-0088). |
| **B-16.5** Full trace persisted as events, checkpointed and replayable | L | Gate clause: any invocation replayable step-by-step from the log alone. ✅ 2026-12-24. |
| **B-16.6** Agent evaluation harness | L | Fixed scenario suite scoring decision quality, so a prompt or model change is measured rather than vibed. Model it on `perception/harness.py`. 🟡 Built 2026-12-24 (`nem agent-score`), 16 scenarios. **First real score: 7 of 16, every mistake "same problem".** Left: a better prompt or model, hostile carriers that do not already answer "same problem", and the 174 s cold start. |
| **B-16.7** Prompt-injection hardening on citizen text | L | Closes the gap §25.1 honestly lists as unmitigated. Needs an explicit adversarial suite. ✅ 2026-12-24 for tool calls. The sway on the recommendation is measured, not removed. |
| **B-16.8** Wire the ambiguous dedup band to the agent | S | Phase 10 currently routes it to a human under `ReviewReason.AMBIGUOUS_DEDUP`. This is the substitution being repaid. ✅ 2026-12-24: the person still gets the case at once, and the agent adds to it. |

**Gate:** replayable from the log; Ollama-down and tool-timeout both degrade to
human review with a `system_degradation` event, never a hang; adversarial text
cannot redirect tool calls; a prompt change is accepted only on measured
improvement; end to end within §27.1.

---

### Phase 17 · Contractor transparency, fraud & equity · **L**

| Item | Effort | Notes |
|---|---|---|
| **B-17.1** Public contractor profiles | M | Computed reputation metrics — **never a collapsed star rating** (§16.1). **Inherits Phase 15's third gate clause** (**G17**): an auto-confirmed closure must stay distinguishable from a citizen-confirmed one in whatever rating this computes, and `work_orders.auto_confirmed` is the input waiting for it. Phase 15 asserts that nothing writes `contractors.computed_rating` today, so the first formula written here is the first one that exists — and §6.5 puts the appeal path (**B-17.6**) in the same phase for that reason. |
| **B-17.2** Rate-card deviation anomaly detection | M | REAL. Quantity-vs-photo is SIMULATED and must be labelled. |
| **B-17.3** Entity resolution over shared address/phone/director | L | `pg_trgm` is installed. **Kept internal** per the defamation reasoning in §17.1. |
| **B-17.4** Fund-source and scheme tagging, ward budget transparency | M | §17.6. |
| **B-17.5** Underreporting-zone equity flag | M | OSM infrastructure proxies vs complaint density (§23.2). |
| **B-17.6** Contractor dispute/appeal workflow | M | **Ships in this phase, not later.** §6.5 requires the appeal path to arrive with the accountability feature. |
| **B-17.7** Repeat-defect dedup mode | M | The Phase 10 engine filtered by contractor (§17.5). **This is where `hnsw.iterative_scan` finally gets set** — it is a genuine global ANN query, unlike dedup Stage 2 (see ADR-0036). |
| **B-17.8** Serializer-level "no unreviewed flag reaches a public body" test | M | The §22.2 defamation control, enforced in code rather than a template. |

**Gate:** the serializer test; every public metric traceable to source events;
GPS coarsening and PII scrubbing verified on every public endpoint; a contested
flag provably disappears from public view pending review.

---

## Priority 3 — Tracks F, G, H

### Phase 23 · Analytics platform & metrics layer · **XL**
CDC from the event log into an analytical store; a **governed metrics layer**
where every §41 KPI has one definition; privacy-respecting product telemetry;
operational and tenant-facing dashboards; data-quality monitoring.
**Gate:** two surfaces reporting the same metric provably agree; a data-quality
regression alerts before it reaches a customer; analytics carries no
citizen-identifying data, verified by test.

### Phase 24 · Experimentation · **L**
Assignment, exposure logging, guardrail metrics. Applied first to the questions
that matter: does the resolution-streak mechanic reduce reporting decay, and does
positive-framed metric ordering affect department adoption. Closes the loop into
Phase 7 so a winning configuration becomes a proposed policy change with evidence.
**Gate:** one experiment end to end with a pre-registered hypothesis; guardrails
can halt automatically; assignment provably stable and leak-free.

### Phase 25 · Security hardening & threat verification · **L**
**Postgres Row-Level Security on the highest-risk tables** — closes the §18.3 gap
rather than documenting it. Every §25.1 threat row mapped to a test. `toxiproxy`
fault injection (closes part of **G7**). SSRF protection on outbound enrichment,
upload sandboxing, content sniffing. Third-party pen test.
**Gate:** every §27.3 runbook scenario passes as an automated test; no
high-severity vulnerability in shipped images; **RLS proven to block a direct
database query the application layer would have refused**.

### Phase 26 · Privacy & DPDP compliance · **XL**
Compliance as running systems, not prose. Consent registry as events;
data-subject access/correction/erasure reconciled with an append-only log via
**cryptographic erasure and tombstoning**; automated retention on the §22.4
schedule; DPIA and data-flow map as living artefacts; breach runbook, rehearsed;
data residency per tenant; minors' data per §22.3.
**Gate:** an erasure request completes within the statutory window **without
breaking chain integrity**; retention deletion automated and proven; a breach
simulation completes notification within its window.

### Phase 27 · Tenant operations, metering & support console · **L**
Self-serve and assisted provisioning with a trial path; usage metering per §28
with per-tenant COGS attribution; subscription and invoicing; a support console
with audited impersonation (needs Phase 13), tenant health, queue depth and
config inspection; customer-facing SLA reporting; onboarding/migration tooling.
**Gate:** a tenant provisioned, configured and live **without engineering
involvement**; metered usage reconciles exactly with the event log; a support
engineer resolves a seeded issue using only the console, every action audited.

### Phase 28 · Performance, resilience & DR · **L** · closes most of **G7**
`k6` scenarios asserting **every §27.1 budget as a CI threshold** — currently
unproven after ten phases. Capacity model and documented scaling limits. Backup,
PITR, and a **timed restore drill against stated RTO/RPO**. Multi-AZ posture.
Error budgets that actually halt feature work. A game day.
**Gate:** every SLO met under load; a full restore within the stated RTO, drilled
and timed; a game day run with on-call following documented runbooks.

---

## Priority 4 — Release

### Phase 29 · Seed, E2E & release certification · **XL** · needs the frontend
Deterministic seed of 300–500 complaints with realistic ratios, planted anomalies,
seeded abuse accounts, and 12 months of backdated history. **Three structurally
different tenants** — municipality, campus, industrial park — proving the control
plane rather than asserting it. Full E2E: submit → classify → cluster → score →
route → assign → execute → SSIM verify → citizen confirm → public record.
Kill-and-restart resilience across every service. **§44 REAL/SIMULATED/ROADMAP
reconciled line by line** (closes **G8**).
**Gate:** one command, air-gapped, clean checkout to working system; full E2E on
the demo laptop, on battery, WiFi disabled; the same E2E against three
structurally different tenants; every `README.md` and §44 claim traces to a
passing test.

---

## Standing items — not a phase, do them continuously

| # | Item | Effort | Why |
|---|---|---|---|
| **B-S1** | Fix `CHANGELOG.md` generation (**G9**) | S | Phases 3–10 are missing. The file itself says a wrong changelog is worse than none. Either the conventional-commit parsing or the commit messages have drifted — find out which. |
| **B-S2** | Add `mutmut` to scoring, dedup, authz and chain modules (**G7**) | M | A declared standard that has never run. Start with `dedup/decide.py` and `policy/resolver.py`. |
| **B-S3** | Consumer-driven contract tests (**G7**) | M | `api_contract_lock.json` is a provider-side snapshot, not a consumer contract. |
| **B-S4** | Add a dedup runbook | S | Phase 10 shipped metrics (`nemesis_dedup_*`) with no runbook page. `check_runbooks.py` does not require one yet because dedup declares no external `Dependency`, but the standard says every shipped phase enters the on-call runbook. |
| **B-S5** | Reconcile §44 as you go (**G8**) | S each | Cheaper per phase than once at Phase 29. |
| **B-S6** | Guard against silent test skips | S | `pytest` without `NEMESIS_TEST_ADMIN_DSN` skips ~400 tests and exits 0. Add a marker that fails the run if the integration suite was skipped wholesale outside an explicitly-unit-only invocation. |

---

## Dependency map

```
B-10.1 (photo corpus) ──┬─→ B-10.2 (radius) ─→ Phase 10 gate closed
                        └─→ Phase 11 (evaluation sets)

Phase 12 ✅ ─┬─→ Phase 14 ✅ ─→ Phase 15 ✅ ─→ Phase 17 (inherits G17)
             └─→ Phase 23
Phase 13 ✅ ─┴─→ Phase 14 ✅, 27 (and Track E, which shipped ahead of it)

Phase 10 + 12 ─→ Phase 16 ─→ (repays the Phase 10 ambiguous-band substitution)
Phase 23 ─→ Phase 24
Phase 13 + 17 ─→ Phase 25 ─→ Phase 28
Phase 13 + 23 ─→ Phase 26
everything ─→ Phase 29
```

**Critical path to a demonstrable product:** 13 → 12 → 14 → 15, with B-10.1 run
in parallel because it is a sourcing problem before it is an engineering one.
