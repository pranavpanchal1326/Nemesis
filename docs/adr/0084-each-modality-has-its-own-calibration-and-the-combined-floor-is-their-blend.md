# ADR-0084 — Each modality has its own calibration, and the combined floor is their blend

- **Status:** Accepted
- **Date:** 2026-12-24
- **Owner:** DATA
- **Blueprint:** §13.3, §24.2, §43.1

## Context

`nem f1` has fitted a curve per category since Phase 9 and published what they
are worth: macro F1 0.595 on the held-out half, against 0.114 on the document
defaults. No template shipped them. Every new city was provisioned with the
defaults, 7% of the held-out reports were given a category, and the rest stopped
at `pending_classification`.

They could not be pasted in, for two reasons.

**One curve served both modalities.** `PerceptionCalibration.categories` was read
for the photograph and for the text. The fit used text only, and
multilingual-e5's cosines sit near 0.8 while CLIP's sit between 0.15 and 0.35. A
centre of -0.82 at a temperature of 0.008 is a measurement for one and noise for
the other.

**A category without a curve would have won every report.** This was found while
checking the first reason. Unlisted categories are scored on the document
default, temperature 0.05 and no centre, in the same softmax as the fitted ones.
An e5 cosine of 0.82 then gives a logit near 16, against about 4 for a fitted
category that matches well. Removing each of the nine curves in turn and scoring
the calibration half, the category without one took **54 reports of 54**, all
nine times. The first city to add a category by writing prompts would have had
every written report routed to it.

## Decision

### A section per modality, replacing the shared curves whole

`PerceptionCalibration` gains two optional sections, `image` and `text`. Each
carries its own defaults and its own `categories`. A modality with no section
reads the shared `default_*` and `categories` fields, as both did before.

- **Stored documents load and score as they did.** They have neither section.
  Hashes are read from the stored row and never recomputed, so none changes.
- **A section replaces and never merges.** A curve inherited from the shared list
  would be one measured on the other encoder.
- **A section must state its own default temperature, centre and floor.** They
  have no default value, so a document that leaves them out is refused.
- **Categories in a section must exist** in the tenant's taxonomy, checked where
  dedup bands are (ADR-0069). The shared list was never checked and still is not:
  starting now would refuse to re-activate documents already approved.

`calibration.image_curves` and `calibration.text_curves` are the only ways to
read a document, and `scoring.decide` takes both by name.

### The text default is the fit, pooled

The harness writes a default next to the nine curves: the average centre, and the
temperature that spreads the average gap over the same four logits. Leaving each
category out in turn and scoring it on the default the other eight give, it takes
between 4 and 8 of the 54 calibration reports. Six are really its own.

### The combined floor is the two floors, blended by the image weight

A written report normally arrives with a photograph, because §26.1 requires
media. So the combined path is the ordinary one. The confidences are combined as
`w × image + (1 - w) × text`, and the floor now is too:

    floor = w × image floor + (1 - w) × text floor

With what a municipality ships that is 0.45 × 0.15 + 0.55 × 0.0958 = **0.120**.
The required lead over the runner-up blends the same way. A report with one
modality is held to that modality's own floor.

This is the only choice that agrees with the modalities when they agree with each
other. If each would claim a category alone, the pair claims it. If neither
would, the pair does not. And when both curves are equal, which is every document
stored before this, it is exactly the floor they share.

### The municipality template ships the text section

Template 1.3.0 carries a `perception_calibration` document, seeded through the
same approval steps as the dedup radii (ADR-0069). It has no `image` section.
Photographs stay on the defaults until there is a photograph corpus (gap G1).

### `nem f1` measures what ships, and fails when it drifts

It provisions a municipality in a transaction it rolls back, and scores the
held-out half on the document that tenant resolves. It fits the calibration half
again and exits 1 with `FIT DRIFT` when the template does not ship the result.
The held-out numbers came back as published: macro F1 0.595, micro 0.629,
coverage 0.72, and 0.385 for Marathi.

Those pool every language's prompts. The pipeline scores a report on its own
language's prompts only, so the report now gives that number too: macro F1 0.677
at coverage 0.75, with English 0.782, Hindi 0.570 and Marathi 0.452. The curves
are still fitted on pooled prompts, as they were.

`nem gate-phase9` has a clause for it. CI has no model weights, so
`scripts/check_perception_calibration.py` compares the committed template,
report, corpus and prompts there, and in `nem check`.

## Two defects in fusion, fixed here

Both are in the functions this decision is about, and both reach stored
documents. They only change combined reports in which a modality abstained.

- **Two abstentions on one category claimed the runner-up.** When both modalities
  ranked `a` first and declined it on the margin, `a` was in neither result's
  `category` nor its `alternatives`. The fused result was missing it, and `b`
  was claimed. It is now an abstention.
- **An abstention's winner was recovered as the highest raw cosine.** That is the
  winner only while every category shares one curve. It is now read from
  `top_category`, which already recorded it.

## Alternatives considered for the floor

Measured on the calibration half, one locale's prompts, with a simulated
photograph that says nothing. Text alone covers 0.667 of these reports.

| Floor | Value | Coverage | Precision | What is wrong with it |
|---|---:|---:|---:|---|
| Text's own, or the lower | 0.096 | 0.574 | 0.839 | Claims a category that both modalities would decline |
| **The blend** | 0.120 | 0.556 | 0.833 | |
| Photograph's own, or the higher | 0.150 | 0.500 | 0.852 | Declines a category that both modalities would claim |

The three are within four reports of each other, so the table does not decide it.
The reasoning above does.

**A separate floor for combined reports.** Rejected until there is something to
fit it on. It would be a third number nobody has measured.

**A `modality` tag on each entry of the shared list.** Rejected. It leaves the
defaults shared, and the shared default is what took 54 reports of 54.

## Consequences

**A photograph that says nothing still costs a written report some confidence.**
In the table, coverage falls from 0.667 for text alone to 0.556 with it. Fusion
dilutes the text by the photograph's 45%, and most of the loss is the 0.05 lead,
which the diluted text must still reach. Changing `image_weight` is the lever,
and it cannot be set honestly without photographs. The published F1 is for text
alone and does not include this.

**An existing city changes nothing.** The document arrives with provisioning, or
with `POST /policies/seed-baselines` for a tenant that has none of that kind. A
city already running has a document, and moves by drafting this one and approving
it.

**A curve, a prompt and a corpus sentence now move together.** Changing one means
running `nem f1`, copying the proposed document into the template and running it
again.

**One curve for all nine categories did better on the calibration half**: 0.682
against 0.613 for a curve each, one locale's prompts. It was not adopted. The
difference is a handful of the 54 reports the curves were fitted on, and
choosing by the held-out half is what the split exists to prevent. It is a reason
to refit when there are more examples.

## Revisit when

There is a photograph corpus. Then `image` gets a section fitted the same way,
and `image_weight` and the combined floor can be measured instead of argued.
