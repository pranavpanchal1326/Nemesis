# ADR-0074 — The tenant guard reads a Select's pending join conditions

- **Status:** Accepted
- **Date:** 2026-12-04
- **Owner:** SEC · PLT
- **Blueprint:** §5.2, §E13

## Context

`tenancy/guard.py` is a SQLAlchemy `before_execute` interceptor. For every
statement touching a tenant-scoped table it requires a `tenant_id` predicate, and
raises `CrossTenantQueryError` if there is none. It is the runtime half of the
isolation story; `scripts/check_tenant_scoping.py` is the static half.

Phase 14's triage queue is the first read in the product to join three
tenant-scoped tables — `work_orders`, `complaint_clusters`, `departments` — and it
made the guard raise on a statement that was correctly scoped. The joins carried
their `tenant_id` predicate in the `ON` clause, which is where it belongs: a
join scoped only on the driving table is correct by accident of the foreign keys,
and stops being correct the moment a key is nullable or a table is reachable two
ways.

The cause was in the guard. It walked `statement.whereclause` and any `Join`
objects it found, but `select(...).join(X, cond)` does **not** materialise a
`Join` — SQLAlchemy holds the target and the `ON` clause in `Select._setup_joins`
and does not compile them until execution. The guard was therefore inspecting a
statement from which the predicates it was looking for were, at that moment,
structurally absent.

## Decision

**The guard reads `Select._setup_joins` as well as the whereclause, through one
named helper, and a test asserts the helper still finds something.**

- `_pending_join_conditions(statement)` returns the `ON` clauses a `Select` is
  still holding rather than having compiled. It is a private SQLAlchemy
  attribute, accessed through `getattr` with a default and documented as such.
- `_tables_with_tenant_predicate` appends those clauses to the predicates it
  walks, so a table scoped in its `ON` clause counts as scoped.
- `test_tenancy.py` carries three tests for this: a join scoped in its `ON`
  clause is allowed; a join with no predicate anywhere is still refused; and
  `test_the_guard_still_understands_how_a_select_holds_its_joins` asserts
  `_pending_join_conditions` returns a non-empty list for a known statement — so
  a SQLAlchemy rename fails *here*, loudly, rather than silently restoring the
  false positives.

**The principle, written into the guard's docstring: a guard with false positives
is worse than a strict one.** A guard that rejects correct statements is not
merely annoying. The way round it is an exemption — and an exemption is granted
on a statement that never needed one, by somebody under deadline pressure, and it
stays there after the guard is fixed. False positives spend the exemption
mechanism's credibility on nothing.

## Alternatives considered

**Exempt the queue's statement and move on.** Rejected, and this is the
alternative the ADR exists to refuse. It was the cheap fix available at the time:
one decorator on one function, tests green, queue shipping. It would have left
the guard unable to see any `ON`-clause scoping anywhere, so the *next* joined
read would hit the same wall and take the same exemption, and the guard would
decay into a thing experienced developers know to work around.

**Scope the joins on the driving table only, so the guard's existing walk sees
them.** Rejected. It writes worse SQL to satisfy a bug: `JOIN clusters ON
clusters.id = wo.cluster_id` is scoped only because `cluster_id` happens to point
inside the tenant today. A per-table predicate is the correct shape, and the
tooling has to accept the correct shape.

**Compile the statement inside the interceptor and inspect the SQL text.**
Rejected. Compiling every statement a second time on the hot path to look for the
string `tenant_id` is both expensive and weaker — a predicate `tenant_id = :p1`
tells you nothing about what `:p1` is bound to, which is the thing a text scan
cannot check and the clause walk can.

**Drop the runtime guard and rely on the static check.** Rejected for the reason
the static check's own docstring gives in reverse: AST analysis cannot see a
statement assembled from fragments at runtime, and the guard cannot see code that
is never called. They cover each other's blind spots, which is why both exist.

## Consequences

**Easy.** Correctly scoped joins pass. The queue's three-table read needs no
exemption, and so will Phase 15's and Phase 23's.

**Hard.** The guard now depends on a private SQLAlchemy attribute, so a minor
version of SQLAlchemy can change it. The mitigation is the third test above: the
dependency is asserted rather than assumed, and it fails as a clear statement
about the guard rather than as a mysterious `CrossTenantQueryError` in an
unrelated feature.

**Committed to.** Two defects of this kind have now been found by writing a
genuinely new shape of query (a three-table join) rather than by review, which is
an argument for the guard's tests covering statement *shapes* — subqueries, CTEs,
unions, `exists()` — rather than only tables. Phase 14 added the join arm; the
rest is in `docs/BACKLOG.md`.

## Revisit when

- A statement shape the guard cannot see turns up again: a CTE whose predicate
  lives in the CTE body, or a `UNION` arm. The fix pattern is this one — a named
  helper, a test that the helper still finds something, no exemption.
- SQLAlchemy exposes the pending joins publicly. The helper becomes one line and
  the test becomes unnecessary, which is a good trade to take when it is offered.
