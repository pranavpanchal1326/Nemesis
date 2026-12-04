"""Phase 12 gate — §13 severity, §15.2 routing, §27.2 SLA.

Four clauses, from `docs/PHASES.md`:

1. Any scored complaint reproduces its score from its logged breakdown alone,
   proven by a property test over random inputs.
2. A policy version change never mutates previously scored complaints.
3. SLA escalation fires within one sweep interval of the deadline,
   clock-controlled.
4. Holiday and monsoon windows measurably shift deadlines as configured.

**Unlike Phase 10's gate, none of these is a published number** — every one is a
property of code, so every one is proven by a test rather than by reproducing a
report. That makes this gate's job narrower and one specific failure mode much
more dangerous: a gate that runs `pytest -k something` and passes when the test
has been renamed away is a receipt for work that is no longer being checked.

So each clause names **exact test node ids**. `pytest` given a node id that does
not exist exits non-zero with "no tests ran", which fails the clause — and the
collected count is checked as well, because Phase 13's gate records that *a
pytest run which silently selects nothing exits 0*. Deleting or renaming one of
these tests therefore breaks the gate, which is the point: the clause is the
test, so the clause should not be able to outlive it.

Clause 3 additionally reads the **Beat schedule**, because "within one sweep
interval" is a claim about a number that lives in the worker config and not in
any test. A test standing one interval past a deadline proves nothing about a
deployment whose sweep is scheduled hourly, or not at all.

**There is a fifth section and it is deliberately not a clause.** The four
clauses above are PHASES.md's gate, verbatim, and B-12.4 — OSM road-class and
POI-proximity enrichment — is a *ship line* rather than a gate clause. It is
checked here anyway, by node id and by reading the warmer out of the running
image, because it is the single item this phase was held open on for a month:
the gate passed 4/4 while two of §13.1's four components were unmeasurable, and
"the phase is closed now" should not rest on somebody's prose. It is reported
under its own heading so a reader can tell the gate from the ship line, and a
failure here fails the run — a phase whose last ship line has quietly stopped
working is not a closed phase.

Standard library only, so this runs on a bare interpreter. Exit 0 clean, 1 on
any failure.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ("docker", "compose")

OK, FAIL = "[ OK ]", "[FAIL]"

#: The Beat interval the gate's "one sweep interval" claim is measured against.
#: Duplicated from `worker/celery_app.py` on purpose, like every other gate here:
#: a gate that imported the number it checks would agree with it by construction.
EXPECTED_SWEEP_SECONDS = 60.0
SWEEP_TASK = "nemesis.sla.sweep_escalations"

#: B-12.4's warmer. Nothing else ever fills the OSM cache, so an unregistered
#: task means two §13.1 components stay absent forever — which is
#: indistinguishable from the documented cold-start state and would therefore
#: never be noticed. No interval is asserted: unlike the SLA sweep, no clause
#: is measured against it, and pinning a number the phase does not promise
#: would be a gate inventing its own requirement.
WARM_TASK = "nemesis.enrichment.warm_osm_cache"

#: Clause → the tests that *are* that clause. Node ids rather than `-k`
#: expressions: a pattern silently matches nothing after a rename, a node id
#: fails loudly.
CLAUSE_TESTS: dict[str, tuple[str, ...]] = {
    "clause 1 — a score reproduces from its logged breakdown alone": (
        "tests/test_severity_score.py::test_every_score_reproduces_from_its_own_breakdown",
        "tests/test_severity_score.py::test_reproduce_reads_nothing_but_the_mapping",
        "tests/test_severity_score.py::test_a_breakdown_missing_a_term_raises_rather_than_guessing",
        "tests/test_severity_stage.py::test_a_scored_complaint_records_a_reproducible_breakdown",
    ),
    "clause 2 — a policy change never mutates a recorded score": (
        "tests/test_severity_stage.py::test_activating_a_new_rubric_does_not_change_an_existing_score",
        # The pair matters: immutability alone would be satisfied by scoring
        # having quietly stopped working, so the gate also requires that a
        # retune *does* change the next complaint.
        "tests/test_severity_stage.py::test_a_retune_changes_the_next_complaint_and_only_the_next",
    ),
    "clause 3 — escalation fires within one sweep interval, clock-controlled": (
        "tests/test_sla.py::test_a_breach_escalates_within_one_sweep_interval",
        # And the negative, without which the above would pass against a sweep
        # that escalates everything it can see.
        "tests/test_sla.py::test_nothing_escalates_before_its_warning_instant",
        "tests/test_sla.py::test_a_naive_clock_is_refused",
    ),
    "clause 4 — holiday and monsoon windows shift deadlines as configured": (
        "tests/test_sla.py::test_working_hours_push_a_deadline_past_the_weekend",
        "tests/test_sla.py::test_a_declared_holiday_moves_the_deadline_and_nothing_else_does",
        "tests/test_sla.py::test_a_monsoon_multiplier_stretches_the_budget_and_names_itself",
        # The baseline the other three are measured against: without it, "the
        # deadline moved" could be true of a calendar that does nothing right.
        "tests/test_sla.py::test_a_continuous_calendar_spends_the_budget_as_wall_clock",
    ),
}

#: B-12.4, the ship line this phase was held open on. Same node-id discipline as
#: the clauses above, for the same reason: these tests *are* the claim that two
#: of §13.1's four components are now measured rather than permanently absent.
SHIP_LINE_TESTS: tuple[str, ...] = (
    # Measured, when the cache can answer.
    "tests/test_osm_enrichment.py::test_a_nearby_arterial_road_is_measured_from_its_tag",
    "tests/test_osm_enrichment.py::test_the_severity_measurement_carries_the_geography_components",
    # Metres, not degrees. The one bug that would make every proximity score
    # wrong while every test about *shape* still passed.
    "tests/test_osm_enrichment.py::test_the_distance_is_in_metres_and_not_degrees",
    # The cold-start fallback the ship line asks for by name, which is also the
    # behaviour every score in this system had before B-12.4.
    "tests/test_osm_enrichment.py::test_an_uncached_square_is_requested_and_both_components_absent",
    "tests/test_osm_enrichment.py::test_the_severity_measurement_still_degrades_on_a_cold_cache",
    # The cache is local: a refresh replaces rather than merges, because OSM
    # edits delete things and a merged cache drifts one way forever.
    "tests/test_osm_warm.py::test_a_refresh_replaces_the_features_rather_than_adding_to_them",
    "tests/test_osm_warm.py::test_the_last_attempt_abandons_the_square",
)


def _report(passed: bool, label: str, detail: str = "") -> bool:
    marker = OK if passed else FAIL
    stream = sys.stdout if passed else sys.stderr
    suffix = f" - {detail}" if detail else ""
    stream.write(f"  {marker} {label}{suffix}\n")
    stream.flush()
    return passed


def ok(label: str, detail: str = "") -> bool:
    return _report(True, label, detail)


def fail(label: str, detail: str = "") -> bool:
    return _report(False, label, detail)


def heading(text: str) -> None:
    print(f"\n\033[1m{text}\033[0m\n")


def section(text: str) -> None:
    print(f"\n  {text}")


def _run(command: list[str]) -> tuple[int, str]:
    """Run a child process and capture its output as text, safely on Windows.

    ``encoding`` and ``errors`` are explicit for the reason ``gate_phase10``
    gives: the Windows console defaults to cp1252 and the captured output
    contains non-ASCII, so a default decode raises ``UnicodeDecodeError``
    *inside the gate that was reporting a failure*.
    """
    completed = subprocess.run(  # noqa: S603
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


def _pytest(node_ids: tuple[str, ...]) -> tuple[bool, str]:
    """Run exact node ids in the api container and require they collected.

    Two failure modes are distinguished because they mean different things. A
    non-zero exit is a test that ran and failed — the clause is broken. A zero
    exit with nothing collected is a node id that no longer exists — the clause's
    *evidence* is gone, which looks identical on a dashboard and is arguably
    worse, because nobody is watching any more.
    """
    code, output = _run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "-e",
            "NEMESIS_TEST_ADMIN_DSN=postgresql://nemesis:nemesis@postgres:5432/postgres",
            "api",
            "pytest",
            *node_ids,
            "-q",
            "--no-header",
            "--no-cov",
        ]
    )
    if code != 0:
        return False, output.strip()[-400:]
    if "no tests ran" in output or "%]" not in output:
        return False, f"no tests were collected for {', '.join(node_ids)}"
    return True, f"{len(node_ids)} test(s)"


def _beat_schedule() -> tuple[bool, str]:
    """Confirm the sweep is scheduled, and at the interval the clause assumes.

    Read out of the running image rather than out of the repository, so this
    checks the deployment and not the source — which is the distinction
    ``gate_phase13`` draws between its own clauses and the pytest suite's.
    """
    code, output = _run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "api",
            "python",
            "-c",
            (
                "import json; import nemesis.sla.tasks;"
                " from nemesis.worker.celery_app import celery_app as a;"
                " e = a.conf.beat_schedule.get('sweep-sla-escalations') or {};"
                " print(json.dumps({'task': e.get('task'),"
                " 'schedule': e.get('schedule'),"
                " 'registered': e.get('task') in a.tasks}))"
            ),
        ]
    )
    if code != 0:
        return False, output.strip()[-300:]
    try:
        entry = json.loads(output.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False, f"could not read the beat schedule: {output.strip()[-200:]}"

    if entry.get("task") != SWEEP_TASK:
        return False, f"no beat entry for {SWEEP_TASK}; found {entry.get('task')!r}"
    if not entry.get("registered"):
        # The exact failure `TASK_MODULES` exists to prevent: a beat entry whose
        # task module is never imported registers nothing and says nothing.
        return False, f"{SWEEP_TASK} is scheduled but not registered in this image"
    schedule = entry.get("schedule")
    if schedule != EXPECTED_SWEEP_SECONDS:
        return False, (
            f"the sweep is scheduled every {schedule}s but the clause is measured "
            f"against {EXPECTED_SWEEP_SECONDS}s; one of the two is wrong"
        )
    return True, f"{SWEEP_TASK} every {EXPECTED_SWEEP_SECONDS:.0f}s on the io queue"


def _warm_task_registered() -> tuple[bool, str]:
    """Confirm the OSM warmer is scheduled *and* registered in this image.

    Read out of the running image for the same reason the SLA schedule is: a
    beat entry naming a task whose module is never imported registers nothing
    and raises nothing, and here the symptom — a cache that never fills — is
    exactly what a young deployment looks like.
    """
    code, output = _run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "api",
            "python",
            "-c",
            (
                "import json; import nemesis.enrichment.tasks;"
                " from nemesis.worker.celery_app import celery_app as a;"
                " e = a.conf.beat_schedule.get('warm-osm-cache') or {};"
                " print(json.dumps({'task': e.get('task'),"
                " 'registered': e.get('task') in a.tasks}))"
            ),
        ]
    )
    if code != 0:
        return False, output.strip()[-300:]
    try:
        entry = json.loads(output.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False, f"could not read the beat schedule: {output.strip()[-200:]}"
    if entry.get("task") != WARM_TASK:
        return False, f"no beat entry for {WARM_TASK}; found {entry.get('task')!r}"
    if not entry.get("registered"):
        return False, f"{WARM_TASK} is scheduled but not registered in this image"
    return True, f"{WARM_TASK} scheduled and registered"


def main() -> int:
    heading("Phase 12 gate - severity, routing & SLA (S13, S15.2, S27.2)")
    failures: list[str] = []

    for label, node_ids in CLAUSE_TESTS.items():
        section(label)
        passed, detail = _pytest(node_ids)
        if passed:
            ok("the named tests ran and passed", detail)
        else:
            failures.append(label)
            fail("the clause did not hold", detail)

    section("clause 3 (deployment) - the sweep is actually scheduled")
    scheduled, detail = _beat_schedule()
    if scheduled:
        ok("the escalation sweep is registered and scheduled", detail)
    else:
        failures.append("the escalation sweep is not scheduled as the clause assumes")
        fail("the escalation sweep is not scheduled as the clause assumes", detail)

    section("ship line (not a clause) - B-12.4 OSM enrichment")
    enriched, detail = _pytest(SHIP_LINE_TESTS)
    if enriched:
        ok("road_class and poi_proximity are measured from the local cache", detail)
    else:
        failures.append("B-12.4 OSM enrichment")
        fail("the OSM enrichment ship line did not hold", detail)

    warm, detail = _warm_task_registered()
    if warm:
        ok("the cache warmer is registered and scheduled", detail)
    else:
        failures.append("B-12.4 cache warmer")
        fail("nothing in this image will ever fill the OSM cache", detail)

    print()
    if failures:
        fail(
            f"Phase 12 gate NOT met - {len(failures)} clause(s) failed",
            "; ".join(failures),
        )
        sys.stderr.write(
            "\n      Each clause above names exact test node ids. A failure is either\n"
            "      a real regression or a test that has been renamed away - and the\n"
            "      second is the one to check first, because a clause whose evidence\n"
            "      has been deleted looks identical to one that still holds.\n"
            "\n      The four clauses and the B-12.4 ship line are reported\n"
            "      separately above on purpose: a clause failure is a regression in\n"
            "      the gate PHASES.md wrote, while a ship-line failure means the\n"
            "      enrichment this phase was held open for has stopped working and\n"
            "      every score has quietly lost two of §13.1's four components.\n"
        )
        return 1

    ok("Phase 12 gate met", "all four clauses, against the running stack.")
    sys.stdout.write(
        "\n      B-12.4 and B-12.10 were the two items this phase stayed open for\n"
        "      and both are closed: S12.5's re-score trigger is a Beat sweep with\n"
        "      its own idempotency key, and S13.1's road_class and poi_proximity\n"
        "      are measured from a local OSM cache.\n"
        "\n      What the gate still does NOT cover: visual_damage remains a proxy\n"
        "      for severity (it reads classification confidence, which measures\n"
        "      what the defect is rather than how bad it is - S13.2 authorises\n"
        "      this and `severity/measure.py` names it), and an uncached area\n"
        "      legitimately scores on two components until the warmer reaches it.\n"
        "      Neither is a failure; both are documented degradations that every\n"
        "      affected event declares in missing_components.\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
