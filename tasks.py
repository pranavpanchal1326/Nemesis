#!/usr/bin/env python3
"""NEMESIS task runner.

Pure standard library, no install step. `make` is not present on Windows and
`just`/`task` would be another prerequisite between a new contributor and a
working checkout — the point of this file is that `git clone` is the only setup.

    ./nem <task>        (bash / git-bash)
    nem <task>          (cmd / PowerShell)
    python tasks.py <task>

`nem help` lists everything.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).parent.resolve()


def _init_console() -> tuple[str, str, str]:
    """Return (ok, fail, rule) glyphs the current console can actually encode.

    The Windows console defaults to cp1252, which cannot encode U+2713. Left
    unhandled, the task runner crashes on its own success message — so try UTF-8
    first and fall back to ASCII rather than assuming a modern terminal.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError):
            pass

    encoding = (getattr(sys.stdout, "encoding", "") or "").lower()
    if "utf" in encoding:
        return "✓", "✗", "━"
    return "OK", "XX", "-"


OK, FAIL, RULE = _init_console()

# Executed inside the api container: it has the dev toolchain and the same
# interpreter and dependency set as production, so a green local run means the
# same thing a green CI run does.
COMPOSE = ["docker", "compose"]
IN_API = [*COMPOSE, "exec", "-T", "api"]
TEST_DSN = "NEMESIS_TEST_ADMIN_DSN=postgresql://nemesis:nemesis@postgres:5432/postgres"

#: Where the api answers from the host. The gate tasks poll ``/ready`` here
#: before handing over to their scripts; both of them referred to this name
#: before it existed, which is a NameError nobody saw because the tasks are run
#: by hand after ``nem up``.
API_BASE = "http://localhost:8000"

_TASKS: dict[str, tuple[str, Callable[[list[str]], int]]] = {}


def task(name: str, description: str) -> Callable[..., Callable[[list[str]], int]]:
    def decorator(fn: Callable[[list[str]], int]) -> Callable[[list[str]], int]:
        _TASKS[name] = (description, fn)
        return fn

    return decorator


def run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> int:
    printable = " ".join(cmd)
    print(f"\033[36m→ {printable}\033[0m", flush=True)
    result = subprocess.run(cmd, cwd=cwd or ROOT, env=env)
    if check and result.returncode != 0:
        print(f"\033[31m{FAIL} failed ({result.returncode}): {printable}\033[0m", file=sys.stderr)
    return result.returncode


def _fetch(url: str, *, timeout: float = 5.0, auth: tuple[str, str] | None = None) -> str | None:
    """GET a URL, returning None on any failure.

    Deliberately swallowing: every caller is polling a service that is expected
    to be unavailable for the first few seconds, and a traceback per attempt
    would bury the one line that matters.
    """
    request = urllib.request.Request(url)
    if auth is not None:
        import base64

        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        request.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body: str = response.read().decode("utf-8", "replace")
            return body
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


def _poll(label: str, url: str, predicate: Callable[[str], bool], *, seconds: int = 90) -> bool:
    """Poll until `predicate` accepts the response body, or time out."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        body = _fetch(url)
        if body is not None and predicate(body):
            print(f"  \033[32m{OK}\033[0m {label}")
            return True
        time.sleep(3)
    print(f"  \033[31m{FAIL}\033[0m {label} (timed out after {seconds}s)", file=sys.stderr)
    return False


def run_all(steps: list[tuple[str, list[str]]]) -> int:
    """Run every step even if one fails, then report a combined result.

    Stopping at the first failure hides the other three problems and turns one
    fix-and-rerun cycle into four.
    """
    failures: list[str] = []
    for label, cmd in steps:
        print(f"\n\033[1m{RULE}{RULE} {label}\033[0m")
        if run(cmd, check=False) != 0:
            failures.append(label)

    print()
    if failures:
        for label in failures:
            print(f"\033[31m{FAIL} {label}\033[0m")
        return 1
    print(f"\033[32m{OK} all checks passed\033[0m")
    return 0


# --------------------------------------------------------------------------
# Stack lifecycle
# --------------------------------------------------------------------------


@task("up", "Build and start the full stack, waiting until every service is healthy")
def _up(_: list[str]) -> int:
    if run([*COMPOSE, "up", "-d", "--build"]) != 0:
        return 1
    return _wait([])


@task("down", "Stop the stack (volumes preserved)")
def _down(_: list[str]) -> int:
    return run([*COMPOSE, "down"])


@task("nuke", "Stop the stack and DELETE all volumes (destroys local data)")
def _nuke(_: list[str]) -> int:
    print("\033[33mThis deletes the database, uploads, and cached model weights.\033[0m")
    if input("Type 'destroy' to confirm: ").strip() != "destroy":
        print("aborted")
        return 1
    return run([*COMPOSE, "down", "-v"])


@task("wait", "Block until every service reports healthy")
def _wait(_: list[str]) -> int:
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        out = subprocess.run(
            [*COMPOSE, "ps", "--format", "{{.Service}}:{{.Health}}"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        states = [line for line in out.stdout.strip().splitlines() if line]
        if states and not any("starting" in s for s in states):
            # A service with no healthcheck reports an EMPTY health field, which
            # is not the same as unhealthy — the collector image is distroless
            # and has no shell to probe with, by design. Treating "not asserted"
            # as "failing" would make `nem wait` fail on a working stack.
            unasserted = [s for s in states if s.endswith(":")]
            unhealthy = [s for s in states if "healthy" not in s and not s.endswith(":")]
            if unhealthy:
                print(f"\033[31m{FAIL} unhealthy: {', '.join(unhealthy)}\033[0m", file=sys.stderr)
                return 1
            print(f"\033[32m{OK} healthy: {' '.join(s for s in states if s not in unasserted)}\033[0m")
            if unasserted:
                names = ", ".join(s.rstrip(":") for s in unasserted)
                print(f"\033[33m·  no healthcheck declared: {names}\033[0m")
            return 0
        time.sleep(3)
    print(f"\033[31m{FAIL} timed out waiting for health\033[0m", file=sys.stderr)
    return 1


@task("logs", "Tail service logs — `nem logs worker-ml`")
def _logs(args: list[str]) -> int:
    return run([*COMPOSE, "logs", "-f", "--tail=100", *args])


@task("shell", "Open a shell in a service — `nem shell worker-ml`")
def _shell(args: list[str]) -> int:
    return run([*COMPOSE, "exec", args[0] if args else "api", "bash"])


@task("psql", "Open psql against the local database")
def _psql(_: list[str]) -> int:
    return run([*COMPOSE, "exec", "postgres", "psql", "-U", "nemesis", "-d", "nemesis"])


# --------------------------------------------------------------------------
# Quality gates
# --------------------------------------------------------------------------


@task("lint", "Run ruff check")
def _lint(_: list[str]) -> int:
    return run([*IN_API, "ruff", "check", "."])


@task("format", "Apply ruff formatting and import sorting")
def _format(_: list[str]) -> int:
    rc = run([*IN_API, "ruff", "check", "--fix", "."], check=False)
    return run([*IN_API, "ruff", "format", "."]) or rc


@task("types", "Run mypy in strict mode")
def _types(_: list[str]) -> int:
    return run([*IN_API, "mypy", "nemesis"])


@task("test", "Run the test suite with coverage")
def _test(args: list[str]) -> int:
    return run([*COMPOSE, "exec", "-T", "-e", TEST_DSN, "api", "pytest", *args])


@task("check", "Run every quality gate — the same set CI runs")
def _check(_: list[str]) -> int:
    return run_all(
        [
            ("lint", [*IN_API, "ruff", "check", "."]),
            ("format", [*IN_API, "ruff", "format", "--check", "."]),
            ("types", [*IN_API, "mypy", "nemesis"]),
            ("test", [*COMPOSE, "exec", "-T", "-e", TEST_DSN, "api", "pytest", "--cov"]),
            ("migrations", [*IN_API, "alembic", "check"]),
            # Phase 4. In the container rather than host-side: the checker
            # constructs the app to read the contract the code actually serves,
            # which needs the full dependency set. Same split the event schema
            # fingerprint check already uses.
            ("api contract", [*IN_API, "python", "-m", "nemesis.api.contract"]),
            # Track E's Law 2: no screen is built against a shape the frontend
            # invented. That is only enforceable if the schema the client
            # generates from is the schema the code serves — so a drifted
            # openapi.json fails here, next to the contract lock it sits beside.
            ("openapi document", [*IN_API, "python", "-m", "nemesis.api.openapi_export", "--check"]),
            # Host-side and dependency-free, so they run even when the stack is
            # down — and they fail for reasons that are cheap to fix.
            ("runbooks", [sys.executable, "scripts/check_runbooks.py"]),
            ("parity", [sys.executable, "scripts/check_env_parity.py"]),
            ("dependency locks", [sys.executable, "scripts/check_dependency_locks.py"]),
            ("observability", [sys.executable, "scripts/check_observability.py"]),
            # Phase 2 gates. `tenant scoping` and `event catalog` are host-side
            # AST checks; the schema *fingerprint* half needs Pydantic and
            # therefore lives in the test suite above (test_event_registry.py),
            # because the api container mounts only ./backend and cannot read
            # the blueprint that the catalog check parses.
            ("tenant scoping", [sys.executable, "scripts/check_tenant_scoping.py"]),
            ("event catalog", [sys.executable, "scripts/check_event_catalog.py"]),
            # Phase 5 gate clause 2: no domain module contains a category, role,
            # ward, or language literal. Host-side AST, same as the two above.
            ("domain literals", [sys.executable, "scripts/check_domain_literals.py"]),
            # Phase 13 gate clause 2: an endpoint without a declared permission
            # fails the build. Host-side AST for the same reason the three above
            # are — it reads the route decorators and the permission registry as
            # *source*, so it runs with the stack down and cannot be fooled by an
            # app that happens to import.
            (
                "endpoint permissions",
                [sys.executable, "scripts/check_endpoint_permissions.py"],
            ),
            # Phase 14 gate clause 3: every workflow transition is an event and
            # no status is directly editable. The dynamic half is the state
            # machine in nemesis/workflow/transitions.py; this is the half that
            # proves no *other* path exists, which no runtime test can — a test
            # only exercises code that is called, and the defect here is a code
            # path somebody adds.
            (
                "work order status",
                [sys.executable, "scripts/check_work_order_status.py"],
            ),
            # Phase 15's gate, statically. The verdict that opens the state
            # machine's `close` has one appender and one writer, and §21.3's
            # streak is not wired into anything that decides what gets worked on
            # first. All three are absences, so none of them is testable at
            # runtime — see that script's docstring for the three ways a
            # verified closure stops meaning anything.
            (
                "closure verification",
                [sys.executable, "scripts/check_closure_verification.py"],
            ),
            # Phase 8 gate clause 2: no code path can persist or serve an
            # unblurred image (§22.1). Host-side because `scripts/` is not
            # mounted into the api container — which is also why that script
            # self-tests its own rules before it scans, rather than relying on a
            # pytest that would be skipped in exactly this environment.
            ("media redaction", [sys.executable, "scripts/check_media_redaction.py"]),
            # The text curves a new city is given are the ones the published F1
            # was measured with. Host-side because `docs/` is not mounted into
            # the api container, and model-free because CI has no weights: the
            # half that needs the encoder is `nem f1` itself.
            (
                "perception calibration",
                [sys.executable, "scripts/check_perception_calibration.py"],
            ),
            # Every committed binary still decodes as the format its name
            # claims. A text round-trip destroyed every image in the repository
            # once (4b31099) and nothing noticed for eleven commits, because the
            # only consumer that cared — Playwright — reports an undecodable
            # baseline as a failing *visual assertion*. Host-side and
            # dependency-free: it reads magic bytes, not pixels.
            ("binary integrity", [sys.executable, "scripts/check_binary_integrity.py"]),
            # ADR-0051. The budget in docs/HARDWARE.md drifted 384 MB from the
            # compose file and the stack over-subscribed the VM, whose symptom
            # was worker-ml's fork child being SIGKILLed at model load — a
            # spreadsheet failure that reads as a model failure. Host-side, and
            # deliberately runnable on a machine where the stack will not start
            # because of what it is measuring.
            ("memory budget", [sys.executable, "scripts/check_memory_budget.py"]),
            # F1. The phase plan is only allowed to exist as a second planning
            # document because every ship line and every open register row is
            # claimed by exactly one phase in it. This is that rule, executed.
            ("plan coverage", [sys.executable, "scripts/check_phase_coverage.py"]),
            # F18 / M12.2. §E27 says of itself that a visual element not on it
            # is a defect — which is only a rule if somebody executes the table.
            # This does, in both directions, against the event catalog and
            # against `frontend/src/`. Host-side for the same reason the catalog
            # check is: it reads the blueprint, which the api container cannot.
            ("surface traceability", [sys.executable, "scripts/check_surface_traceability.py"]),
        ]
    )


# --------------------------------------------------------------------------
# Observability (Phase 1a)
# --------------------------------------------------------------------------

OBS_SERVICES = ["otel-collector", "tempo", "prometheus", "alertmanager", "grafana"]

# The exporter posts to the collector's OTLP/HTTP trace endpoint. The path is
# explicit because the Python HTTP exporter uses the endpoint verbatim rather
# than appending /v1/traces to a base URL.
OTLP_TRACES_ENDPOINT = "http://otel-collector:4318/v1/traces"


def _obs_env(*, tracing: bool) -> dict[str, str]:
    """Compose invocation environment.

    Setting these here rather than in `.env` means starting the observability
    stack does not mutate a file the user owns — and `nem obs-down` genuinely
    restores the previous state instead of leaving a half-edited config behind.
    """
    return os.environ | {
        "NEMESIS_OTEL__ENABLED": "true" if tracing else "false",
        "NEMESIS_OTEL__ENDPOINT": OTLP_TRACES_ENDPOINT if tracing else "",
    }


@task("obs", "Start the observability stack and turn on trace export")
def _obs(_: list[str]) -> int:
    # `up -d` (not `start`) so the backend services are RECREATED with the OTel
    # variables set. Without that, the collector runs and receives nothing,
    # which looks exactly like a broken collector.
    if run([*COMPOSE, "--profile", "obs", "up", "-d"], env=_obs_env(tracing=True)) != 0:
        return 1
    if _wait([]) != 0:
        return 1
    print()
    print("  Grafana       http://localhost:3001   (anonymous viewer)")
    print("  Prometheus    http://localhost:9090")
    print("  Alertmanager  http://localhost:9093")
    print("  Tempo         http://localhost:3200")
    print()
    print("  nem obs-verify   prove metric -> dashboard -> alert end to end")
    print()
    return 0


@task("obs-down", "Stop the observability stack and turn trace export back off")
def _obs_down(_: list[str]) -> int:
    run([*COMPOSE, "--profile", "obs", "rm", "-sf", *OBS_SERVICES], check=False)
    # Recreate the backend services without the exporter, so a stopped collector
    # does not leave them retrying span exports on a background thread forever.
    return run([*COMPOSE, "up", "-d"], env=_obs_env(tracing=False))


@task("obs-verify", "Phase 1a gate: metric -> Prometheus -> Grafana -> alert, end to end")
def _obs_verify(_: list[str]) -> int:
    """Walk the whole chain rather than asserting any link in isolation.

    Each step below has been an independent failure in practice: a scrape that
    never resolved the service name, a rule file that would not parse (leaving
    Prometheus serving its last good config while looking healthy), a datasource
    UID that did not match what the dashboards referenced. Checking only the
    ends would pass with any one of them broken.
    """
    print("\n\033[1mPhase 1a observability gate\033[0m\n")

    # 1. Make the application emit something. Until a request is served, the
    #    counter has no time series at all — prometheus_client does not export a
    #    labelled counter before its first increment.
    for _i in range(5):
        _fetch("http://localhost:8000/health", timeout=3)
    if _fetch("http://localhost:8000/metrics", timeout=5) is None:
        print(f"  \033[31m{FAIL}\033[0m application /metrics unreachable — is the stack up?")
        return 1
    print(f"  \033[32m{OK}\033[0m application is emitting metrics")

    steps = [
        (
            "Prometheus scraped the application",
            "http://localhost:9090/api/v1/query?query=nemesis_http_requests_total",
            lambda body: len(json.loads(body).get("data", {}).get("result", [])) > 0,
        ),
        (
            "recording rules evaluated (§41 KPIs have one definition)",
            "http://localhost:9090/api/v1/rules",
            lambda body: "nemesis:kpi_classification_latency_p95_seconds" in body,
        ),
        (
            "alert rules loaded",
            "http://localhost:9090/api/v1/rules",
            lambda body: "NemesisAlertPipelineHeartbeat" in body,
        ),
        (
            "alert is firing in Prometheus",
            "http://localhost:9090/api/v1/alerts",
            lambda body: any(
                a.get("labels", {}).get("alertname") == "NemesisAlertPipelineHeartbeat"
                and a.get("state") == "firing"
                for a in json.loads(body).get("data", {}).get("alerts", [])
            ),
        ),
        (
            "alert reached Alertmanager",
            "http://localhost:9093/api/v2/alerts",
            lambda body: "NemesisAlertPipelineHeartbeat" in body,
        ),
        (
            "Grafana is healthy",
            "http://localhost:3001/api/health",
            lambda body: json.loads(body).get("database") == "ok",
        ),
        (
            "KPI dashboard is provisioned",
            "http://localhost:3001/api/dashboards/uid/nemesis-kpis",
            lambda body: "§41 Product Health KPIs" in body,
        ),
        (
            "service health dashboard is provisioned",
            "http://localhost:3001/api/dashboards/uid/nemesis-service-health",
            lambda body: "nemesis-service-health" in body,
        ),
    ]

    failures = [label for label, url, predicate in steps if not _poll(label, url, predicate)]

    # The Grafana datasource proxy is checked separately: it needs admin auth,
    # and it is the only step that proves a *panel* would render rather than
    # that Prometheus merely holds the data.
    admin = (
        os.environ.get("GRAFANA_ADMIN_USER", "admin"),
        os.environ.get("GRAFANA_ADMIN_PASSWORD", "admin"),
    )
    body = _fetch(
        "http://localhost:3001/api/datasources/uid/nemesis-prometheus/health",
        timeout=10,
        auth=admin,
    )
    if body is not None and '"OK"' in body.upper().replace("'", '"'):
        print(f"  \033[32m{OK}\033[0m Grafana can query the Prometheus datasource")
    else:
        print(f"  \033[31m{FAIL}\033[0m Grafana datasource health check", file=sys.stderr)
        failures.append("Grafana datasource health")

    print()
    if failures:
        print(f"\033[31m{FAIL} gate not met: {len(failures)} step(s) failed\033[0m", file=sys.stderr)
        print("  Start the stack with `nem obs` and retry.", file=sys.stderr)
        return 1
    print(f"\033[32m{OK} gate met — a metric emitted by the application reaches a")
    print("  provisioned dashboard and fires a configured alert, verified end to end\033[0m\n")
    return 0


@task("gate-phase3", "Phase 3 gate: submission -> outbox -> relay -> WebSocket, and a SIGKILL drill")
def _gate_phase3(_: list[str]) -> int:
    """Runs against the live stack, because the claims are about processes.

    The pytest suite proves the logic in one process. Two of the gate clauses —
    "a rolled-back transaction never emits a WebSocket event" reaching an actual
    browser, and "SIGKILL mid-pipeline loses nothing" — are about a relay in one
    container and a worker in another, and neither is reachable from a test
    process. This kills a container on purpose; it is not part of `nem check`.
    """
    return run([sys.executable, "scripts/gate_phase3.py"])


@task("gate-phase5", "Phase 5 gate: onboard a tenant with an invented taxonomy over HTTP")
def _gate_phase5(_: list[str]) -> int:
    """Runs against the live stack, because the claim is about a deployment.

    The pytest suite proves the control plane's logic against a throwaway
    database. This proves the sentence the gate actually makes: a solutions
    engineer with an HTTP client and a token onboards a customer whose
    vocabulary appears nowhere in this repository, and that customer accepts a
    complaint while sharing a process with another customer that cannot see any
    of it.
    """
    return run([sys.executable, "scripts/gate_phase5.py"])


@task(
    "gate-phase18-locale",
    "Phase 18 gate: add a locale over HTTP, see it in the rendered UI",
)
def _gate_phase18_locale(args: list[str]) -> int:
    """A2. Runs against the live stack **and the live frontend**.

    The only gate in this repository that needs both, and it needs both because
    the claim spans them: *"a locale added in the control plane appears in the
    UI with no code change."* Half of that sentence is a control-plane write and
    half is a rendered page, and asserting either alone is what let the clause
    be assumed true for two milestones.

    Needs `NEMESIS_TENANT_ID` — the tenant the frontend is configured for, which
    is the one the locale has to be added to. `nem seed-demo` prints it.
    """
    return run([sys.executable, "scripts/gate_phase18_locale.py", *args])


@task("gate-phase4", "Phase 4 gate: public API, versioning, and webhook delivery")
def _gate_phase4(_: list[str]) -> int:
    """Runs against the live stack, for the same reason the Phase 5 gate does.

    Two of the three clauses are about things a test process cannot reach: a
    webhook delivered over a real socket to a real listener, and a v1 consumer
    surviving a v2 that is mounted in the running application rather than
    constructed in a fixture.
    """
    return run([sys.executable, "scripts/gate_phase4.py"])


@task("gate-phase6", "Phase 6 gate: change a rubric, an SLA, a keyword, and a route with no deploy")
def _gate_phase6(_: list[str]) -> int:
    """Runs against the live stack, because "no deploy" is a claim about one.

    A test process never restarts, so it cannot demonstrate the absence of a
    restart — the whole sentence would be unfalsifiable. This script changes all
    four governed knobs over HTTP and then compares the API container's id and
    start instant from before the run, which is what turns "without a deploy"
    from an assertion into a measurement.
    """
    return run([sys.executable, "scripts/gate_phase6.py"])


@task("gate-phase7", "Phase 7 gate: backtest a rubric over a year of history, then be refused")
def _gate_phase7(_: list[str]) -> int:
    """Runs against the live stack, like the Phase 4, 5 and 6 gates.

    Two of the three clauses are only meaningful here. "Backtested over twelve
    months of seeded history" is a claim about scale that a fixture cannot make,
    and "shadow mode provably cannot mutate state" is a claim about a guarantee —
    the script captures the tenant's event count and every chain head, runs
    shadow mode over real complaints, and compares.

    Seeds its own tenant with real event chains through `nemesis.sandbox`, so it
    can be run repeatedly without touching anything that already exists.
    """
    return run([sys.executable, "scripts/gate_phase7.py"])


@task("gate-phase8", "Phase 8 gate: fire the safety bypass, blur a face, work the review queue")
def _gate_phase8(_: list[str]) -> int:
    """Four clauses, and three of them are only meaningful against the stack.

    The pytest suite proves the logic in one process with a deterministic
    detector. This proves the *deployment*: MediaPipe actually loads in
    `worker-ml`, the safety queue is genuinely a different container from the ml
    queue, and the review queue is reachable over HTTP by somebody who is not
    holding a Python interpreter.
    """
    return run([sys.executable, "scripts/gate_phase8.py"])


@task("f1", "Phase 9: measure per-category precision/recall/F1 and publish the report")
def _f1(args: list[str]) -> int:
    """The one command Phase 9's gate names.

    Runs inside `worker-ml` because that is the only image carrying the ml
    extra, and a number measured anywhere else would be a number about a
    deterministic fake. The artefacts are written into the container's copy of
    `./backend` — the only path mounted from the host — and moved into
    `docs/reports/` here, because a bind mount for `docs/` would exist solely so
    one script could write to it.

    Copied whatever the exit code, as `dedup-eval` does: a run that fails on FIT
    DRIFT has written the proposed document that repairs it.
    """
    staging = ROOT / "backend" / ".f1-report"
    reports = ROOT / "docs" / "reports"
    code = run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "worker-ml",
            "sh",
            "-c",
            "PYTHONPATH=/app python scripts/eval_perception.py --out /app/.f1-report "
            + " ".join(args),
        ]
    )
    try:
        if staging.is_dir():
            reports.mkdir(parents=True, exist_ok=True)
            for artefact in sorted(staging.iterdir()):
                shutil.copy2(artefact, reports / artefact.name)
                print(f"  wrote docs/reports/{artefact.name}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return code


@task("dedup-eval", "Phase 10: measure dedup precision/recall and publish the report")
def _dedup_eval(args: list[str]) -> int:
    """The one command Phase 10's gate names.

    Runs inside `worker-ml` for the reason `f1` gives — it is the only image
    carrying the text encoder, and a similarity measured against a deterministic
    fake is a number about the fake. Unlike `f1` it also needs Postgres, because
    Stage 1 is PostGIS and Stage 2 is pgvector: the harness deliberately calls
    the shipped `engine.evaluate` rather than reimplementing either.

    Exits non-zero when the corpus produced a false-positive merge, so the
    command is usable as a gate clause on its own.
    """
    staging = ROOT / "backend" / ".dedup-report"
    reports = ROOT / "docs" / "reports"
    code = run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "worker-ml",
            "sh",
            "-c",
            "PYTHONPATH=/app python scripts/eval_dedup.py --out /app/.dedup-report "
            + " ".join(args),
        ],
        check=False,
    )
    try:
        if staging.is_dir():
            reports.mkdir(parents=True, exist_ok=True)
            for artefact in sorted(staging.iterdir()):
                shutil.copy2(artefact, reports / artefact.name)
                print(f"  wrote docs/reports/{artefact.name}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return code


@task("gate-phase10", "Phase 10 gate: measured dedup precision/recall with zero false merges")
def _gate_phase10(_: list[str]) -> int:
    """Four clauses, and the honest number ships either way.

    The published precision/recall has to be *reproducible*, which means running
    the harness again in the container that has the encoder. The elimination
    clause has to be read off a *query plan*, which the test suite does. And the
    zero-false-merge clause is an absolute rather than a threshold, so it is
    checked here as one.
    """
    return run([sys.executable, "scripts/gate_phase10.py"])


@task("gate-phase12", "Phase 12 gate: severity reproducibility, routing, and the SLA sweep")
def _gate_phase12(_: list[str]) -> int:
    """Four clauses, and none of them is a published number.

    Unlike Phase 10's gate there is no report to reproduce — every clause here is
    a property of code, so each one names *exact test node ids* rather than a
    `-k` pattern. A pattern that matches nothing after a rename passes silently;
    a node id that no longer exists fails loudly, which is what keeps the clause
    from outliving the test that is the clause.

    It also reads the beat schedule out of the running image, because "within
    one sweep interval" is a claim about a number in the worker config that no
    test can see.
    """
    return run([sys.executable, "scripts/gate_phase12.py"])


@task(
    "gate-phase13",
    "Phase 13 gate: two officers, two wards, and support that the tenant can see",
)
def _gate_phase13(_: list[str]) -> int:
    """Provisions a throwaway tenant and drills the four gate clauses.

    Needs the stack up: it signs in over HTTP, seeds rows through the api
    container, and reads the event chain through psql. The pytest suite
    proves the same invariants in one process; this proves the deployment,
    which is the distinction every other gate task here makes.
    """
    if not _poll(
        "api", f"{API_BASE}/ready", lambda body: '"status":"ok"' in body, seconds=60
    ):
        print("api never became ready; run `nem up` first")
        return 1
    return run([sys.executable, "scripts/gate_phase13.py"])


@task(
    "gate-phase14",
    "Phase 14 gate: two departments, a ranked dispatch, and a status nobody can set",
)
def _gate_phase14(_: list[str]) -> int:
    """Drills the three Phase 14 clauses against the running stack.

    The suite proves the workflow in one process against a throwaway database.
    This signs in as a roads head, a water head and a contractor lead, works a
    queue over HTTP, deliberately dispatches to the *second*-ranked firm three
    times, and then asks the distribution report whether it noticed — which is
    the only way to find out whether that report would ever catch favouritism.

    Clause 3's static half runs here too, and is *seeded* with a module that
    writes a status: a check nobody has watched fail is a script rather than a
    gate.
    """
    if not _poll(
        "api", f"{API_BASE}/ready", lambda body: '"status":"ok"' in body, seconds=60
    ):
        print("api never became ready; run `nem up` first")
        return 1
    return run([sys.executable, "scripts/gate_phase14.py"])


@task(
    "gate-phase15",
    "Phase 15 gate: a closure that needs evidence, and silence that stays visible",
)
def _gate_phase15(_: list[str]) -> int:
    """Drills the three Phase 15 clauses against the running stack.

    The suite proves the closure loop in one process. This proves the
    deployment: a supervisor with nothing but an HTTP client submits a
    before/after pair, is refused when the evidence shows no repair, is refused
    again when it is the same photograph re-encoded, and closes the job only
    once a comparison has passed — and silence and agreement are still
    distinguishable afterwards.

    Two things are worth knowing before reading its output. The photograph
    generator is *inlined* in the seed rather than imported from ``tests/``, so
    the gate does not depend on the test tree being mounted. And one thing is
    faked, the clock: a confirmation window cannot elapse inside a gate, so the
    pending window is moved wholesale into the past with SQL and the real Beat
    task is then run. Nothing else is simulated.

    Clause 3's third surface — a contractor's computed rating — is Phase 17's
    and is reported as a declared gap rather than claimed.
    """
    if not _poll(
        "api", f"{API_BASE}/ready", lambda body: '"status":"ok"' in body, seconds=60
    ):
        print("api never became ready; run `nem up` first")
        return 1
    return run([sys.executable, "scripts/gate_phase15.py"])


@task("gate-phase16", "Phase 16 gate: an agent that can be replayed, and that never hangs a report")
def _gate_phase16(_: list[str]) -> int:
    """The first slice's clauses, against the running stack.

    Passes with Ollama down, because that is a state the agent must survive.
    What needs the real model then prints as a gap.
    """
    if not _poll(
        "api", f"{API_BASE}/ready", lambda body: '"status":"ok"' in body, seconds=60
    ):
        print("api never became ready; run `nem up` first")
        return 1
    return run([sys.executable, "scripts/gate_phase16.py"])


@task("agent-score", "Score the Investigation Agent against its scenarios (needs Ollama)")
def _agent_score(args: list[str]) -> int:
    """`--accept` records the score, and refuses one that is not better."""
    return run([*IN_API, "python", "-m", "nemesis.agent.harness", *args])


@task("gate-phase9", "Phase 9 gate: reproduce the F1 report, then classify an invented category")
def _gate_phase9(_: list[str]) -> int:
    """Four clauses, and none of them can be checked from inside the test suite.

    The published number has to be *reproducible*, which means running the
    command again in the container that has the models. The new-category clause
    has to be *without a deploy*, which means comparing the API container's
    identity across the run. And the latency clause says "measured not
    estimated", which means measuring it here rather than reading it off a
    budget.
    """
    return run([sys.executable, "scripts/gate_phase9.py"])


@task("api-lock", "Re-lock the published API contract after a deliberate change")
def _api_lock(_: list[str]) -> int:
    """Deliberately separate from `nem check`.

    A check that rewrote its own lock on failure would enforce nothing, so
    re-locking is a command somebody runs on purpose and justifies in the commit
    — the same standard `schema_lock.json` sets for event payloads.
    """
    return run([*IN_API, "python", "-m", "nemesis.api.contract", "--update"])


@task("sandbox", "Provision a developer sandbox tenant with synthetic data")
def _sandbox(args: list[str]) -> int:
    """A real tenant, not a mock. See `nemesis.sandbox` for why that matters."""
    return run([*IN_API, "python", "-m", "nemesis.sandbox", *args])


@task("control-plane", "Control-plane CLI — `nem control-plane templates`")
def _control_plane(args: list[str]) -> int:
    return run([*IN_API, "python", "-m", "nemesis.control_plane", *(args or ["templates"])])


@task("flag", "Feature flags — `nem flag list` / `nem flag kill <name> --actor X --reason Y`")
def _flag(args: list[str]) -> int:
    return run([*IN_API, "python", "-m", "nemesis.flags", *(args or ["list"])])


@task("labels", "Labels from human decisions — `nem labels status --tenant T` / `build`")
def _labels(args: list[str]) -> int:
    return run([*IN_API, "python", "-m", "nemesis.labelling", *(args or ["--help"])])


# --------------------------------------------------------------------------
# Governance checks (Phase 1a)
# --------------------------------------------------------------------------


@task("parity", "Check the local config surface matches the deployment contract")
def _parity(_: list[str]) -> int:
    # Host-side, not in a container: `nemesis.deployment` imports nothing
    # third-party precisely so this runs on a bare interpreter, and the files it
    # compares against live at the repository root rather than in the image.
    return run([sys.executable, "scripts/check_env_parity.py"])


@task("docs-check", "Check runbook coverage and observability cross-references")
def _docs_check(_: list[str]) -> int:
    return run_all(
        [
            ("runbooks", [sys.executable, "scripts/check_runbooks.py"]),
            ("observability", [sys.executable, "scripts/check_observability.py"]),
        ]
    )


@task("changelog", "Regenerate CHANGELOG.md from conventional commits")
def _changelog(_: list[str]) -> int:
    return run([sys.executable, "scripts/generate_changelog.py"])


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------


@task("migrate", "Apply migrations to head")
def _migrate(_: list[str]) -> int:
    return run([*IN_API, "alembic", "upgrade", "head"])


@task("makemigration", 'Autogenerate a migration — `nem makemigration "add x"`')
def _makemigration(args: list[str]) -> int:
    if not args:
        print("usage: nem makemigration \"message\"", file=sys.stderr)
        return 1
    return run([*IN_API, "alembic", "revision", "--autogenerate", "-m", " ".join(args)])


@task("rollback", "Revert the most recent migration")
def _rollback(_: list[str]) -> int:
    return run([*IN_API, "alembic", "downgrade", "-1"])


# --------------------------------------------------------------------------
# Track E — the frontend (Phases 18-22)
# --------------------------------------------------------------------------

# The frontend runs on the *host* Node 24, not in a container. That is
# deliberate and it is the one place this repository breaks its own
# everything-in-compose habit: the 3D layer needs the real GPU, and a browser
# in a container cannot have one. `docs/FRONTEND-EXECUTION-PLAN.md` M0.

WEB = ROOT / "frontend"


def _npm(args: list[str]) -> int:
    """Run npm in ./frontend, telling the reader what is missing rather than
    handing them a Windows `FileNotFoundError` with no context."""
    npm = shutil.which("npm")
    if npm is None:
        print(
            f"[31m{FAIL} npm not found on PATH. Track E needs host Node 24 "
            f"(ADR-0042).[0m",
            file=sys.stderr,
        )
        return 1
    if not (WEB / "node_modules").is_dir() and args[:1] != ["install"]:
        print(f"[33m! frontend/node_modules missing - running npm install first[0m")
        rc = run([npm, "install", "--no-audit", "--no-fund"], cwd=WEB)
        if rc != 0:
            return rc
    return run([npm, *args], cwd=WEB)


@task("web", "Run the frontend dev server on the host")
def _web(args: list[str]) -> int:
    return _npm(["run", "dev", *args])


@task("web-build", "Production build of the frontend")
def _web_build(_: list[str]) -> int:
    return _npm(["run", "build"])


@task("web-check", "Run every frontend quality gate - the same set CI runs")
def _web_check(_: list[str]) -> int:
    return _npm(["run", "check"])


@task("web-types", "Regenerate the TypeScript API client from the live OpenAPI document")
def _web_types(_: list[str]) -> int:
    return _npm(["run", "api:types"])


@task("web-fonts", "Fetch, subset and self-host the type stack (§E10) — needs a network, once")
def _web_fonts(args: list[str]) -> int:
    # Host-side Python, not npm: §E10 asks for subsetting with `fonttools`, and
    # this repository already runs its host-side checks on a bare interpreter.
    # The fetched woff2 files are COMMITTED, because Phase 29's gate is a clean
    # checkout that boots air-gapped — a font this task has to download is a
    # font the demo does not have.
    return run([sys.executable, "scripts/fetch_fonts.py", *args], cwd=WEB)


@task("web-lighthouse", "A14: Lighthouse budgets on the citizen and public routes (§E23)")
def _web_lighthouse(_: list[str]) -> int:
    """Needs a production build — `lighthouserc.json` starts `next start` itself.

    Not folded into `nem web-check`, and the reason is stated rather than
    implied: three Lighthouse runs per route against a production build take
    minutes, and a local gate that takes minutes is a local gate people stop
    running. CI runs it as its own job; this is the same command.
    """
    if _npm(["run", "build"]) != 0:
        return 1
    return _npm(["run", "lighthouse"])


@task(
    "web-golden",
    "Capture or update the §E24 golden images, on Linux, the way CI sees them",
)
def _web_golden(args: list[str]) -> int:
    """A8. Baselines are captured in CI's own container image, never on the host.

    A PNG rendered by a Windows font stack and one rendered by Ubuntu's differ
    in every antialiased pixel, and `playwright.config.ts` compares at zero
    tolerance because §E6.2's claim is byte identity rather than similarity.
    Capturing on the host would produce baselines that only pass on the host —
    a gate somebody turns off within a fortnight.

    So the capture runs in `mcr.microsoft.com/playwright`, pinned to the
    version in `frontend/package.json`, with:

    * the frontend bind-mounted, so the baselines land in the working tree;
    * `node_modules` and `.next` in **named volumes**, because a Windows
      install and a Linux one cannot share a directory — @next/swc alone is a
      platform-specific binary — and clobbering the host's install to capture a
      screenshot is not a trade anybody agreed to;
    * `host.docker.internal` for the API, so the citizen screens are captured
      against the real stack rather than against a fixture.

        nem web-golden                 capture what is missing, compare the rest
        nem web-golden --update-snapshots   re-baseline after a reviewed change

    **Which specs it drives is discovered, not hardcoded.** This task used to
    name `tests/golden.spec.ts` alone, which was true when that was the only
    spec holding baselines. `story.spec.ts` (ten acts) and `clay.spec.ts` (the
    WebGL2 golden) grew baselines later and were never added — so eleven of the
    ninety-five committed PNGs had **no sanctioned way to be captured at all**,
    and the only route left was a host run, which is the one thing both this
    docstring and golden.spec.ts's header forbid. That is almost certainly how
    the `-chromium-win32` set came to exist.

    So the spec list is every file under `tests/` that asserts
    `toHaveScreenshot`. A new spec that grows a baseline is covered the day it
    does, without anyone remembering this function exists.
    """
    playwright_version = json.loads((WEB / "package.json").read_text(encoding="utf-8"))[
        "devDependencies"
    ]["@playwright/test"].lstrip("^~")
    image = f"mcr.microsoft.com/playwright:v{playwright_version}-noble"

    specs = sorted(
        f"tests/{path.name}"
        for path in (WEB / "tests").glob("*.spec.ts")
        if "toHaveScreenshot" in path.read_text(encoding="utf-8")
    )
    if not specs:
        print("web-golden: no spec asserts toHaveScreenshot — nothing to capture")
        return 1

    return run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{WEB}:/work",
            # Named, not anonymous: the second run should not reinstall.
            "-v",
            "nemesis-golden-node-modules:/work/node_modules",
            "-v",
            "nemesis-golden-next:/work/.next",
            "-w",
            "/work",
            "--add-host=host.docker.internal:host-gateway",
            "-e",
            "NEMESIS_API_URL=http://host.docker.internal:8000",
            # `CI` turns off `reuseExistingServer`, so the capture drives a dev
            # server it started itself rather than whichever one happens to be
            # listening on the host.
            "-e",
            "CI=1",
            image,
            "bash",
            "-lc",
            # Reinstall when the lockfile has moved, and ABORT if the install
            # fails.
            #
            # This used to be `[ -x node_modules/.bin/playwright ] || npm ci`,
            # which has two failure modes that between them cost an afternoon:
            #
            #  1. The guard only asks whether playwright is present, so a named
            #     volume populated under an older `package-lock.json` is reused
            #     forever. After the F2 dependency bumps the volume still held
            #     the old tree, and `deck.gl`, `maplibre-gl` and `three-mesh-bvh`
            #     were simply absent — which surfaces as Next's
            #     `Module not found` against `src/clay/FlatMap.tsx`, i.e. as a
            #     *source* error in a file nobody had touched.
            #  2. `;` rather than `&&`, so a failed or partial `npm ci` fell
            #     straight through into the test run. A capture against a
            #     half-installed tree does not fail loudly — the pages that
            #     need the missing modules fail to compile, their assertions
            #     fail on a visibly empty element, and the baselines they would
            #     have written are silently not written.
            #
            # So: stamp the lock's hash beside the install, compare it, and exit
            # non-zero if the install does not succeed.
            'LOCK_HASH="$(sha256sum package-lock.json | cut -d" " -f1)"; '
            'STAMP="node_modules/.nemesis-lock-hash"; '
            'if [ ! -x node_modules/.bin/playwright ] '
            '|| [ "$(cat "$STAMP" 2>/dev/null)" != "$LOCK_HASH" ]; then '
            "  npm ci --no-audit --no-fund || exit 1; "
            '  printf %s "$LOCK_HASH" > "$STAMP"; '
            "fi; "
            # Quoted for the *container's* shell, not this one: `-g "citizen's
            # four"` is an ordinary thing to type and an unquoted apostrophe
            # ends the command mid-word.
            "npx playwright test "
            + " ".join(shlex.quote(spec) for spec in specs)
            + " "
            + " ".join(shlex.quote(argument) for argument in args),
        ]
    )


@task("seed-demo", "Provision the local demo tenant — a city with ward geometry and two scripts")
def _seed_demo(args: list[str]) -> int:
    """Host-side Python against the running stack, like the gate scripts.

    Not a fixture and not a migration: it provisions a tenant the only way this
    repository allows anything to be provisioned — over HTTP, through the Phase 5
    control plane, with no code change and no SQL. §E17.1's Place card needs ward
    *boundaries*, and every tenant seeded by a gate run has names without
    geometry, so the card's "no boundaries configured" branch was the only one
    anybody running locally had ever seen.
    """
    return run([sys.executable, "scripts/seed_demo.py", *args])


@task(
    "console-operator",
    "Create a named console user in a city tenant — `nem console-operator --tenant <id> --email <addr>`",
)
def _console_operator(args: list[str]) -> int:
    """The console signs in through Phase 13 now, so a city needs a first user.

    Prints a generated password once. See the script's docstring for why it is
    not a known default and why an existing account is left alone without
    ``--reset``.
    """
    return run([sys.executable, "scripts/console_operator.py", *args])


@task("journey", "D1 gate: one report from a phone to the public record, by three signed-in roles")
def _journey(args: list[str]) -> int:
    """Provision a city, point the front end at it, and walk the loop in a browser.

    Needs the whole stack, models included: the report is classified, clustered,
    scored and routed by the running pipeline and not by this script. A new city
    every run, so nothing left by the last one can answer for this one.
    """
    return run([sys.executable, "scripts/journey_city.py", "--run", *args])


@task("web-openapi", "Export the OpenAPI document the frontend generates against")
def _web_openapi(_: list[str]) -> int:
    # In the api container for the same reason `nem api-lock` is: reading the
    # contract the code actually serves means constructing the app, which needs
    # the full dependency set.
    return run([*IN_API, "python", "-m", "nemesis.api.openapi_export"])


# --------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------


def _memory_headroom() -> list[str]:
    """Compare the Docker VM against the budget in docs/HARDWARE.md (ADR-0051).

    `scripts/check_memory_budget.py` asserts the *declared* limits fit the VM
    that document says exists. This is the other half: whether the VM on this
    machine is that big. A laptop with a smaller `.wslconfig` passes every
    static check and then OOM-kills worker-ml's fork child two minutes into a
    demo, and the two checks together are what make that impossible to meet by
    surprise.
    """
    marker = re.search(
        r"<!--\s*budget:usable-vm-mb\s*=\s*(\d+)\s*-->",
        (ROOT / "docs" / "HARDWARE.md").read_text(encoding="utf-8"),
    )
    if marker is None:
        return ["docs/HARDWARE.md has no budget:usable-vm-mb marker (ADR-0051)"]
    documented = int(marker.group(1))

    probe = subprocess.run(
        ["docker", "info", "--format", "{{.MemTotal}}"], capture_output=True, text=True
    )
    if probe.returncode != 0 or not probe.stdout.strip().isdigit():
        return ["docker did not report a VM size — cannot check the memory budget"]

    actual = int(probe.stdout.strip()) // (1024 * 1024)
    if actual < documented:
        return [
            f"the Docker VM is {actual} MB; docs/HARDWARE.md budgets against "
            f"{documented} MB. Raise `memory=` in .wslconfig and `wsl --shutdown`, "
            f"or the stack over-subscribes it (ADR-0051)"
        ]
    print(f"\033[32m{OK}\033[0m docker memory — {actual} MB, budget assumes {documented} MB")
    return []


@task("doctor", "Check the local toolchain and stack prerequisites")
def _doctor(_: list[str]) -> int:
    problems: list[str] = []

    for tool in ("docker", "git"):
        if shutil.which(tool) is None:
            problems.append(f"{tool} not found on PATH")
        else:
            print(f"\033[32m{OK}\033[0m {tool}")

    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        problems.append("docker daemon unreachable — start Docker Desktop")
    else:
        print(f"\033[32m{OK}\033[0m docker daemon")
        problems += _memory_headroom()

    if not (ROOT / ".env").exists():
        problems.append(".env missing — copy it from .env.example")
    else:
        print(f"\033[32m{OK}\033[0m .env")

    # Ollama runs on the host with the GPU (ADR-0002), so it is checked from the
    # host rather than from inside a container.
    try:
        import urllib.request

        with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=3):
            print(f"\033[32m{OK}\033[0m ollama")
    except Exception:
        problems.append("ollama unreachable on localhost:11434 (needed from Phase 16)")

    print()
    for problem in problems:
        print(f"\033[31m{FAIL}\033[0m {problem}", file=sys.stderr)
    return 1 if problems else 0


@task("models", "Download and verify model weights into the offline cache")
def _models(args: list[str]) -> int:
    # Runs in worker-ml: the only image carrying torch, and the only one with
    # the /models volume mounted (ADR-0004).
    return run([*COMPOSE, "exec", "-T", "worker-ml", "python", "scripts/fetch_models.py", *args])


@task("models-verify", "Verify cached weights load with the network disabled")
def _models_verify(_: list[str]) -> int:
    return _models(["--verify"])


@task("help", "List available tasks")
def _help(_: list[str]) -> int:
    print("\n\033[1mNEMESIS task runner\033[0m\n")
    width = max(len(name) for name in _TASKS)
    for name, (description, _fn) in _TASKS.items():
        print(f"  \033[36m{name.ljust(width)}\033[0m  {description}")
    print()
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] in {"-h", "--help"}:
        return _help([])
    name, *args = argv
    entry = _TASKS.get(name)
    if entry is None:
        print(f"\033[31munknown task: {name}\033[0m\n", file=sys.stderr)
        return _help([]) or 1
    return entry[1](args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
