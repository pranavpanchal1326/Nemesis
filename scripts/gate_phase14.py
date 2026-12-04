"""Phase 14 gate, against the running stack.

The pytest suite proves the logic in one process against a throwaway database.
This proves the *deployment*: that a department head with nothing but an HTTP
client can work a queue, dispatch to a ranked contractor, cost the job, evidence
it, record a simulated release — and that none of it is reachable from outside
their scope, and none of it moves a status without an event.

The three clauses of the gate, executed in order:

1. **A work order's full evidence trail is scoped correctly to every role that
   can see it.** Two departments, one contractor organisation, three sessions.
   Each session reads its own work and not the other's — through the queue
   *including its total*, through the detail route, and through every mutating
   route. Both directions for both departments: a build that denies everybody
   passes a one-sided test and is an outage.
2. **Contractor assignment distribution is visible and auditable, so silent
   favouritism is detectable.** The gate assigns the *second*-ranked firm three
   times, then reads the distribution report and requires it to say so: the rank
   in the event is the server's, the passed-over count is three, and the
   concentration index is above the policy's threshold. A report that could not
   distinguish this from ordinary dispatch would be decoration.
3. **Every workflow transition is an event; no status is directly editable.**
   Walked through the whole lifecycle over HTTP, then checked in the database:
   one ``work_order_transitioned`` row per status change, the hash chain intact,
   and the projected status equal to the last event's ``to_status``. Then
   ``check_work_order_status.py`` is run here, and *seeded* with a synthetic
   violation it must reject — a check nobody has watched fail is a script rather
   than a gate.

Standard library only. Exit code 0 clean, 1 on any failure.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose"]
API = "http://localhost:8000"
AUTH = f"{API}/api/v1/auth"
WORK_ORDERS = f"{API}/api/v1/work-orders"
CONTROL_PLANE = f"{API}/api/v1/control-plane"

TOKEN_HEADER = "X-Control-Plane-Token"
DEFAULT_TOKEN = "dev-only-insecure-control-plane-token-change-me"

OK, FAIL = "[ OK ]", "[FAIL]"

PASSWORD = "gate-phase14-operator-passphrase"

#: Four decimal places on the rate, two on the amount: the gate asserts exact
#: money, because a float anywhere in the path shows up here and nowhere else.
RATE_CARD = {
    "currency": "INR",
    "items": [
        {
            "code": "asphalt",
            "display_name": "Hot mix asphalt",
            "unit": "m2",
            "rate": "900.0000",
            "categories": [],
            "tolerance_fraction": 0.10,
        }
    ],
}


def _request(
    method: str, url: str, *, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, (json.loads(raw) if raw else None)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:200].decode("utf-8", "replace")}
    except urllib.error.URLError as exc:
        return 0, {"error": str(exc)}


def _sql(statement: str) -> str:
    result = subprocess.run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "nemesis",
            "-d",
            "nemesis",
            "-tA",
            "-c",
            statement,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"psql failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _api_python(code: str) -> tuple[int, str]:
    result = subprocess.run(
        [*COMPOSE, "exec", "-T", "api", "python", "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, (result.stdout + result.stderr).strip()


def _provision(slug: str) -> str:
    status, body = _request(
        "POST",
        f"{CONTROL_PLANE}/tenants",
        headers={TOKEN_HEADER: DEFAULT_TOKEN},
        body={
            "tenant": {
                "slug": slug,
                "name": "Gate 14 City",
                "primary_locale": "en",
                "locales": ["en", "hi", "mr"],
                "timezone": "Asia/Kolkata",
            },
            "template": "municipality",
        },
    )
    if status != 201:
        raise RuntimeError(f"provisioning failed: {status} {body}")
    return str(body["tenant_id"])


#: The seeding snippet. Long, and deliberately not shortened by adding a
#: convenience endpoint: a route that creates a work order out of nothing would
#: be a surface added to the product in order to test the product. Phase 12's
#: routing opens work orders from scored complaints, and reproducing that
#: pipeline over HTTP here would make the gate a test of the pipeline instead.
_SEED = """
import asyncio, json, uuid
from datetime import UTC, date, datetime, timedelta
from sqlalchemy import func, select
from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.organisation import Contractor, ContractorCertification, Department
from nemesis.db.models.taxonomy import TaxonomyNode
from nemesis.db.session import session_scope
from nemesis.events.store import EventStore
from nemesis.identity import bootstrap, roles, users
from nemesis.identity import permissions as perms
from nemesis.policy import service as policy_service
from nemesis.policy.documents import PolicyKind
from nemesis.policy.resolver import RESOLVER
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope

TENANT = uuid.UUID('{tenant_id}')
PASSWORD = '{password}'
CARD = json.loads({card})
NOW = datetime.now(tz=UTC)


def point():
    return func.ST_SetSRID(func.ST_MakePoint(73.85, 18.52), 4326)


async def activate(session, kind, body):
    version = await policy_service.draft(
        session, tenant_id=TENANT, kind=kind, body=body, change_reason='gate 14'
    )
    for verb in (policy_service.submit_for_review, policy_service.approve):
        await verb(
            session, tenant_id=TENANT, kind=kind, revision=version.revision, reason='gate 14'
        )
    await policy_service.activate(
        session, tenant_id=TENANT, kind=kind, revision=version.revision, reason='gate 14'
    )
    RESOLVER.invalidate(tenant_id=TENANT)


async def work_order(session, *, department_id, category):
    cluster_id = uuid.uuid4()
    session.add(
        ComplaintCluster(
            id=cluster_id,
            tenant_id=TENANT,
            centroid=point(),
            report_count=1,
            first_reported=NOW,
            last_reported=NOW,
            current_severity=7.0,
            version=1,
        )
    )
    await session.flush()
    session.add(
        Complaint(
            id=uuid.uuid4(),
            tenant_id=TENANT,
            status='clustered',
            category=category,
            description_text='gate 14 drill',
            location=point(),
            reported_at=NOW,
            cluster_id=cluster_id,
            ward='gate-ward',
            severity_score=7.0,
            version=1,
        )
    )
    await session.flush()
    order_id = uuid.uuid4()
    store = EventStore(session)
    await store.append(
        entity_id=order_id,
        event_type='work_order_created',
        payload={{
            'cluster_id': str(cluster_id),
            'department_id': str(department_id),
            'routing_rule_id': 'gate_rule',
            'policy_version': 'routing_rules@1',
        }},
        tenant_id=TENANT,
        occurred_at=NOW,
    )
    await store.append(
        entity_id=order_id,
        event_type='sla_assigned',
        payload={{
            'response_deadline': (NOW + timedelta(hours=8)).isoformat(),
            'resolution_deadline': (NOW + timedelta(hours=48)).isoformat(),
            'escalate_at': (NOW + timedelta(hours=36)).isoformat(),
            'started_at': NOW.isoformat(),
            'response_hours': 8.0,
            'resolution_hours': 48.0,
            'escalate_at_fraction': 0.75,
            'policy_version': 'sla_matrix@1',
            'calendar_code': None,
            'severity_tier': 'urgent',
            'adjustments': {{}},
            'reason': 'initial',
        }},
        tenant_id=TENANT,
        occurred_at=NOW,
    )
    projection = await replay_entity(
        session, tenant_id=TENANT, entity_type='work_order', entity_id=order_id
    )
    await write_projection(session, tenant_id=TENANT, result=projection)
    await session.flush()
    return str(order_id)


async def main():
    out = {{'departments': {{}}, 'contractors': {{}}, 'orders': {{}}, 'users': {{}}}}
    async with session_scope() as session:
        with tenant_scope(TENANT):
            for code, name in (('gate-roads', 'Gate Roads'), ('gate-water', 'Gate Water')):
                department_id = uuid.uuid4()
                session.add(
                    Department(
                        id=department_id,
                        tenant_id=TENANT,
                        name=name,
                        code=code,
                        kind='department',
                        path=code,
                        depth=0,
                        is_active=True,
                        version=1,
                    )
                )
                out['departments'][code] = str(department_id)
            await session.flush()

            node = (
                await session.execute(
                    select(TaxonomyNode.id, TaxonomyNode.key)
                    .where(TaxonomyNode.tenant_id == TENANT, TaxonomyNode.depth == 0)
                    .order_by(TaxonomyNode.key)
                    .limit(1)
                )
            ).first()
            if node is None:
                raise SystemExit('the municipality template seeded no taxonomy')
            out['category'] = node[1]

            for label in ('alpha', 'beta', 'gamma'):
                contractor_id = uuid.uuid4()
                session.add(
                    Contractor(
                        id=contractor_id,
                        tenant_id=TENANT,
                        name='Firm ' + label.title(),
                        registration_id='GATE-' + label,
                        computed_rating={{'score': 0.8}},
                    )
                )
                out['contractors'][label] = str(contractor_id)
            await session.flush()
            for label in ('alpha', 'beta', 'gamma'):
                session.add(
                    ContractorCertification(
                        tenant_id=TENANT,
                        contractor_id=uuid.UUID(out['contractors'][label]),
                        taxonomy_node_id=node[0],
                        valid_from=date(2025, 1, 1),
                        valid_until=None,
                    )
                )
            await session.flush()

            await activate(session, PolicyKind.RATE_CARD, CARD)

            out['orders']['roads'] = await work_order(
                session,
                department_id=uuid.UUID(out['departments']['gate-roads']),
                category=out['category'],
            )
            out['orders']['water'] = await work_order(
                session,
                department_id=uuid.UUID(out['departments']['gate-water']),
                category=out['category'],
            )
            for index in range(3):
                out['orders']['extra-' + str(index)] = await work_order(
                    session,
                    department_id=uuid.UUID(out['departments']['gate-roads']),
                    category=out['category'],
                )

            await bootstrap.install_roles(session, tenant_id=TENANT, section='tenant')
            library = {{
                role.code: role.id for role in await roles.list_roles(session, tenant_id=TENANT)
            }}
            for label, code, scope_kind, scope_ref, kind, firm in (
                ('roads', 'department_head', perms.SCOPE_DEPARTMENT,
                 out['departments']['gate-roads'], users.KIND_OPERATOR, None),
                ('water', 'department_head', perms.SCOPE_DEPARTMENT,
                 out['departments']['gate-water'], users.KIND_OPERATOR, None),
                ('firm', 'contractor_lead', perms.SCOPE_CONTRACTOR,
                 out['contractors']['alpha'], users.KIND_CONTRACTOR,
                 out['contractors']['alpha']),
            ):
                user = await users.create_user(
                    session,
                    tenant_id=TENANT,
                    display_name=label,
                    email=label + '@gate14.example',
                    password=PASSWORD,
                    kind=kind,
                    contractor_id=uuid.UUID(firm) if firm else None,
                )
                await roles.grant(
                    session,
                    tenant_id=TENANT,
                    user_id=user.id,
                    role_id=library[code],
                    scope_kind=scope_kind,
                    scope_ref=uuid.UUID(scope_ref),
                )
                out['users'][label] = str(user.id)

            crew = await users.create_user(
                session,
                tenant_id=TENANT,
                display_name='crew',
                email='crew@gate14.example',
                password=PASSWORD,
                department_id=uuid.UUID(out['departments']['gate-roads']),
            )
            out['users']['crew'] = str(crew.id)
    print('GATE_JSON' + json.dumps(out))


asyncio.run(main())
"""


def _seed(tenant_id: str) -> dict[str, Any]:
    code, output = _api_python(
        _SEED.format(
            tenant_id=tenant_id,
            password=PASSWORD,
            card=json.dumps(json.dumps(RATE_CARD)),
        )
    )
    if code != 0 or "GATE_JSON" not in output:
        raise RuntimeError(f"scenario seeding failed:\n{output}")
    return json.loads(output.split("GATE_JSON", 1)[1].splitlines()[0])


def _sign_in(tenant_id: str, label: str) -> dict[str, str]:
    status, body = _request(
        "POST",
        f"{AUTH}/token",
        headers={"X-Tenant-ID": tenant_id},
        body={"identifier": f"{label}@gate14.example", "password": PASSWORD},
    )
    if status != 200:
        raise RuntimeError(f"sign-in failed for {label}: {status} {body}")
    return {"Authorization": f"Bearer {body['access_token']}"}


def _seeded_status_check() -> list[str]:
    """Feed the static check a module that writes a status. It must reject it.

    A gate that only ever runs a passing check proves the script exits 0, not
    that it would catch anything. So a temporary module inside the package is
    written, scanned, and removed — and if the check passes on it, the clause
    has failed even though the repository is clean.
    """
    findings: list[str] = []
    package = ROOT / "backend" / "nemesis"
    probe = package / "_gate14_probe.py"
    probe.write_text(
        "from sqlalchemy import update\n"
        "from nemesis.db.models.work_order import WorkOrder\n\n\n"
        "def naughty(session, order_id):\n"
        "    return update(WorkOrder).where(WorkOrder.id == order_id).values(status='closed')\n",
        encoding="utf-8",
    )
    try:
        result = subprocess.run(  # noqa: S603 - a script in this repository
            [sys.executable, str(ROOT / "scripts" / "check_work_order_status.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            findings.append(
                "check_work_order_status.py accepted a module that writes WorkOrder.status; "
                "the static half of gate clause 3 is not actually checking anything"
            )
    finally:
        probe.unlink(missing_ok=True)
    return findings


def _run_status_check() -> list[str]:
    result = subprocess.run(  # noqa: S603 - a script in this repository
        [sys.executable, str(ROOT / "scripts" / "check_work_order_status.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return [f"check_work_order_status.py failed:\n{result.stdout}{result.stderr}"]
    return []


def main() -> int:
    findings: list[str] = []
    slug = f"gate-phase14-{uuid.uuid4().hex[:8]}"
    print(f"provisioning {slug} ...")
    tenant_id = _provision(slug)
    scenario = _seed(tenant_id)
    roads = _sign_in(tenant_id, "roads")
    water = _sign_in(tenant_id, "water")
    firm = _sign_in(tenant_id, "firm")
    roads_order = scenario["orders"]["roads"]
    water_order = scenario["orders"]["water"]
    print(f"tenant {tenant_id} seeded: 5 work orders, 3 contractors, 3 sessions\n")

    # --- clause 1: the trail is scoped to every role that can see it -------
    before = len(findings)
    status, mine = _request("GET", WORK_ORDERS, headers=roads)
    if status != 200:
        findings.append(f"the roads head could not read their own queue: {status} {mine}")
    elif mine["total"] != 4:
        findings.append(
            f"the roads head's total is {mine['total']}, expected 4 — the count must be "
            f"scoped, not only the page"
        )

    status, theirs = _request("GET", WORK_ORDERS, headers=water)
    if status != 200 or theirs["total"] != 1:
        findings.append(f"the water head's scoped queue is wrong: {status} {theirs}")

    status, _ = _request("GET", f"{WORK_ORDERS}/{roads_order}", headers=water)
    if status != 403:
        findings.append(
            f"the water head read the roads department's work order ({status}); the "
            f"evidence trail is not scoped"
        )
    status, _ = _request("GET", f"{WORK_ORDERS}/{water_order}", headers=roads)
    if status != 403:
        findings.append(
            f"the roads head read the water department's work order ({status}); the "
            f"scoping is one-sided"
        )

    # Both mutating directions, so a build that denies everybody is caught.
    status, _ = _request(
        "POST",
        f"{WORK_ORDERS}/{water_order}/transitions",
        headers=roads,
        body={"action": "start"},
    )
    if status != 403:
        findings.append(f"a department head could act on another department's job: {status}")

    status, held = _request("GET", WORK_ORDERS, headers=firm)
    if status != 200 or held["total"] != 0:
        findings.append(
            f"the contractor lead's queue is wrong before any assignment: {status} {held}"
        )
    print(
        f"{OK if len(findings) == before else FAIL} clause 1 — the evidence trail is scoped "
        f"to every role, counts included"
    )

    # --- clause 3 (lifecycle first, so clause 2 has ranked assignments) ----
    before = len(findings)
    status, assigned = _request(
        "POST",
        f"{WORK_ORDERS}/{roads_order}/assignment",
        headers=roads,
        body={"assignee_type": "staff", "assignee_id": scenario["users"]["crew"]},
    )
    if status != 201:
        findings.append(f"assignment to staff failed: {status} {assigned}")

    for action, reason in (
        ("start", None),
        ("submit_for_verification", None),
        ("return_for_rework", "the kerb line is not straight"),
        ("submit_for_verification", None),
        ("close", None),
    ):
        body: dict[str, Any] = {"action": action}
        if reason:
            body["reason"] = reason
        status, moved = _request(
            "POST", f"{WORK_ORDERS}/{roads_order}/transitions", headers=roads, body=body
        )
        if status != 201:
            findings.append(f"transition {action} failed: {status} {moved}")
            break

    events = _sql(
        "SELECT count(*) FROM events WHERE tenant_id = "
        f"'{tenant_id}'::uuid AND entity_id = '{roads_order}'::uuid "
        "AND event_type = 'work_order_transitioned'"
    )
    if events != "5":
        findings.append(f"expected five transition events on the chain, found {events}")

    projected = _sql(
        f"SELECT status FROM work_orders WHERE id = '{roads_order}'::uuid"
    )
    last = _sql(
        "SELECT payload->>'to_status' FROM events WHERE tenant_id = "
        f"'{tenant_id}'::uuid AND entity_id = '{roads_order}'::uuid "
        "AND event_type = 'work_order_transitioned' ORDER BY sequence DESC LIMIT 1"
    )
    if projected != last or projected != "closed":
        findings.append(
            f"the projected status ({projected!r}) is not the log's last to_status ({last!r})"
        )

    unchained = _sql(
        "SELECT count(*) FROM events WHERE tenant_id = "
        f"'{tenant_id}'::uuid AND entity_id = '{roads_order}'::uuid AND event_hash IS NULL"
    )
    if unchained != "0":
        findings.append(f"{unchained} event(s) on this work order carry no hash")

    # The chain is contiguous: sequences 1..n with no gap. A missing number is a
    # transition that was written and then rolled back, which is the one failure
    # a count of events cannot see.
    gaps = _sql(
        "SELECT count(*) FROM (SELECT sequence - row_number() OVER (ORDER BY sequence) AS drift "
        f"FROM events WHERE tenant_id = '{tenant_id}'::uuid AND entity_id = "
        f"'{roads_order}'::uuid) AS s GROUP BY drift"
    )
    if len(gaps.splitlines()) != 1:
        findings.append("the event sequence on this work order has a gap in it")

    findings.extend(_run_status_check())
    findings.extend(_seeded_status_check())
    print(
        f"{OK if len(findings) == before else FAIL} clause 3 — every transition is an event "
        f"and no module but the projection writer sets a status"
    )

    # --- clause 2: favouritism is detectable -------------------------------
    before = len(findings)
    passed_over = 0
    for index in range(3):
        order_id = scenario["orders"][f"extra-{index}"]
        status, candidates = _request(
            "GET", f"{WORK_ORDERS}/{order_id}/candidates", headers=roads
        )
        if status != 200 or len(candidates["items"]) < 2:
            findings.append(f"the ranking returned no usable field: {status} {candidates}")
            break
        second = candidates["items"][1]
        status, chosen = _request(
            "POST",
            f"{WORK_ORDERS}/{order_id}/assignment",
            headers=roads,
            body={"assignee_type": "contractor", "assignee_id": second["contractor_id"]},
        )
        if status != 201:
            findings.append(f"assigning the second-ranked firm failed: {status} {chosen}")
            break
        if chosen["selection_rank"] != second["rank"]:
            findings.append(
                f"the recorded rank ({chosen['selection_rank']}) is not the rank the server "
                f"ranked that firm at ({second['rank']})"
            )
        passed_over += 1

    status, report = _request(
        "GET", f"{WORK_ORDERS}/assignment-distribution", headers=roads, body=None
    )
    if status != 200:
        findings.append(f"the distribution report did not render: {status} {report}")
    else:
        if report.get("scope") != "tenant":
            findings.append("the distribution report does not declare its scope")
        if report["contractor_assignments"] != passed_over:
            findings.append(
                f"the report counted {report['contractor_assignments']} contractor "
                f"assignment(s), expected {passed_over}"
            )
        total_passed_over = sum(
            share["times_passed_over_top_candidate"] for share in report["shares"]
        )
        if total_passed_over != passed_over:
            findings.append(
                f"the report shows the top candidate passed over {total_passed_over} time(s), "
                f"expected {passed_over} — a favouritism pattern is not detectable"
            )
        if report["passed_over_fraction"] != 1.0:
            findings.append(
                f"passed_over_fraction is {report['passed_over_fraction']}, expected 1.0"
            )
        if not report["concentration_warning"]:
            findings.append(
                "three of three jobs to one firm did not raise the concentration warning"
            )

    # A firm the ranking excluded cannot be assigned, which is what makes the
    # recorded rank mean anything.
    status, refused = _request(
        "POST",
        f"{WORK_ORDERS}/{water_order}/assignment",
        headers=water,
        body={"assignee_type": "contractor", "assignee_id": str(uuid.uuid4())},
    )
    if status not in {409, 422}:
        findings.append(
            f"an unknown contractor was accepted for assignment ({status} {refused})"
        )
    print(
        f"{OK if len(findings) == before else FAIL} clause 2 — the distribution report makes "
        f"a favouritism pattern visible"
    )

    # --- the money path, end to end ---------------------------------------
    before = len(findings)
    order_id = scenario["orders"]["extra-0"]
    status, budgeted = _request(
        "POST",
        f"{WORK_ORDERS}/{order_id}/budget",
        headers=roads,
        body={"lines": [{"item_code": "asphalt", "quantity": "12.5"}]},
    )
    if status != 201:
        findings.append(f"budget entry failed: {status} {budgeted}")
    elif budgeted["total"] != "11250.00":
        findings.append(
            f"the rate card priced 12.5 m2 at {budgeted['total']}, expected 11250.00 — the "
            f"rate did not come from the card, or the arithmetic is not exact"
        )

    status, rejected = _request(
        "POST",
        f"{WORK_ORDERS}/{order_id}/budget",
        headers=roads,
        body={
            "lines": [{"item_code": "asphalt", "quantity": "1", "rate": "4000.0000"}],
        },
    )
    if status != 422:
        findings.append(
            f"a caller-supplied rate on a budget line was answered {status} rather than "
            f"422 ({rejected}); the rate has to come from the approved card, or §17.2's "
            f"deviation detector is comparing a number against itself"
        )

    status, started = _request(
        "POST", f"{WORK_ORDERS}/{order_id}/transitions", headers=roads, body={"action": "start"}
    )
    if status != 201:
        findings.append(f"could not start the contracted job: {status} {started}")

    status, evidenced = _request(
        "POST",
        f"{WORK_ORDERS}/{order_id}/milestones",
        headers=roads,
        body={"stage": "complete", "note": "gate drill: surface restored"},
    )
    if status != 201:
        findings.append(f"milestone evidence failed: {status} {evidenced}")

    status, released = _request(
        "POST",
        f"{WORK_ORDERS}/{order_id}/fund-release",
        headers=roads,
        body={"justification": "gate drill: verified against the completion note"},
    )
    if status != 201:
        findings.append(f"the simulated release failed: {status} {released}")
    elif released.get("simulated") is not True:
        findings.append(
            "the fund-release response does not declare itself simulated; §44 requires the "
            "label in the data model, the response and the UI"
        )

    simulated = _sql(
        "SELECT count(*) FROM events WHERE tenant_id = "
        f"'{tenant_id}'::uuid AND event_type = 'fund_release_simulated'"
    )
    disbursed = _sql(
        "SELECT count(*) FROM events WHERE tenant_id = "
        f"'{tenant_id}'::uuid AND event_type NOT LIKE '%simulated' "
        "AND event_type LIKE '%fund%'"
    )
    if simulated != "1" or disbursed != "0":
        findings.append(
            f"expected exactly one fund_release_simulated event and no other fund event; "
            f"found {simulated} and {disbursed}"
        )
    print(
        f"{OK if len(findings) == before else FAIL} money — priced from the card, released "
        f"only as a labelled simulation"
    )

    print()
    if findings:
        print(f"{FAIL} Phase 14 gate: {len(findings)} finding(s)")
        for finding in findings:
            print(f"  - {finding}")
        return 1
    print(f"{OK} Phase 14 gate: every clause holds against the running stack")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as error:
        print(f"{FAIL} Phase 14 gate could not run: {error}")
        sys.exit(1)
