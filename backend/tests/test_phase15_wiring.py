"""Phase 15's wiring, and the claims that are only true if something is registered.

The closure loop is correct and unreachable until a dozen single-line
connections exist, each of which nothing else would notice the absence of:

- the five new event types are **in the registry**, so a replay can read them
  back and ``schema_lock.json`` fingerprints them — including v2 of
  ``ssim_verification_completed``, whose v1 is still in the log and still has to
  replay through an upcaster;
- ``work_orders:verify_closure`` is **in the vocabulary**, **audited** and
  **held by a shipped role**, because a permission no role carries is a route no
  customer can reach;
- ``closure_policy`` is **baselined**, so a tenant reaching its first finished
  repair has a threshold to judge it against;
- the citizen router is **mounted**, with the literal paths registered before
  the parameterised one;
- the Beat schedule has the sweep and the worker imports the task module, or
  §21.2's "no response" branch never runs and every unanswered window waits
  forever;
- the migration's restated vocabularies **match their enums**, which is the one
  kind of drift a passing migration hides;
- ``scripts/check_closure_verification.py`` **passes**.

That last one needs the same caveat ``test_phase14_wiring`` states: the api
container mounts only ``./backend``, so inside the container the script is not
present and the test skips. ``nem check`` is the path that always enforces it;
running it here is what catches a regression before a commit when the suite is
run against a full checkout. Saying that plainly beats implying a guarantee that
stops at a volume mount.
"""

from __future__ import annotations

import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from nemesis.domain.lifecycle import (
    CLOSURE_GATED_ACTIONS,
    CLOSURE_TERMINAL_OUTCOMES,
    ClosureOutcome,
    NotificationChannel,
    NotificationState,
    WorkOrderAction,
    closure_verification_passed,
)
from nemesis.events import catalog, registry
from nemesis.identity import bootstrap
from nemesis.identity import permissions as perms
from nemesis.observability import metrics
from nemesis.policy import baselines
from nemesis.policy.documents import BODY_MODELS, ClosurePolicy, PolicyKind

ROOT = Path(__file__).resolve().parents[2]

#: A stand-in work-order id for the payload-validation tests. A constant rather
#: than a fresh uuid per call, so a failure's output is the same on every run.
WORK_ORDER_ID = uuid.UUID("00000000-0000-4000-8000-000000000015")

PHASE_15_EVENTS = (
    "ssim_verification_completed",
    "citizen_confirmation_requested",
    "citizen_confirmed",
    "citizen_disputed",
    "complaint_closure_recorded",
)

PERMISSION = "work_orders:verify_closure"

CITIZEN_ROUTES = (
    "/closures/pending",
    "/closures/{confirmation_id}/response",
    "/closures/notifications",
    "/closures/notifications/{notification_id}/read",
    "/closures/streak",
)

OPERATOR_ROUTES = (
    "/work-orders/{work_order_id}/closure/verification",
    "/work-orders/{work_order_id}/closure",
)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event_type", PHASE_15_EVENTS)
def test_each_new_event_type_is_registered_with_a_payload_model(event_type: str) -> None:
    """Registered, or a replay cannot read it back and the lock cannot hash it."""
    assert registry.entity_type_of(event_type)
    assert registry.latest_version(event_type) >= 1


def test_the_superseded_ssim_payload_still_replays_through_its_upcaster() -> None:
    """v1 is in the log forever, so v1 must stay readable.

    Phase 15 added three fields to ``ssim_verification_completed`` and bumped
    the version rather than widening v1, because a fingerprinted schema is not
    editable. The upcaster is what keeps the historic events replayable — and it
    **does not invent the new fields**: a v1 event genuinely does not record the
    perceptual distance, and supplying a plausible number would be fabricating
    evidence about a repair.
    """
    assert registry.latest_version("ssim_verification_completed") == 2

    upcast = registry.upcast(
        "ssim_verification_completed",
        1,
        {"ssim_score": 0.42, "threshold": 0.9, "passed": True, "perceptual_hash_matched": False},
    )
    assert upcast["passed"] is True
    assert upcast.get("perceptual_hash_distance") is None
    assert upcast.get("ssim_frame_mean") is None


def test_the_complaint_closure_outcomes_map_onto_complaint_statuses() -> None:
    """Four outcomes, four meanings, and none of them collapses into another.

    ``closed_by_department`` is the one that would be easiest to fold into
    ``confirmed``, and folding it would put every officer-closed job into the
    citizen-confirmation count — §44's exact failure. The map is the vocabulary
    the event's validator checks against, so an unknown outcome is a rejected
    append rather than a status nobody can explain.
    """
    assert set(catalog.COMPLAINT_CLOSURE_OUTCOMES) == {
        "verified",
        "confirmed",
        "closed_by_department",
        "disputed",
        "reopened",
    }
    assert len(set(catalog.COMPLAINT_CLOSURE_OUTCOMES.values())) >= 4


def test_auto_confirmed_is_mandatory_exactly_where_it_means_something() -> None:
    """The payload validator, which is where the §44 distinction is made unloseable.

    ``confirmed`` must say whether a citizen was behind it. The other three
    outcomes must *not* carry the field at all, because there was no window to
    expire — a ``False`` there would read as "a citizen confirmed it".
    """
    with pytest.raises(ValueError):
        catalog.ComplaintClosureRecordedV1(
            work_order_id=WORK_ORDER_ID, outcome="confirmed", ssim_score=0.4
        )
    with pytest.raises(ValueError):
        catalog.ComplaintClosureRecordedV1(
            work_order_id=WORK_ORDER_ID,
            outcome="verified",
            ssim_score=0.4,
            auto_confirmed=False,
        )
    assert (
        catalog.ComplaintClosureRecordedV1(
            work_order_id=WORK_ORDER_ID,
            outcome="confirmed",
            ssim_score=0.4,
            auto_confirmed=True,
        ).auto_confirmed
        is True
    )


# ---------------------------------------------------------------------------
# The state machine's gate
# ---------------------------------------------------------------------------


def test_the_closure_gate_names_close_and_nothing_else() -> None:
    """``close`` is gated; ``dispute`` and ``reopen`` are not, deliberately.

    Gating ``reopen`` would make a disputed job unreopenable whenever its
    verification had failed, which is the state a dispute is *about*. Gating
    ``dispute`` would mean a citizen could not contradict a closure that never
    passed a comparison. The gate is on the one action that asserts the work is
    finished.
    """
    assert frozenset({WorkOrderAction.CLOSE.value}) == CLOSURE_GATED_ACTIONS
    assert WorkOrderAction.REOPEN.value not in CLOSURE_GATED_ACTIONS
    assert WorkOrderAction.DISPUTE.value not in CLOSURE_GATED_ACTIONS


def test_the_terminal_outcomes_are_the_ones_the_sweep_must_not_revisit() -> None:
    """The partial index's predicate and the sweep's filter read one tuple.

    ``pending`` is the only answerable outcome, so everything else is terminal.
    If the two drifted, the index would stop covering the sweep's query and the
    sweep would table-scan ``closure_confirmations`` every five minutes — a
    performance failure with no functional symptom until the table is large.
    """
    assert set(CLOSURE_TERMINAL_OUTCOMES) == {member.value for member in ClosureOutcome} - {
        ClosureOutcome.PENDING.value
    }


def test_the_shared_predicate_is_a_function_and_not_a_condition_written_twice() -> None:
    """Two enforcement points import one callable. Asserted by calling it.

    ``workflow.transitions`` and ``closure.verification.require_verified`` both
    read it; a condition copied into each would be two conditions, and the one
    that drifts in the permissive direction is a gate somebody can route
    around.
    """
    assert closure_verification_passed(ssim_passed=True, perceptual_hash_matched=False) is True
    assert closure_verification_passed(ssim_passed=True, perceptual_hash_matched=True) is False
    assert closure_verification_passed(ssim_passed=None, perceptual_hash_matched=None) is False


# ---------------------------------------------------------------------------
# Permission
# ---------------------------------------------------------------------------


def test_the_new_permission_is_declared_audited_and_held_by_a_role() -> None:
    """All three, because any one of them missing is a route nobody can use.

    Audited because a verification is the decision that admits a closure: §6.1's
    "prove, don't log" applies to the act of accepting evidence at least as much
    as to the evidence.
    """
    assert perms.exists(PERMISSION)
    assert perms.get(PERMISSION).audited is True

    holders = [
        spec.code for spec in bootstrap.role_library()["tenant"] if PERMISSION in spec.permissions
    ]
    assert holders, "a permission no shipped role carries is a route no customer can reach"
    assert "department_head" in holders


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


def test_the_closure_policy_is_a_registered_body_model_and_a_baseline() -> None:
    """Baselined for the strongest reason any document has.

    A tenant with no closure policy reaches its first finished repair with no
    threshold, and both available non-answers are failures the product exists to
    prevent: refuse the closure, so no crew can finish anything; or close it
    unverified, which is the trust collapse with a photograph attached.
    """
    assert BODY_MODELS[PolicyKind.CLOSURE_POLICY] is ClosurePolicy
    assert baselines.has_baseline(PolicyKind.CLOSURE_POLICY)
    assert PolicyKind.CLOSURE_POLICY in baselines.SEEDED_KINDS
    assert isinstance(baselines.baseline_body(PolicyKind.CLOSURE_POLICY), ClosurePolicy)


def test_the_notification_chain_must_be_distinct_and_end_at_the_hop_that_cannot_fail() -> None:
    """Three refusals at authoring time, each with an operational consequence.

    An empty chain is a closure nobody is told about. A duplicated hop attempts
    the same dead transport twice and doubles a metric. A chain not ending at
    ``in_app`` can exhaust — and §21.1's guarantee is the in-app row, which is
    the only hop that cannot fail because it is the row itself.
    """
    assert ClosurePolicy().notification_channels[-1] is NotificationChannel.IN_APP

    for chain in ((), (NotificationChannel.PUSH,), (NotificationChannel.IN_APP,) * 2):
        with pytest.raises(ValueError):
            ClosurePolicy(notification_channels=chain)


def test_the_closure_policy_refuses_an_unknown_field() -> None:
    """A typo in a tenant's document is a rejected draft, not a silent default.

    ``ssim_treshold`` accepted and ignored would leave a city believing it had
    tightened a threshold it had not touched.
    """
    with pytest.raises(ValueError):
        ClosurePolicy(ssim_treshold=0.8)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def test_the_citizen_router_is_mounted_under_the_versioned_prefix() -> None:
    """Mounted, or the whole citizen half of §21.2 is unreachable.

    Read from the included router rather than from a flat path list, for the
    reason ``test_phase14_wiring`` gives: FastAPI wraps an included router and
    the wrapper carries no ``path``, so a test that looked for one would pass
    vacuously on an empty set.
    """
    from nemesis.api.v1 import api_v1
    from nemesis.api.v1.closures import router as closures_router

    included = [
        getattr(route, "original_router", None)
        for route in api_v1.routes  # type: ignore[attr-defined]
    ]
    assert any(router is closures_router for router in included), (
        "the citizen closure router is not mounted on /api/v1"
    )

    paths = {getattr(route, "path", None) for route in closures_router.routes}
    assert set(CITIZEN_ROUTES) <= paths


def test_the_operator_closure_routes_are_on_the_work_order_router() -> None:
    """The verification and the record, where an officer's other routes are.

    On the work-order router rather than the citizen one because they are
    operator surfaces with a declared permission — and because the thing they
    act on is the job, not the window.
    """
    from nemesis.api.v1.work_orders import router as work_orders_router

    paths = {getattr(route, "path", None) for route in work_orders_router.routes}
    assert set(OPERATOR_ROUTES) <= paths


def test_no_literal_closure_path_is_shadowed_by_an_earlier_parameterised_one() -> None:
    """The real invariant, rather than an ordering rule that reads like one.

    Starlette matches in registration order, and Phase 14 hit the consequence on
    the work-order router: ``/work-orders/unrouted`` registered after
    ``/work-orders/{work_order_id}`` is parsed as an id and 422s. The reflex is
    to assert "literals first", and on this router that assertion fails while
    nothing is wrong — ``/closures/notifications`` is registered *after*
    ``/closures/{confirmation_id}/response``, and the two cannot collide because
    they have different segment counts.

    So the test is the condition the reflex approximates: for every literal
    path, no earlier-registered path with the same number of segments would also
    match it. That catches the Phase 14 defect, permits this router's order, and
    keeps working when a route is added at the end of the file, which is where
    routes get added.
    """
    from nemesis.api.v1.closures import router as closures_router

    paths = [str(getattr(route, "path", "")) for route in closures_router.routes]

    def matches(pattern: str, literal: str) -> bool:
        left, right = pattern.strip("/").split("/"), literal.strip("/").split("/")
        if len(left) != len(right):
            return False
        return all(
            part.startswith("{") or part == actual for part, actual in zip(left, right, strict=True)
        )

    for index, literal in enumerate(paths):
        if "{" in literal:
            continue
        shadowed = [earlier for earlier in paths[:index] if matches(earlier, literal)]
        assert not shadowed, f"{literal} is registered after {shadowed}, which would match it first"


def test_the_citizen_routes_declare_no_operator_permission() -> None:
    """They cannot: there is no operator behind them.

    §22.1 collects no citizen accounts, so authorisation on these routes is
    possession of the device fingerprint the report was filed with — which is a
    weak bearer identity, is documented as one in ``api/v1/closures.py``, and is
    why none of them exposes anything an operator route does not already serve
    to the device that filed the report. A ``requires(...)`` dependency here
    would be a permission no citizen can hold, i.e. a dead route.
    """
    from nemesis.api.v1.closures import router as closures_router

    for route in closures_router.routes:
        assert "requires" not in repr(getattr(route, "dependencies", ()))


# ---------------------------------------------------------------------------
# Metrics and the worker
# ---------------------------------------------------------------------------


def test_the_new_metric_families_exist_with_bounded_labels() -> None:
    """Three families, and every label a closed vocabulary.

    ``result`` on the verification counter is the field an operator groups by in
    week one to answer the only question this loop raises — are crews submitting
    the same photograph twice, or photographing unrepaired roads — so an
    unbounded value there would be both a cardinality problem and a useless
    graph.
    """
    assert metrics.closure_verifications_total._labelnames == ("result",)
    assert metrics.closure_confirmations_total._labelnames == ("outcome",)
    assert metrics.closure_notification_attempts_total._labelnames == ("channel", "result")


def test_the_sweep_is_on_the_beat_schedule_and_its_module_is_imported() -> None:
    """Both, or §21.2's "no response" branch never runs.

    A Beat entry naming a task the worker does not import is a scheduled
    ``KeyError`` every five minutes, and the symptom — windows that never close
    — looks like a product decision rather than a missing import.
    """
    from nemesis.worker.celery_app import TASK_MODULES, celery_app

    assert "nemesis.closure.tasks" in TASK_MODULES
    entry = celery_app.conf.beat_schedule["sweep-closure-confirmations"]
    assert entry["task"] == "nemesis.closure.sweep_confirmations"
    assert entry["schedule"] == 300.0


def test_the_notification_states_and_channels_are_closed_sets() -> None:
    """The model's CHECK constraints are generated from these enums.

    Listed here so that adding a member is visibly a migration: the constraints
    restate the values as SQL text, and a new enum member with no migration is a
    row the database refuses for a reason the application cannot explain.
    """
    assert {member.value for member in NotificationState} == {
        "pending",
        "delivered",
        "exhausted",
    }
    assert {member.value for member in NotificationChannel} == {"push", "sms", "in_app"}
    assert {member.value for member in ClosureOutcome} == {
        "pending",
        "confirmed",
        "auto_confirmed",
        "disputed",
        "superseded",
    }


def test_the_migrations_restated_vocabularies_match_the_enums() -> None:
    """**The one kind of drift a passing migration hides.**

    A migration cannot import the application — it has to run against a
    checkout older than the code — so it restates the three vocabularies as SQL
    string literals. A member added to an enum without editing the migration
    leaves a database whose CHECK constraint is narrower than the application's
    model: every insert of the new value fails in production and nowhere else,
    because the test database is built by the same migration.

    So the literals are parsed back out of the migration's source and compared.

    The path is resolved from the installed ``nemesis`` package rather than from
    the repository root, deliberately: ``alembic/`` sits beside the package and
    *is* mounted into the api container, so unlike the two script tests this one
    runs everywhere the suite runs. A drift check that skipped in CI's own
    container would be a check in name only.
    """
    import nemesis

    migration = (
        Path(nemesis.__file__).resolve().parent.parent
        / "alembic"
        / "versions"
        / "20261204_1445_phase_15_closure_loop.py"
    )
    if not migration.exists():  # pragma: no cover - partial checkout
        pytest.skip(f"{migration} is not in this checkout")

    source = migration.read_text(encoding="utf-8")

    def restated(name: str) -> set[str]:
        # The migration holds each vocabulary as one double-quoted string of
        # single-quoted SQL literals — ``_OUTCOMES = "'pending', 'confirmed', …"``
        # — because that is the form ``create_check_constraint`` wants. So the
        # values are pulled out by the quoting, not by splitting on commas.
        line = next(line for line in source.splitlines() if line.startswith(f"_{name} = "))
        return set(re.findall(r"'([a-z_]+)'", line))

    assert restated("OUTCOMES") == {member.value for member in ClosureOutcome}
    assert restated("CHANNELS") == {member.value for member in NotificationChannel}
    assert restated("STATES") == {member.value for member in NotificationState}


# ---------------------------------------------------------------------------
# The static gate
# ---------------------------------------------------------------------------


def test_the_closure_verdict_has_one_appender_and_one_writer() -> None:
    """**Phase 15's gate, statically**, run from inside the suite where it can be.

    Skips in the api container, which mounts ``./backend`` and not ``scripts/``.
    See the module docstring: ``nem check`` is the path that always runs it.
    """
    script = ROOT / "scripts" / "check_closure_verification.py"
    if not script.exists():  # pragma: no cover - only from a partial checkout
        pytest.skip(f"{script} is not in this checkout")

    completed = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
