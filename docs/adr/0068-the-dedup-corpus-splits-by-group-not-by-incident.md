# ADR-0068 — The dedup corpus splits by group, not by incident

- **Status:** Accepted
- **Date:** 2026-11-25
- **Owner:** DATA
- **Blueprint:** §14.1, §14.3

## Context

Phase 10's first pass failed its zero-false-merge clause and — correctly —
adopted neither of the two remedies its own diagnosis named. The reason was
stated in the published report: `municipality-dedup-v1` had no calibration /
held-out split, and tuning against the only measurement available publishes a
number about the tuning rather than about the engine.

So a split had to come first. Phase 9's `perception/corpus.py` already implements
one, stratified by (category, locale) over independent labelled **examples**, and
the obvious move was to copy it. That is where the decision stopped being
obvious, because a dedup corpus is not a set of independent examples and the
unit a split moves is load-bearing in two different ways.

**Ground truth here is a partition, not a label per row.** Two reports are a
true duplicate *because they belong to the same incident*; each is the other's
label. Splitting at the report level tears an incident across the two halves and
destroys the thing being measured.

**And the hard case is a relationship between incidents, not a property of one.**
What the gate is actually about is two distinct incidents of one category close
enough to be confused — two potholes thirty metres apart. Splitting at the
*incident* level puts one of those two in each half, which does not preserve the
hard case on both sides; it destroys it on both. Each half is left holding one
lonely pothole with nothing nearby to be mistaken for, which is the easy case
wearing the hard case's name. A split can therefore look perfectly stratified by
category and quietly contain no hard case at all — and the published number would
look *better* for it.

## Decision

The corpus is a list of **groups**. A group is a set of incidents close enough to
be candidates for one another, and the group is the unit the split moves: whole,
to one side or the other.

Each group declares a **hardness**, and groups are stratified by
`(hardness, primary_category)`:

| Hardness | The Stage 1 predicate that separates it |
|---|---|
| `near_pair` | the geospatial radius |
| `cross_category` | the category `EXISTS` predicate |
| `reopened` | the time window |
| `isolated` | nothing; no same-category neighbour exists |

Hardness is a stratum key rather than a note because the four kinds are separated
by *different* predicates, and one stratum holding all of them would let the
split hand every scrap of radius evidence to one side. It is also read directly
by `dedup.calibration`: only a `near_pair` group carries evidence about a radius.

Within a stratum, groups are ordered by `sha256(corpus_id + group_id)` and the
first `ceil(n / 3)` go to calibration — the same seedless, file-reproducible rule
`perception/corpus.py` uses, for the same reason. `MIN_STRATUM_GROUPS = 2` is
enforced at load: a corpus with a stratum of one is refused rather than split,
because that hard case would reach the report covered by neither half while the
corpus description still claimed it.

Two invariants are enforced at load because the fit reads them:

- An incident's **first report sits at the incident centre** (`offset_meters` of
  zero). The harness seeds a cluster centroid from the first report and never
  moves it, so every distance Stage 1 measures is to that point; an incident that
  starts off-centre makes the jitter the corpus declares a different quantity
  from the one the engine compares.
- Report and incident ids are unique, since both key ground truth.

## Alternatives considered

**Stratify by category over incidents, as Phase 9 does over examples.** Rejected:
it tears near-pairs apart, as above. This is the alternative that was actually
tried first on paper, and working out what it does to the FC Road / JM Road pair
is what produced this ADR.

**Keep one undivided corpus and adopt no remedy.** This is what the first pass
did, and it was right for that pass. Rejected as a permanent position: it leaves
the gate open forever on a corpus that *could* answer the question, and §14.3's
absolute is not a clause anyone should plan to leave failing.

**Split by report with incident-aware grouping bolted on.** Rejected as the same
decision with the unit left implicit — a reader could not tell from the file what
moves together, and the loader could not enforce it.

**Hold the near-pairs out of the split entirely, as a fixed "hard set" measured
every time.** Rejected: a fixed set measured on every run is a set everything
gets tuned against, which is the original problem with extra steps.

**Infer hardness from the geometry instead of declaring it.** Tempting, and
rejected: the inference would have to re-implement the Stage 1 predicates to know
*which* predicate separates a pair, and a corpus whose strata are computed by a
copy of the engine's own rules stops being an independent instrument. Declaring
it also makes the author state what each group is for, which is the claim a
reviewer needs to check.

## Consequences

Makes easy: adopting a per-category remedy honestly, which is what closed the
gate; adding photographed incidents later (B-10.1) without re-cutting the split,
since a photograph joins an existing group or forms a new one.

Makes hard: adding a *single* hard case. A new stratum needs two groups before
the corpus will load, so one interesting pair cannot be dropped in on its own.
That is the intended cost — it is the same refusal that stops a hard case from
reaching a report uncovered.

Commits us to: the group being visible in the corpus file, so that what moves
together is reviewable data rather than loader behaviour; and to the
`policy.baselines` radii being re-derived from the calibration half on every
`nem dedup-eval`, with the gate failing on drift, because the provenance claim
is the part that can silently become false while every number still reproduces.

## Revisit when

Field data arrives (B-10.1). A corpus of real submissions has incidents whose
grouping is a fact to be discovered rather than declared, and enough of them that
a stratum of two is no longer the binding constraint — at which point the natural
unit may become a geographic cell or a time slice, and `MIN_STRATUM_GROUPS`
should rise well above two. Revisit also if a category ever needs a radius fitted
from more than one near-pair group per half, which this split cannot currently
give it.
