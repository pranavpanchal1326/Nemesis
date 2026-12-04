# Deduplication — precision, recall and the false-merge count

**Generated:** 2026-11-24T21:27:54.360957+00:00 · **Phase:** 10 · **Owner:** DATA  
**Reproduce:** `nem dedup-eval`  
**Raw data:** [`dedup-precision-recall.json`](dedup-precision-recall.json)

Phase 10's gate asks for measured precision and recall against a labelled fixture set of true-duplicate and true-distinct pairs, and for **zero false-positive merges**. This is that measurement. It is produced by `nemesis.dedup.harness`, which calls `engine.evaluate` — the same function the pipeline stage calls, against a real PostGIS and a real pgvector — so the table below describes shipped behaviour rather than a re-implementation of it.

**Every headline number on this page is the held-out half of the corpus**, measured against per-category radii fitted on the other half. The split, the fit and the calibration half's own numbers are below.

---

## What was measured

| | |
|---|---|
| Corpus | `municipality-dedup-v2` (0decfaf04615) |
| Measured on | **held-out half** |
| Incidents | 16 of 32 |
| Reports | 33 of 63 |
| Modality | `text` |
| Encoder | `sentence_transformers:intfloat/multilingual-e5-small` |
| Policy | `dedup_thresholds@1` |

Labelled duplicate and distinct report pairs for the `municipality` tenant template, expressed as incidents with multiple citizen reports, grouped into localities and split into a calibration half and a held-out half. Two reports of the same incident are a true duplicate; two reports of different incidents are truly distinct, however close together they sit. Authored in citizen voice, deliberately without reference to each other's wording: the point of a dedup corpus is that two people describe one problem differently, so a corpus whose duplicates are paraphrases of one sentence measures paraphrase detection instead.

## Result

| Metric | Value |
|---|---:|
| **Precision** | **1.000** |
| **Recall** | **0.765** |
| F1 | 0.867 |
| **False-positive merges** | **0** |
| True positives | 13 |
| False negatives | 4 |
| True negatives | 16 |
| Sent to the ambiguous band | 4 |

**Precision is the gate's number and recall is its cost.** §14.3 makes the two errors incomparable: a false merge tells a citizen their problem is already being handled when it is not, while a missed merge costs an operator the time to reconcile two work orders. The engine is tuned so the error it makes is the second one, and a recall below precision is that tuning working rather than a defect.

No report was merged into a cluster containing a report of a different incident. That is the gate's absolute, and it holds on the half of the corpus nothing was fitted against.

That half carries 5 same-category near-pair group(s) — `baner-streetlight`, `fc-jm-road`, `hadapsar-cable`, `model-colony-garbage`, `shivajinagar-manhole` — so the claim is made against the hard cases and not around them.

## The split, and which half this number comes from

The first Phase 10 pass could adopt neither remedy its own diagnosis named, because the corpus had no held-out split and tuning against the only measurement available publishes a number about the tuning. It has one now, and **the headline numbers above are the held-out half** — the half no radius was fitted against.

The unit is the **group**: a set of incidents close enough to be candidates for one another. Splitting by report would tear an incident in half and destroy the ground truth; splitting by incident would tear a near-pair in half, leaving the hard case on neither side, because each half would then hold one lonely incident with nothing nearby to be confused with. Groups are stratified by (hardness, category) and ordered inside a stratum by a hash of the corpus id and the group id, so the assignment is reproducible from the corpus file alone with no seed.

| | Calibration | Held out |
|---|---:|---:|
| Groups | 8 | 8 |
| Incidents | 16 | 16 |
| Reports | 30 | 33 |
| Precision | 1.000 | **1.000** |
| Recall | 0.571 | **0.765** |
| False merges | 0 | **0** |

Both halves are printed because a held-out number read without its calibration number beside it hides the case where a fit helped one half and hurt the other.

### Strata

| Hardness / category | Groups |
|---|---:|
| `cross_category` / `water_leak` | 2 |
| `isolated` / `footpath_damage` | 2 |
| `near_pair` / `exposed_cable` | 2 |
| `near_pair` / `garbage_pile` | 2 |
| `near_pair` / `open_manhole` | 2 |
| `near_pair` / `pothole` | 2 |
| `near_pair` / `streetlight_out` | 2 |
| `reopened` / `pothole` | 2 |

Hardness says which Stage 1 predicate a group is the hard case for, and the kinds are kept in separate strata because they are separated by *different* predicates: a same-category near-pair by the radius, two categories at one spot by the category predicate, a repaired-and-reopened defect by the time window. Mixing them would let the split hand all the radius evidence to one side.

**Calibration groups:** `aundh-manhole`, `camp-cable`, `deccan-footpath`, `deccan-garbage`, `karve-road`, `kothrud-streetlight`, `swargate-junction`, `wakad-corner`

**Held-out groups:** `baner-streetlight`, `fc-jm-road`, `hadapsar-cable`, `hadapsar-corner`, `kothrud-junction`, `model-colony-garbage`, `shivajinagar-manhole`, `viman-footpath`

## The fitted radii

Fitted on the calibration half only, by `nemesis.dedup.calibration`, and re-derived on every run of this report and compared against what `policy.baselines` actually ships — otherwise the sentence "fitted on the calibration half" could quietly become false without any number moving.

`within` is the furthest a report sat from the first report of its own incident, which is the distance Stage 1 actually compares: a cluster's centroid is seeded from its first report. `between` is the nearest report of a *different* incident of the same category, counting only pairs inside the time window — a pair outside it is already held apart by the time predicate, and a repaired-and-reopened defect sits at its predecessor's coordinates by definition. The radius is the midpoint.

| Category | `within` | `between` | Radius | Basis |
|---|---:|---:|---:|---|
| `dead_animal` | 0 m | — | default (50 m) | 1 incident, 1 report |
| `exposed_cable` | 6 m | 26 m | **16 m** | 2 incidents, 4 reports |
| `footpath_damage` | 7 m | — | default (50 m) | 1 incident, 2 reports |
| `garbage_pile` | 8 m | 30 m | **19 m** | 2 incidents, 4 reports |
| `open_manhole` | 5 m | 34 m | **19.5 m** | 2 incidents, 4 reports |
| `pothole` | 7 m | 33 m | **20 m** | 4 incidents, 7 reports |
| `streetlight_out` | 8 m | 28 m | **18 m** | 2 incidents, 4 reports |
| `water_leak` | 6 m | — | default (50 m) | 1 incident, 2 reports |
| `waterlogging` | 9 m | — | default (50 m) | 1 incident, 2 reports |

- `dead_animal` keeps the default: no second incident of this category falls inside the time window anywhere in the calibration half, so there is no separation to fit against and the default radius stands.
- `footpath_damage` keeps the default: no second incident of this category falls inside the time window anywhere in the calibration half, so there is no separation to fit against and the default radius stands.
- `water_leak` keeps the default: no second incident of this category falls inside the time window anywhere in the calibration half, so there is no separation to fit against and the default radius stands.
- `waterlogging` keeps the default: no second incident of this category falls inside the time window anywhere in the calibration half, so there is no separation to fit against and the default radius stands.

**No threshold moved.** Every per-category band differs from the default in its radius and in nothing else. That is the whole point: the first pass showed the confidence distributions interleave, so a threshold could not have been the fix, and changing one here would have been the tuning this method exists to avoid.

The baseline ships exactly what the calibration half fits: `{"exposed_cable": 16.0, "garbage_pile": 19.0, "open_manhole": 19.5, "pothole": 20.0, "streetlight_out": 18.0}`.

### Missed merges

Reports whose incident was already known and which did not join it.

| Report | Incident | Outcome | Confidence | Candidates |
|---|---|---|---:|---:|
| `streetlight-baner-r2` | `streetlight-baner` | investigate | 0.841 | 1 |
| `garbage-model-colony-r2` | `garbage-model-colony` | investigate | 0.824 | 1 |
| `footpath-viman-r2` | `footpath-viman` | investigate | 0.833 | 1 |
| `garbage-model-colony-r3` | `garbage-model-colony` | investigate | 0.859 | 2 |

## Latency (§27.1)

| Operation | n | p95 | Budget |
|---|---:|---:|---:|
| `evaluate` | 63 | 12.6 ms | 10000 ms |

Stage 1 and Stage 2 end to end over both halves, against a database holding the corpus. It excludes the encoder, which §27.1 budgets under classification and Phase 9 measures there.

## What this does not establish

- **The image modality is not measured.** Phase 9's F1 report carried this forward and named Phase 10 as where the photo corpus had to arrive; it has not. There is still no licence-clean set of photographed civic defects in this repository, and rendering synthetic street scenes would measure the renderer. So `image_weight` ships unmeasured, every number here is the text side alone, and the carried-forward gap is now carried forward again — stated here rather than quietly dropped, and it is the most significant limitation on this page.
- **The corpus is authored, not field data.** The reports are written in citizen voice and deliberately not paraphrased from each other, but they were still written by people who knew which incident each belonged to. A real intake queue carries misspellings, code-switching, and reports that name two defects at once.
- **The geography is authored too, and the fitted radii inherit that.** The within-incident jitter was chosen at the scale of handset GPS error in a street with buildings on both sides, and the between-incident separations at the scale of real spacing between consecutive sewer chambers, lamp posts and bins — but neither was surveyed. So what the held-out number establishes is that per-category geometry is applied correctly and that the text modality's interleaving no longer decides these cases. It does **not** establish that 20 m is the right radius for a real city. Only field data settles that, and until it arrives these radii are a defensible starting point that a tenant may override and Phase 7's auto-tuner is meant to replace from real merge decisions.
- **The split is small, and so is each half.** Eight groups a side, one per stratum. That is enough for a fit to be measured somewhere it was not made — the property the first pass lacked entirely — and not enough for the held-out number to be stable under resampling, because there is no second draw to check it against. At this size one report moving changes recall by a visible fraction, so read precision and the false-merge count as the gate and recall as an indication.
- **One label encodes a policy decision rather than a physical fact.** The repaired-and-reopened pothole is counted as two incidents because a fixed defect that reopens is a new work order, not an addition to a closed one. That is a defensible rule and it is a rule, not an observation.
- **Zero false merges on this corpus is not zero false merges in production.** It is the strongest claim a fixture set can support, and the measurement that matters next is `nemesis_dedup_merge_reversions_total` — operators undoing merges is the real false-positive rate.
