"""Phase 14's wiring, and the claims that are only true if something is registered.

A module can be perfect and unreachable. These are the connections between
§15's workflow package and the rest of the system, each one a single call or a
single table row that nothing else would notice the absence of:

- the five new event types are **in the registry**, so a replay can read them
  back and ``schema_lock.json`` fingerprints them;
- the six new permissions are **in the vocabulary** and **held by a shipped
  role**, because a permission no role carries is a route no customer can reach;
- ``assignment_policy`` is **baselined**, so a tenant can dispatch to a
  contractor before anybody has authored a formula;
- the router is **mounted**, and every one of its routes declares a permission;
- the new metric families exist with the labels the dashboards name;
- ``scripts/check_work_order_status.py`` **passes**, which is how gate clause 3's
  static half is asserted from inside the suite as well as in CI.

The last one deserves a word, including about what it does *not* do. A gate
clause enforced only by a CI step is a clause that can be dropped from the
pipeline without anybody finding out, so the script is run here too. But the api
container mounts only ``./backend`` — ``scripts/`` is not in it — so inside the
container this test **skips**, exactly as ``check_media_redaction``'s comment in
``tasks.py`` describes for the same reason. It runs when the suite runs against a
full checkout, and ``nem check`` is the path that always enforces it. Saying that
plainly is better than implying a guarantee that stops at a volume mount.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from nemesis.domain.lifecycle import (
    WORK_ORDER_TRANSITIONS,
    MilestoneStage,
    WorkOrderAction,
    WorkOrderStatus,
)
from nemesis.events import catalog, registry
from nemesis.identity import bootstrap
from nemesis.identity import permissions as perms
from nemesis.observability import metrics
from nemesis.policy import baselines
from nemesis.policy.documents import BODY_MODELS, AssignmentPolicy, PolicyKind
from nemesis.workflow import queue, views

#: Repository root, found from this file rather than from the working directory:
#: pytest may be invoked from anywhere, and a check that silently did not run
#: because a relative path missed would be worse than no check.
ROOT = Path(__file__).resolve().parents[2]

PHASE_14_EVENTS = (
    "work_order_transitioned",
    "budget_allocated",
    "budget_spent",
    "milestone_evidence_uploaded",
    "fund_release_simulated",
)

PHASE_14_PERMISSIONS = (
    "work_orders:read",
    "work_orders:transition",
    "work_orders:assign",
    "work_orders:budget",
    "work_orders:evidence",
    "work_orders:release_funds",
)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event_type", PHASE_14_EVENTS)
def test_each_new_event_type_is_registered_with_a_payload_model(event_type: str) -> None:
    """Registered, or a replay cannot read it back.

    An appended event whose type the registry does not know is a row the
    projection rebuild skips — the status would then be whatever the last
    *known* event said, which is a silent divergence between the log and the
    board.
    """
    version = registry.latest_version(event_type)
    assert version >= 1
    assert registry.get_registered(event_type, version).model is not None
    assert registry.entity_type_of(event_type) == "work_order"
    assert event_type not in catalog.DEFERRED_EVENT_TYPES


def test_no_phase_14_event_type_is_still_listed_as_deferred() -> None:
    """The catalog's deferred list is a promise, and it has to be kept current.

    Three of these types were declared deferred when the catalog was written.
    Leaving them there after implementing them would make the one honest
    inventory of what this system records say the opposite of the truth.
    """
    assert not set(PHASE_14_EVENTS) & set(catalog.DEFERRED_EVENT_TYPES)


def test_a_transition_payload_is_validated_against_the_state_machine() -> None:
    """The event refuses a triple the table does not declare.

    Validation at the catalog rather than only in the service, because the
    service is one writer and the event store is the floor: an appended
    ``(close, created, closed)`` would be an un-replayable fact about a job
    that was never started.
    """
    legal = {
        "action": WorkOrderAction.START.value,
        "from_status": WorkOrderStatus.ASSIGNED.value,
        "to_status": WorkOrderStatus.IN_PROGRESS.value,
        "reason": None,
        "actor_id": None,
        "actor_label": "crew",
    }
    registry.validate_payload("work_order_transitioned", 1, legal)

    with pytest.raises(ValueError):
        registry.validate_payload(
            "work_order_transitioned",
            1,
            {**legal, "to_status": WorkOrderStatus.CLOSED.value},
        )


def test_the_fund_release_event_is_named_for_what_it_is() -> None:
    """§44's honesty requirement, in the one place a reader cannot miss it.

    A system with no disbursement path must not record ``funds_released``. The
    name is the label, and a rename would make every stored event say something
    the code cannot do.
    """
    assert "fund_release_simulated" in PHASE_14_EVENTS
    registered = {entry.event_type for entry in registry.registered_events()}
    assert "fund_release_simulated" in registered
    assert not registered & {"funds_released", "payment_made", "funds_disbursed"}


# ---------------------------------------------------------------------------
# Permissions and roles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("permission", PHASE_14_PERMISSIONS)
def test_each_new_permission_is_declared_in_the_vocabulary(permission: str) -> None:
    assert perms.exists(permission), permission
    assert perms.get(permission).resource_kind == "work_order"


def test_every_work_order_permission_but_read_is_audited() -> None:
    """Reading a board is not an event; dispatching, costing and releasing are.

    Auditing reads as well would make the decision log a web-server access log
    and bury the six decisions a year somebody actually has to answer for.
    """
    assert perms.get("work_orders:read").audited is False
    for permission in PHASE_14_PERMISSIONS[1:]:
        assert perms.get(permission).audited is True, permission


@pytest.mark.parametrize("permission", PHASE_14_PERMISSIONS)
def test_each_new_permission_is_held_by_at_least_one_shipped_role(permission: str) -> None:
    """**A permission no role carries is a route no customer can reach.**

    The module can be correct, the route mounted, the migration applied — and
    every request 403s because the shipped library was never extended. Nothing
    else in the suite notices, because every other test grants permissions
    explicitly.
    """
    held = {
        spec.code for spec in bootstrap.role_library()["tenant"] if permission in spec.permissions
    }
    assert held, f"no shipped tenant role holds {permission}"


def test_the_dispatch_and_release_authorities_are_not_bundled_into_every_role() -> None:
    """Separation of duties, asserted rather than assumed.

    A tenant administrator configures the system; they do not choose which firm
    gets the work, and they do not approve a release. If they did, the
    distribution report's "who decided this" would have one answer for every
    tenant and §15.3's audit would be pointing at the wrong person.
    """
    library = {spec.code: set(spec.permissions) for spec in bootstrap.role_library()["tenant"]}
    assert "work_orders:read" in library["tenant_admin"]
    assert "work_orders:assign" not in library["tenant_admin"]
    assert "work_orders:release_funds" not in library["tenant_admin"]
    # Field staff attach evidence to the job they are doing; they do not close
    # it, which would be the crew verifying its own work.
    assert "work_orders:evidence" in library["field_staff"]
    assert "work_orders:transition" not in library["field_staff"]
    # A contractor sees their own work and evidences it. Nothing else.
    assert (
        library["contractor_lead"]
        & {
            "work_orders:assign",
            "work_orders:budget",
            "work_orders:release_funds",
        }
        == set()
    )


def test_no_tenant_role_holds_a_platform_permission_after_the_phase_14_edit() -> None:
    """The library was edited by hand; the invariant is re-checked by hand too."""
    for spec in bootstrap.role_library()["tenant"]:
        assert not set(spec.permissions) & perms.PLATFORM_PERMISSIONS, spec.code


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


def test_the_assignment_policy_is_a_registered_body_model_and_a_baseline() -> None:
    """Baselined, so a tenant can dispatch before authoring a formula.

    The alternative is a tenant that cannot assign to a contractor until
    somebody has drafted, reviewed, approved and activated a weighting — which
    is a configuration gate in front of ordinary work, and the kind of thing
    that gets solved by hardcoding ``0.6`` somewhere.
    """
    assert BODY_MODELS[PolicyKind.ASSIGNMENT_POLICY] is AssignmentPolicy
    assert PolicyKind.ASSIGNMENT_POLICY in baselines.SEEDED_KINDS
    seeded = baselines.baseline_body(PolicyKind.ASSIGNMENT_POLICY)
    assert isinstance(seeded, AssignmentPolicy)


def test_the_ranking_weights_have_to_sum_to_one() -> None:
    """Otherwise two tenants' scores are not comparable and neither is bounded.

    §17's favouritism audit reads a mean selection rank across tenants in the
    same dashboard; a score that could reach 1.4 in one tenant would make that
    column meaningless.
    """
    AssignmentPolicy(workload_weight=0.25, rating_weight=0.75)
    with pytest.raises(ValueError):
        AssignmentPolicy(workload_weight=0.5, rating_weight=0.9)


def test_the_assignment_policy_refuses_an_unknown_field() -> None:
    """``extra="forbid"`` on every policy body, for the reason ``PolicyBody`` gives.

    A misspelled key in an activated document would be a knob that silently did
    nothing, and the tenant would have no way to tell that from a knob that did
    nothing because the formula ignores it.
    """
    with pytest.raises(ValueError):
        AssignmentPolicy.model_validate({"workload_wieght": 0.5})


# ---------------------------------------------------------------------------
# The router
# ---------------------------------------------------------------------------


def test_the_work_order_router_is_mounted_under_the_versioned_prefix() -> None:
    """Mounted, or the whole phase is unreachable and every other test still passes.

    Read from the included router rather than from a flat path list: FastAPI
    wraps an included router and the wrapper carries no ``path``, so a test that
    looked for one would pass vacuously on an empty set.
    """
    from nemesis.api.v1 import api_v1
    from nemesis.api.v1.work_orders import router as work_orders_router

    included = [
        getattr(route, "original_router", None)
        for route in api_v1.routes  # type: ignore[attr-defined]
    ]
    assert any(router is work_orders_router for router in included), (
        "the work-order router is not mounted on /api/v1"
    )

    paths = {getattr(route, "path", None) for route in work_orders_router.routes}
    assert "/work-orders" in paths
    assert "/work-orders/{work_order_id}" in paths
    assert "/work-orders/bulk/transitions" in paths
    assert "/work-orders/assignment-distribution" in paths


def test_the_literal_paths_are_registered_before_the_parameterised_one() -> None:
    """Or ``/work-orders/unrouted`` is parsed as a work-order id and 422s.

    Order-dependent routing is the kind of defect that is obvious once seen and
    invisible in review, so it is asserted rather than remembered.
    """
    from nemesis.api.v1.work_orders import router as work_orders_router

    ordered = [getattr(route, "path", "") for route in work_orders_router.routes]
    parameterised = ordered.index("/work-orders/{work_order_id}")
    for literal in (
        "/work-orders/unrouted",
        "/work-orders/assignment-distribution",
        "/work-orders/views",
        "/work-orders/bulk/transitions",
    ):
        assert ordered.index(literal) < parameterised, literal


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def test_the_new_metric_families_exist_with_bounded_labels() -> None:
    """Named here because a dashboard panel names them.

    And the label sets are asserted because that is the cardinality decision:
    ``work_order_assignments_total`` is labelled by assignee *type* and not by
    contractor, because a per-contractor counter grows the series count with the
    customer's supplier list and the distribution report already answers that
    question from the log.
    """
    assert metrics.work_order_transitions_total._labelnames == ("action", "to_status")
    assert metrics.work_order_assignments_total._labelnames == ("assignee_type",)
    assert metrics.work_order_budget_entries_total._labelnames == ("kind",)
    assert metrics.milestone_evidence_total._labelnames == ("stage",)
    assert metrics.rate_card_deviations_total._labelnames == ()
    assert metrics.fund_releases_simulated_total._labelnames == ()
    assert metrics.contractor_selection_rank._upper_bounds


def test_every_transition_label_value_comes_from_a_declared_vocabulary() -> None:
    """The two label values are enum members, so the series count is bounded.

    Seven actions and six statuses is at most forty-two series, and in practice
    the table allows eight pairs. A free-text label here would be unbounded by
    whatever a caller sent.
    """
    actions = {action.value for action in WorkOrderAction}
    statuses = {status.value for status in WorkOrderStatus}
    pairs = {
        (action.value, destination) for action, (_, destination) in WORK_ORDER_TRANSITIONS.items()
    }
    assert len(pairs) == len(WORK_ORDER_TRANSITIONS)
    assert {action for action, _ in pairs} <= actions
    assert {destination for _, destination in pairs} <= statuses


def test_the_milestone_stage_label_is_a_closed_set() -> None:
    assert {stage.value for stage in MilestoneStage} == {"start", "mid", "complete"}


# ---------------------------------------------------------------------------
# The gate clause that is a script
# ---------------------------------------------------------------------------


def test_nothing_outside_the_projection_writer_sets_a_work_order_status() -> None:
    """**Gate clause 3's static half, run from inside the suite where it can be.**

    Skips in the api container, which mounts ``./backend`` and not ``scripts/``.
    See the module docstring: ``nem check`` is the path that always runs it, and
    this is the path that catches it before a commit when the suite is run
    against a full checkout.
    """
    script = ROOT / "scripts" / "check_work_order_status.py"
    if not script.exists():  # pragma: no cover - only when run from a partial checkout
        pytest.skip(f"{script} is not in this checkout")

    completed = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_the_saved_view_vocabulary_still_matches_the_queue() -> None:
    """A second home for ``test_workflow_views``'s drift check.

    Here because this file is where somebody looks after adding a queue filter,
    and the failure it catches — a view that silently filters nothing — is
    invisible until a user trusts it.
    """
    import inspect

    plumbing = {
        "session",
        "tenant_id",
        "sort",
        "limit",
        "offset",
        "now",
        "condition",
        "open_only",
    }
    assert (
        set(views.ALLOWED_FILTERS) == set(inspect.signature(queue.list_queue).parameters) - plumbing
    )
