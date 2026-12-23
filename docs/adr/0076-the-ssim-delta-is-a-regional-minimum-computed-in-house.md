# ADR-0076 — The SSIM delta is a regional minimum, computed in house

- **Status:** Accepted
- **Date:** 2026-12-04
- **Owner:** PLT · PROD
- **Blueprint:** §21.2, §9.4, §E28

## Context

Phase 15's first gate clause is *a closure cannot reach `resolved` without a
passing SSIM delta*. The blueprint names the measure; it does not say what
"passing" is, where the arithmetic runs, or how a pair of municipal photographs
behaves under it. All three had to be decided, and two of them had to be
*measured* rather than reasoned about.

Three constraints shaped the answer.

**There is no SSIM in the image that serves the API.** `scikit-image` lives in
the `ml` extra, which the api container does not install — deliberately, since
§9.4 keeps model weights and their transitive scientific stack out of the
request path. A verification is triggered by a supervisor pressing a button and
has to answer inside a request, so either the measure runs without that
dependency, or the whole verification becomes an asynchronous job whose result
a supervisor comes back for. The second is a worse product and a much bigger
change.

**The obvious SSIM is the wrong statistic for this question.** Classic SSIM
reports the mean of its windows over the frame. A filled pothole occupies
roughly 5% of a photograph taken from a footpath; the rest of the frame — sky,
asphalt, a lane stripe — is genuinely unchanged, and the mean drowns the repair
in it. Measured on the pair this repository ships as a fixture: **frame mean
0.924 for the repaired photograph against 1.000 for an unrepaired one.** Those
are not separable. Any threshold low enough to accept the repair accepts a
re-encode of the before photograph as well.

**A perceptual hash cannot stand in for it.** dHash was already in the codebase
(`trust/phash.py`, Phase 11's duplicate detection) and the temptation was to
reuse it as the change detector. Measured on the same material:

| pair | dHash distance |
|---|---|
| the same file re-encoded, q30 to q95 | 0 |
| the same file rescaled, 0.5× to 1.5× | 0 |
| the same file cropped by a 4px border | 2 |
| a filled pothole over ~5% of the frame | 4 |

64 bits read off a 9×8 greyscale reduction is too coarse to see a repair that
small. A crop nobody cares about and a repair everybody cares about are two bits
apart.

## Decision

**A first-party SSIM in pure Python over Pillow, reported as the minimum over a
4×4 grid of regions, with the perceptual hash kept as a near-duplicate veto.**

- `closure/imaging.py` implements SSIM directly: both images are reduced to a
  256×256 greyscale canvas (`CANVAS`), scored in 8×8 windows (`WINDOW`), and the
  windows are aggregated per cell of a 4×4 grid (`GRID`). The verdict reads the
  **lowest-scoring region**, not the frame mean. On the same pair that scores
  0.924 as a mean, the lowest region scores **0.418 against 1.000** — which a
  threshold of 0.90 separates with room on both sides.
- **The direction is "low score passes".** A passing verification is one where
  the after photograph is *structurally different* from the before, so
  `ssim_score <= ssim_threshold` is the passing condition. This reads backwards
  the first time and is stated at every surface that carries the number.
- `ssim_threshold` is a `closure_policy` field with a default of 0.90, so a city
  whose material behaves differently can move it under the ordinary policy
  lifecycle — draft, review, approve, activate — rather than by a deploy.
- **The perceptual hash is a veto and not a measure.** If the two artefacts hash
  within `min_perceptual_distance` bits, the verdict is `passed: false` with
  `failure_reason = "photograph_resubmitted"` *before* the SSIM result is
  considered. The default floor is **3**, from the table above: it sits in the
  one-bit band that separates "the same picture, re-encoded or cropped" (0–2)
  from "something in the scene changed" (4). A higher floor rejects real
  repairs, which is the failure mode worth avoiding — a city whose crews are
  told their honest work is a resubmission stops photographing anything.
- A region needs at least `MIN_REGION_WINDOWS` (16) windows with enough variance
  (`FLAT_VARIANCE_FLOOR`, 25.0) to be scored at all, so that a region of blank
  sky cannot be the minimum. The floor was swept: 1–32 are stable at 12 scored
  regions and 0.418; at 48 only one region survives and the regional minimum
  collapses onto the frame mean; at 64 nothing scores and a genuine repair
  becomes an impossible comparison. 16 is taken from the middle of the stable
  band rather than from its edge.
- Every number above is held by a test. `test_closure_imaging.py` asserts the
  frame-mean-versus-region-minimum comparison, the sweep, and the dHash table,
  so the frame-mean implementation cannot be restored without the comparison it
  fails reappearing as a failure, and `min_perceptual_distance` cannot be raised
  back to a value that rejects the fixture repair.

### Amended 2026-12-23: both measures look past a turn

The "before" photograph with its pixels turned in any editor passed as proof of
a finished repair. A turned copy shares no structure with the original, which is
what a repair looks like, and its hash is as far off as a stranger's. Measured on
the fixture through the real redaction, against a passing threshold of 0.90 and
a floor of 3:

| the "before" photograph, sent back | lowest region | dHash | now |
|---|---|---|---|
| turned 90° | 0.168 | 31 | 0.998, 0 |
| turned 180° | 0.172 | 31 | 1.000, 0 |
| turned 270° | 0.167 | 31 | 0.998, 0 |
| mirrored left to right | 0.246 | 33 | 1.000, 0 |
| mirrored top to bottom | 0.213 | 32 | 1.000, 0 |
| mirrored and turned 90° (the two diagonals) | 0.237, 0.239 | 27, 31 | 0.998, 0 |

`trust.phash.nearest_turn` finds which of the eight ways of laying the pair down
brings the hashes closest, and that distance is the one judged. The SSIM is
taken there as well as the way up the pair arrived, and the more alike of the two
stands, so looking for a turn can only make a closure harder to pass.

- **Turning only the "after" photograph is not enough.** A dHash reads left to
  right, so the fixture's repair is 4 bits upright and 1 bit on its side. If the
  "before" is the one on its side, that repair would be refused as a
  resubmission. Each way is read from both photographs' point of view and the
  larger distance kept, which gives 4 whichever of the two is turned.
- **Turning only the hash is not enough either.** Compression moves the hash too.
  Twenty of this repository's screenshots, standing in for photographs, were
  re-encoded at quality 60: 4 of the 20 reached the floor unturned. Those are
  still refused by the SSIM, for showing no change. Turned, nothing was behind the
  hash. With both turned, all 120 turned copies (90°, 180° and mirrored, at
  qualities 85 and 60) are refused, most as `photograph_resubmitted` and the rest as
  `no_structural_change`.
- **Genuine repairs.** Over 96 synthetic scenes, with the hole in different places
  and sizes and half of the roads symmetrical, every upright pair keeps the
  verdict it had, and so does every pair whose second photograph is shifted and
  brighter. A repair whose photograph arrives turned used to pass whatever it
  showed. It is now judged like an upright one, floor included.
- **That floor is stricter than the table above suggests.** In the same 96 scenes
  it calls 62 upright repairs a resubmission, before and after this change,
  because the hole moves fewer than 3 bits. The scenes are pixel-aligned, which
  two photographs taken weeks apart are not, so this is an upper bound and not a
  forecast. It is recorded because the fixture's 4 bits is one of the better cases.

A crop hard enough to move the hash and the structure still passes, turned or not:
8 pixels off each edge of the fixture is 6 bits and 0.497.

A verdict recorded before this date was measured without looking for a turn.
Recomputing one whose photographs lie at different angles can give a different
number.

## Alternatives considered

**Install `scikit-image` in the api image.** Rejected on §9.4. It pulls SciPy and
NumPy into the request path for one function, and the function it provides
reports the statistic this decision rejects anyway — so the dependency buys a
worse answer.

**Run the verification as a Celery job on the `ml` queue.** Rejected as a
product decision, not a technical one. A supervisor standing at a finished job
site wants to know now whether the evidence is acceptable; "we will tell you in
a minute" means they leave, and the closure gets retried from an office with
whatever photographs are to hand. The arithmetic is milliseconds on a 256×256
canvas; making it asynchronous buys nothing and costs the interaction.

**A learned change detector.** Rejected for this phase and not on quality
grounds. §21.2's clause is auditable precisely because the measure is arithmetic
a dispute can re-run: the event carries both content addresses and the
threshold, so any party can recompute the number. A model would need a version,
a dataset, a published F1 and an appeal path — all of which exist in this
system (§13, §17) and none of which is Phase 15's.

**Make the frame mean the measure and set the threshold at 0.93.** Rejected
after measuring. It "works" on the fixture and only on the fixture: the gap
between 0.924 and 1.000 is 7.6% of the scale, and a slightly larger sky, a
slightly smaller pothole, or a different camera closes it. The regional minimum
is not a tuned threshold, it is a different question — *did any part of this
scene change* rather than *did the average pixel change*.

## Consequences

**Easy.** No new dependency, no queue hop, and a verdict a dispute can
reproduce from the event and the two stored artefacts — which
`test_closure_verification.py` does, as a test.

**Hard.** This is a hand-written implementation of a published measure, so it is
*ours to be wrong about*. The mitigation is that its three recorded measurements
are tests rather than comments, and that `imaging.py` states exactly how it
differs from `skimage.metrics.structural_similarity` (regional minimum,
Pillow-only resampling, no Gaussian weighting) so nobody compares the two
expecting agreement.

**Hard.** A 4×4 grid is a choice with no principle behind it beyond "small
enough that a 5% repair dominates a cell, large enough that a cell is not
noise". A repair much smaller than a cell — a single cracked kerbstone — may
still not separate, and the honest answer for that category is a tighter grid
set by policy, which this does not yet support.

**Committed to.** `ssim_score`, `ssim_threshold` and the perceptual distance are
in a released event payload and in the public API, so the aggregation can change
only behind a new event version with an upcaster.

## Revisit when

- Real before/after pairs exist to measure the hash floor on. The figure of 62 in
  96 above is synthetic, and the floor is a `closure_policy` field.
- A city reports a category whose repairs do not separate at 4×4. The grid
  becomes a `closure_policy` field, which is the same shape as the threshold.
- Phase 17's contractor rating starts reading these scores. A number used only
  as a pass/fail today becomes a number with an incentive attached, and the
  question of how reproducible a hand-written measure is gets a much sharper
  answer.
- Web Push ships and the console starts showing the two photographs side by
  side with the score. A visible number is a number people argue with, which is
  the point, and the argument will be about regions.
