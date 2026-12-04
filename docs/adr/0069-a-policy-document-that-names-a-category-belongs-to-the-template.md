# ADR-0069 — A policy document that names a category belongs to the template

- **Status:** Accepted
- **Date:** 2026-11-25
- **Owner:** DATA
- **Blueprint:** §6.1, §14.1

## Context

Phase 10 closed its gate by fitting a per-category Stage 1 radius for compact
defects: a pothole is a metre across, fifty metres of road holds many of them,
and `DedupBand` has been per-category since Phase 6 precisely so that can be
expressed. `BACKLOG.md` said to put the fitted values in `policy/baselines.py`,
which is an exempt module in `check_domain_literals.py` specifically because it
holds baseline documents a tenant may override.

That turned out to be the wrong home, and the codebase said so rather than a
reviewer. `policy.service._validate_references` refuses a document naming a
taxonomy key the tenant does not define — *"an entry that never resolves reads on
screen exactly like one that works"* — and `seed_baselines` is run for **every**
tenant from **every** template. Adding `pothole` and `open_manhole` bands to the
platform baseline therefore broke provisioning for the campus and
industrial-park templates outright.

The underlying asymmetry is the real finding. The *statement* "a compact point
defect needs a tighter radius than an extended one" is general and belongs to the
platform. The *keys* that express it are a municipality's taxonomy and belong to
a tenant shape. The baseline has no vocabulary for the second, which is the same
reason its safety ruleset is restricted to hazards that are hazards everywhere
and names no category at all.

`provisioning.py` has carried a comment anticipating this since Phase 5: *"the
baselines name none, but a template that carries its own policy documents will,
and the ordering should not depend on which kind of tenant is being
provisioned."*

## Decision

A `TenantTemplate` may carry `policies`: a list of `{kind, reason, body}`
documents that are seeded **instead of** the platform baseline for those kinds.
Phase 10's fitted dedup radii live in
`control_plane/templates/municipality.json`, beside the taxonomy whose keys they
name. The platform baseline is category-free again, and a test asserts it stays
that way.

Specifics that make this checkable:

- **Bodies are validated at template load**, through
  `policy.documents.validate_body` — the same entry point the API and the
  provisioner use. `all_templates()` runs in the test suite, so a malformed band
  fails CI rather than a customer's first provision.
- **Overrides travel the same four-step lifecycle** (draft → submit → approve →
  activate) via `seed_baselines(overrides=...)`. The point of that lifecycle is
  that there is exactly one way a document becomes live, and "was this ever
  approved" must be answerable for a template document by the same query as for
  a hand-authored one. A second write path would be the first thing an auditor
  looks for.
- **`reason` is required** and is written onto `change_reason` instead of
  `SEEDED_REASON`, so a tenant's policy history says where a non-default document
  came from rather than claiming nobody chose it.
- **Seeding stays after the taxonomy**, which is what makes a band naming a
  category legal: `_validate_references` checks it against rows provisioning has
  already written.
- **One document per kind per template**, enforced by a model validator, because
  provisioning seeds one per kind and a second would be dropped or silently win
  depending on list order.
- **A template-less request carries no policies.** The §6 API is how a caller
  authors a document; accepting one inline in a provisioning request would be a
  second unreviewed path to a live policy.

## Alternatives considered

**Leave the radii in the baseline and skip reference validation while seeding.**
Rejected. It buys a green test run by removing the check that catches a real
authoring mistake, and the mistake it catches — an override that silently never
fires — is one nobody can see on screen.

**Leave them in the baseline and narrow it to each tenant's taxonomy at seed
time.** This is what shipped first, and it works: the category-less default is
kept, unknown-category bands are dropped, and provisioning passes. Rejected as a
permanent answer because it only hides the problem one layer down — a campus is
still *offered* a `pothole` band by the platform, the seeded document silently
differs from the baseline it claims to be, and a tenant that later adds `pothole`
to its taxonomy gets the 50 m default while a baseline-fallback tenant gets 20 m.

**Move `TaxonomyKey` and friends below both packages to "break the cycle"
first.** Rejected as unnecessary. The cycle is theoretical: `policy.documents`
imports three annotated `str` types from `control_plane.schemas`, and neither
`control_plane/__init__` nor `schemas` imports anything from `policy`, so
`templates` can import `policy.documents` directly. Both import orders are
asserted in a subprocess by `test_importing_templates_before_policy_does_not_cycle`,
because "it happens to work" is not a property to leave unasserted. The move
remains available if the dependency ever grows past key types.

**Put the radii on the taxonomy node itself.** Arguably the most natural home —
a radius is a property of a kind of defect. Rejected for now: it would put policy
on a control-plane entity that has no versioning, approval or effective dating,
and §6 exists to stop exactly that. Worth revisiting if per-category policy
spreads beyond dedup.

## Consequences

Makes easy: shipping tenant-shape-specific policy without touching the platform
baseline, and onboarding a municipality that is governed by measured radii from
its first complaint.

Makes hard: changing a fitted radius now means editing a template JSON file
rather than Python, and `nem dedup-eval` re-derives the fit and fails on drift —
so the corpus, the template and the published report have to move together. That
is the intended cost.

Also commits every path that brings a tenant up to the platform baseline to
applying the tenant's template documents as well. There is one besides
provisioning — `POST /policies/seed-baselines`, the backfill for tenants that
predate Phase 6 — and it had to be changed with this: seeding only the baseline
would have handed a legacy municipality tenant the category-free default while
every tenant onboarded after it got measured radii, failing nothing and leaving
two tenants deduplicating differently for no discoverable reason. A third such
path added later has the same obligation.

Also changes what `nem dedup-eval` measures, and this is the consequence most
likely to surprise. It used to provision a bare tenant on purpose, so the
measurement ran against the baseline — "the path a brand-new customer is on".
With the radii in the template that reasoning inverts: a brand-new municipality
customer is one provisioned *from the municipality template*, and a bare tenant
would resolve the category-free 50 m default and publish a number about a
configuration no municipality is ever given. The eval now calls
`control_plane.provision` and rolls the whole transaction back, which also
removed a hand-written teardown that left rows behind on any failure between the
commit and the delete.

## Revisit when

A second template needs the *same* document, at which point copying it into both
is duplication and a shared "policy pack" referenced by name is the better shape.
Or when a template needs a document whose body must vary per tenant — these are
fixed JSON, and anything parameterised belongs in the §6 API, not here.
