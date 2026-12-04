"""Phase 15 gate, against the running stack.

The pytest suite proves the logic in one process against a throwaway database.
This proves the *deployment*: that a supervisor with nothing but an HTTP client
can submit a before/after pair, be refused when the evidence does not show a
repair, be refused again when it is the same photograph, and close the job only
once a comparison has passed — and that silence and agreement remain
distinguishable afterwards everywhere a city reads them.

The three clauses of the gate, executed in order:

1. **A closure cannot reach ``resolved`` without a passing SSIM delta —
   enforced in the state machine, not the UI.** The gate attempts ``close``
   three times on one work order: with nothing recorded, after a verification
   that failed, and after one that passed. The first two must be 409s naming the
   verification; only the third may succeed. Then the same refusal is attempted
   from the other direction — a request body carrying ``passed: true`` must be a
   422 rather than a shortcut — and ``check_closure_verification.py`` is run
   here and *seeded* with three synthetic violations it must reject, because a
   check nobody has watched fail is a script rather than a gate.
2. **An identical or near-identical after-photo is rejected.** Two shapes, and
   they are refused by different code for different reasons: the same content
   address twice is a 422 before any comparison runs, and the same photograph
   re-encoded is a 201 whose verdict names the perceptual hash. The second is
   the one that matters — the bytes differ, the picture does not, and the SSIM
   check alone would have called it "no structural change" and sent a crew back
   to a finished job.
3. **Auto-confirmed closures are distinguishable from citizen-confirmed in the
   API, the UI, and the contractor's computed rating.** Two jobs are taken to
   ``closed`` by the two different routes — one a citizen confirms over the
   citizen API, one is swept after its window expires — and then read back
   through both API surfaces: the operator record's ``confirmation_kind`` and
   the citizen's own streak, which counts the first and reports the second
   separately.

   **The screen that does react to this gets it wrong, and the gate cannot see
   that.** ``realtime/envelope.py`` publishes ``auto_confirmed`` on
   ``citizen_confirmed`` so that a browser can tell the two apart, and
   ``frontend/src/clay/live.ts`` ignores it — the scene renders both endings
   identically. A gate that drives HTTP cannot catch a browser ignoring a field
   it was given; it is recorded as B-15.9 and G18 instead.

   **The third surface is a declared gap and the gate says so rather than
   passing quietly.** A contractor's computed rating is Phase 17's; nothing
   computes one yet. What this gate can check is that the input has not been
   collapsed — the distinction is on the work order for Phase 17 to read, and no
   closure writes ``contractors.computed_rating`` today — so that is what it
   checks, and it prints the gap. The public ward summary reports
   ``auto_confirmed_resolutions`` separately as well; it is not exercised here
   because §26.4's k-anonymity floor suppresses a two-report ward, and seeding a
   ward past that floor would make this gate a test of the suppression rule.

**One thing is faked and it is the clock.** A confirmation window cannot
elapse inside a gate — the policy seeded here shortens it to an hour and even
that is an hour too long — so the pending window is moved wholesale into the
past with SQL and the real Beat task is then run. Nothing else is simulated:
no verdict is written, no status is set, no event is forged. The sweep that closes the job is
``nemesis.closure.sweep_confirmations`` itself.

Standard library only. Exit code 0 clean, 1 on any failure.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Final

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose"]
API = "http://localhost:8000"
AUTH = f"{API}/api/v1/auth"
WORK_ORDERS = f"{API}/api/v1/work-orders"
CLOSURES = f"{API}/api/v1/closures"
CONTROL_PLANE = f"{API}/api/v1/control-plane"

TOKEN_HEADER = "X-Control-Plane-Token"
DEFAULT_TOKEN = "dev-only-insecure-control-plane-token-change-me"
DEVICE_HEADER = "X-Nemesis-Device"

CHECK_SCRIPT = "check_closure_verification.py"

OK, FAIL, GAP = "[ OK ]", "[FAIL]", "[ GAP]"

PASSWORD = "gate-phase15-operator-passphrase"

#: The device the gate's citizen presents. §22.1 collects no citizen accounts,
#: so this string is the whole of their identity — which is the argument
#: ADR-0078 makes and the reason the streak is not a queue lever.
CITIZEN_DEVICE = "gate15-device-" + "0" * 16

#: A short window, so that moving ``expires_at`` into the past is a nudge rather
#: than a rewrite of history. One hour and not the 48-hour default because the
#: gate is about the branch, not about the duration.
CLOSURE_POLICY: dict[str, Any] = {
    "ssim_threshold": 0.90,
    "min_perceptual_distance": 3,
    "confirmation_window_hours": 1,
    "auto_confirm_unconfirmed": True,
    "notification_channels": ["push", "in_app"],
    "dispute_reopens_work_order": True,
    "streak_display_minimum": 1,
}

#: The three violations ``check_closure_verification.py`` must reject, as
#: ``(label, module body)``. One per rule the script states, because a gate that
#: seeded only the first would leave the other two unproven.
PROBES: Final[tuple[tuple[str, str], ...]] = (
    (
        "a second appender of ssim_verification_completed",
        "from nemesis.events.store import EventStore\n\n\n"
        "async def naughty(session, order_id):\n"
        "    return await EventStore(session).append(\n"
        "        entity_id=order_id,\n"
        '        event_type="ssim_verification_completed",\n'
        '        payload={"passed": True},\n'
        "    )\n",
    ),
    (
        "a second writer of the verdict columns",
        "from sqlalchemy import update\n"
        "from nemesis.db.models.work_order import WorkOrder\n\n\n"
        "def naughty(order_id):\n"
        "    return update(WorkOrder).where(WorkOrder.id == order_id).values(\n"
        "        ssim_passed=True\n"
        "    )\n",
    ),
    (
        "a prioritising module reading the §21.3 streak",
        "from nemesis.closure import streaks\n\n\n"
        "__all__ = [\"streaks\"]\n",
    ),
)

#: Where each probe has to live for the rule it breaks to apply. The third must
#: be under a prioritising path; the first two may be anywhere in the package.
PROBE_PATHS: Final[tuple[str, ...]] = (
    "_gate15_probe.py",
    "_gate15_probe.py",
    "severity/_gate15_probe.py",
)


def _request(
    method: str, url: str, *, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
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
    result = subprocess.run(  # noqa: S603 - fixed argv into this repo's compose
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
    result = subprocess.run(  # noqa: S603 - fixed argv into this repo's compose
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
                "name": "Gate 15 City",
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


#: The seeding snippet.
#:
#: **The photograph generator is inlined rather than imported from
#: ``tests/closure_fixtures.py``**, deliberately. The test tree happens to be
#: mounted into the api container today, and a gate that depended on that would
#: be a gate that stops working in an image built without it — and would be
#: asserting the deployment against the suite's own fixtures rather than against
#: arithmetic. The numbers this pair produces are recorded in
#: ``nemesis/closure/imaging.py`` and held by ``test_closure_imaging.py``; if the
#: two generators ever disagree, the verification below fails loudly, which is
#: the behaviour worth having.
#:
#: Two work orders, both in ``pending_verification``, each with one reporter
#: whose device fingerprint is the gate's citizen: one job is taken to
#: ``closed`` by a confirmation and the other by the sweep, which is what
#: clause 3 compares.
_SEED = """
import asyncio, hashlib, io, json, math, uuid
from datetime import UTC, datetime, timedelta
from PIL import Image
from sqlalchemy import func, select
from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.organisation import Department
from nemesis.db.models.taxonomy import TaxonomyNode
from nemesis.db.models.trust import SubmissionMedia
from nemesis.db.session import session_scope
from nemesis.domain.lifecycle import AssigneeType, WorkOrderAction
from nemesis.events.store import EventStore
from nemesis.identity import bootstrap, roles, users
from nemesis.identity import permissions as perms
from nemesis.policy import service as policy_service
from nemesis.policy.documents import AssignmentPolicy, PolicyKind
from nemesis.policy.resolver import RESOLVER
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope
from nemesis.trust import stores
from nemesis.workflow import assignment, transitions

TENANT = uuid.UUID('{tenant_id}')
PASSWORD = '{password}'
POLICY = json.loads({policy})
DEVICE = '{device}'
NOW = datetime.now(tz=UTC) - timedelta(hours=6)
WIDTH, HEIGHT = 320, 240
POTHOLE = (96, 128, 176, 192)


def photograph(repaired=False, quality=88):
    pixels = bytearray(WIDTH * HEIGHT)
    for y in range(HEIGHT):
        for x in range(WIDTH):
            if y < 70:
                value = 170 + y * 0.4 + 8 * math.sin(x / 41.0)
            else:
                value = (
                    112
                    + 22 * math.sin(x / 17.0 + y / 23.0)
                    + 13 * math.cos(x / 7.0 - y / 11.0)
                    + 9 * math.sin((x + y) / 5.0)
                )
                if 150 < x < 172:
                    value = 205 + 10 * math.sin(y / 9.0)
            pixels[y * WIDTH + x] = max(0, min(255, int(value)))
    left, top, right, bottom = POTHOLE
    cx, cy = (left + right) / 2, (top + bottom) / 2
    for y in range(top, bottom):
        for x in range(left, right):
            inside = (
                ((x - cx) / ((right - left) / 2)) ** 2
                + ((y - cy) / ((bottom - top) / 2)) ** 2
            )
            if inside > 1:
                continue
            value = (
                96 + 5 * math.sin((x + y) / 13.0)
                if repaired
                else 42 + 34 * math.sin(x / 4.0) * math.cos(y / 3.0)
            )
            pixels[y * WIDTH + x] = max(0, min(255, int(value)))
    buffer = io.BytesIO()
    Image.frombytes('L', (WIDTH, HEIGHT), bytes(pixels)).convert('RGB').save(
        buffer, format='JPEG', quality=quality
    )
    return buffer.getvalue()


def recoded(data, quality=70):
    with Image.open(io.BytesIO(data)) as image:
        buffer = io.BytesIO()
        image.convert('RGB').save(buffer, format='JPEG', quality=quality)
    return buffer.getvalue()


def point():
    return func.ST_SetSRID(func.ST_MakePoint(73.85, 18.52), 4326)


async def activate(session, kind, body):
    version = await policy_service.draft(
        session, tenant_id=TENANT, kind=kind, body=body, change_reason='gate 15'
    )
    for verb in (policy_service.submit_for_review, policy_service.approve):
        await verb(
            session, tenant_id=TENANT, kind=kind, revision=version.revision, reason='gate 15'
        )
    await policy_service.activate(
        session, tenant_id=TENANT, kind=kind, revision=version.revision, reason='gate 15'
    )
    RESOLVER.invalidate(tenant_id=TENANT)


async def store_media(session, complaint_id, data):
    digest = hashlib.sha256(data).hexdigest()
    redacted = stores.redacted_store()
    path = redacted.path_for(digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    session.add(
        SubmissionMedia(
            tenant_id=TENANT,
            complaint_id=complaint_id,
            kind='image',
            content_type='image/jpeg',
            quarantine_uri='nemesis+quarantine://ff/' + 'f' * 64 + '.jpg',
            quarantine_sha256=hashlib.sha256(b'q' + data).hexdigest(),
            redacted_uri=redacted.uri_for(digest),
            redacted_sha256=digest,
            detector_id='gate:detector@1',
            faces_detected=0,
            faces_blurred=0,
            captured_or_reported_at=NOW,
            purge_raw_after=NOW + timedelta(days=30),
            purge_exif_after=NOW + timedelta(days=90),
        )
    )
    await session.flush()
    return digest


async def job(session, *, department_id, category, crew_id, index):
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
    complaint_id = uuid.uuid4()
    reported_at = NOW + timedelta(minutes=index)
    session.add(
        Complaint(
            id=complaint_id,
            tenant_id=TENANT,
            status='clustered',
            category=category,
            description_text='gate 15 drill',
            location=point(),
            reported_at=reported_at,
            cluster_id=cluster_id,
            ward='gate-ward',
            severity_score=7.0,
            version=1,
        )
    )
    await session.flush()
    events = EventStore(session)
    await events.append(
        entity_id=complaint_id,
        event_type='complaint_submitted',
        payload={{
            'latitude': 18.52,
            'longitude': 73.85,
            'description_text': 'gate 15 drill',
            'photo_url': None,
            'audio_url': None,
            'locale': 'en',
            'device_fingerprint': DEVICE,
            'submitted_via': 'web',
        }},
        tenant_id=TENANT,
        occurred_at=reported_at,
    )
    await events.append(
        entity_id=complaint_id,
        event_type='complaint_clustered',
        payload={{
            'cluster_id': str(cluster_id),
            'outcome': 'distinct',
            'combined_confidence': None,
            'policy_version': 'dedup_thresholds@1',
        }},
        tenant_id=TENANT,
        occurred_at=reported_at,
    )
    projection = await replay_entity(
        session, tenant_id=TENANT, entity_type='complaint', entity_id=complaint_id
    )
    await write_projection(session, tenant_id=TENANT, result=projection)

    order_id = uuid.uuid4()
    await events.append(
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
    projection = await replay_entity(
        session, tenant_id=TENANT, entity_type='work_order', entity_id=order_id
    )
    await write_projection(session, tenant_id=TENANT, result=projection)
    await assignment.assign(
        session,
        tenant_id=TENANT,
        work_order_id=order_id,
        assignee_type=AssigneeType.STAFF,
        assignee_id=crew_id,
        policy=AssignmentPolicy(),
        actor_id=None,
        actor_label='dispatcher',
        now=NOW + timedelta(minutes=1),
    )
    for offset, action in enumerate(
        (WorkOrderAction.START, WorkOrderAction.SUBMIT_FOR_VERIFICATION), start=2
    ):
        await transitions.transition(
            session,
            tenant_id=TENANT,
            work_order_id=order_id,
            action=action,
            actor_id=crew_id,
            actor_label='crew',
            now=NOW + timedelta(minutes=offset),
        )
    return str(order_id), complaint_id


async def main():
    out = {{'orders': {{}}, 'media': {{}}}}
    async with session_scope() as session:
        with tenant_scope(TENANT):
            department_id = uuid.uuid4()
            session.add(
                Department(
                    id=department_id,
                    tenant_id=TENANT,
                    name='Gate Roads',
                    code='gate-roads',
                    kind='department',
                    path='gate-roads',
                    depth=0,
                    is_active=True,
                    version=1,
                )
            )
            await session.flush()

            node = (
                await session.execute(
                    select(TaxonomyNode.key)
                    .where(TaxonomyNode.tenant_id == TENANT, TaxonomyNode.depth == 0)
                    .order_by(TaxonomyNode.key)
                    .limit(1)
                )
            ).first()
            if node is None:
                raise SystemExit('the municipality template seeded no taxonomy')
            category = node[0]

            await activate(session, PolicyKind.CLOSURE_POLICY, POLICY)

            await bootstrap.install_roles(session, tenant_id=TENANT, section='tenant')
            library = {{
                role.code: role.id for role in await roles.list_roles(session, tenant_id=TENANT)
            }}
            crew = await users.create_user(
                session,
                tenant_id=TENANT,
                display_name='crew',
                email='crew@gate15.example',
                password=PASSWORD,
                department_id=department_id,
            )
            head = await users.create_user(
                session,
                tenant_id=TENANT,
                display_name='head',
                email='head@gate15.example',
                password=PASSWORD,
            )
            await roles.grant(
                session,
                tenant_id=TENANT,
                user_id=head.id,
                role_id=library['department_head'],
                scope_kind=perms.SCOPE_DEPARTMENT,
                scope_ref=department_id,
            )

            # Oldest first, and the order is load-bearing: the streak walks a
            # citizen's reports newest-first, so the auto-confirmed one has to sit
            # behind the confirmed one for 'a run that breaks' to mean anything.
            for index, label in enumerate(('swept', 'gate', 'confirmed')):
                order_id, complaint_id = await job(
                    session,
                    department_id=department_id,
                    category=category,
                    crew_id=crew.id,
                    index=index,
                )
                out['orders'][label] = order_id
                if label == 'gate':
                    original = photograph()
                    out['media']['before'] = await store_media(session, complaint_id, original)
                    out['media']['after'] = await store_media(
                        session, complaint_id, photograph(repaired=True)
                    )
                    out['media']['resubmitted'] = await store_media(
                        session, complaint_id, recoded(original)
                    )
                else:
                    await store_media(session, complaint_id, photograph())
                    await store_media(session, complaint_id, photograph(repaired=True))
    print('GATE_JSON' + json.dumps(out))


asyncio.run(main())
"""


def _seed(tenant_id: str) -> dict[str, Any]:
    code, output = _api_python(
        _SEED.format(
            tenant_id=tenant_id,
            password=PASSWORD,
            policy=json.dumps(json.dumps(CLOSURE_POLICY)),
            device=CITIZEN_DEVICE,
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
        body={"identifier": f"{label}@gate15.example", "password": PASSWORD},
    )
    if status != 200:
        raise RuntimeError(f"sign-in failed for {label}: {status} {body}")
    return {"Authorization": f"Bearer {body['access_token']}"}


def _checker_argv() -> list[str]:
    """The interpreter the static check needs, which is not always this one.

    ``scripts/_interpreter.py`` refuses to run a host-side AST check on
    anything below 3.12, for a good reason: the backend uses PEP 695 and a 3.11
    ``ast`` would report every module using it as unreadable. CI runs 3.12, so
    there this is ``sys.executable``.

    A developer's laptop is often not CI. Rather than report a clean clause as
    "could not check" — the one outcome a gate must never produce — this
    borrows a 3.12 from Docker, which is running anyway because the rest of the
    gate needs the stack. The repository is mounted read-write because the
    seeded probes below write a module into it; nothing else in the image is
    trusted with anything, so it gets no network and one command.
    """
    if sys.version_info >= (3, 12):
        return [sys.executable, str(ROOT / "scripts" / CHECK_SCRIPT)]
    return [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{ROOT.as_posix()}:/repo",
        "-w",
        "/repo",
        "python:3.12-slim",
        "python",
        f"scripts/{CHECK_SCRIPT}",
    ]


def _run_closure_check() -> tuple[int, str]:
    result = subprocess.run(  # noqa: S603 - a script in this repository
        _checker_argv(),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr


def _closure_check_findings() -> list[str]:
    code, output = _run_closure_check()
    if code != 0:
        return [CHECK_SCRIPT + " failed:" + chr(10) + output]
    return []


def _seeded_closure_checks() -> list[str]:
    """Feed the static check each violation it claims to catch. It must reject all.

    A gate that only ever runs a passing check proves the script exits 0, not
    that it would catch anything. So three temporary modules are written one at
    a time inside the package, scanned, and removed — and if the check passes
    on any of them, the clause has failed even though the repository is clean.
    """
    findings: list[str] = []
    package = ROOT / "backend" / "nemesis"
    for (label, body), relative in zip(PROBES, PROBE_PATHS, strict=True):
        probe = package / relative
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text(body, encoding="utf-8")
        try:
            code, _ = _run_closure_check()
            if code == 0:
                findings.append(
                    f"{CHECK_SCRIPT} accepted {label}; the static half of the Phase 15 "
                    f"gate is not actually checking that rule"
                )
        finally:
            probe.unlink(missing_ok=True)
    return findings


def main() -> int:
    findings: list[str] = []
    slug = f"gate-phase15-{uuid.uuid4().hex[:8]}"
    print(f"provisioning {slug} ...")
    tenant_id = _provision(slug)
    scenario = _seed(tenant_id)
    head = _sign_in(tenant_id, "head")
    citizen = {DEVICE_HEADER: CITIZEN_DEVICE, "X-Tenant-ID": tenant_id}
    gate_order = scenario["orders"]["gate"]
    media = scenario["media"]
    print(
        f"tenant {tenant_id} seeded: 3 work orders in pending_verification, "
        f"3 redacted artefacts, 3 sessions\n"
    )

    # --- clause 1: no closure without a passing comparison -----------------
    before = len(findings)

    status, body = _request(
        "POST",
        f"{WORK_ORDERS}/{gate_order}/transitions",
        headers=head,
        body={"action": "close"},
    )
    if status != 409:
        findings.append(
            f"an unverified work order was closed with {status}; the Phase 15 gate clause "
            f"is not enforced in the state machine"
        )
    elif "verification" not in json.dumps(body).lower():
        findings.append(f"the refusal does not name the missing verification: {body}")

    status, body = _request(
        "POST",
        f"{WORK_ORDERS}/{gate_order}/closure/verification",
        headers=head,
        body={
            "before_media_sha256": media["before"],
            "after_media_sha256": media["after"],
            "passed": True,
        },
    )
    if status != 422:
        findings.append(
            f"the API accepted a request body asserting its own verdict ({status}); "
            f"'the server decides' is the clause at its entrance"
        )

    status, verdict = _request(
        "POST",
        f"{WORK_ORDERS}/{gate_order}/closure/verification",
        headers=head,
        body={
            "before_media_sha256": media["before"],
            "after_media_sha256": media["resubmitted"],
        },
    )
    if status != 201:
        findings.append(f"a failing comparison was not recorded: {status} {verdict}")
    elif verdict["passed"] is not False:
        findings.append(f"a re-encode of the before photograph passed: {verdict}")

    # Back in `in_progress`; walk it forward and try to close on the failure.
    status, _ = _request(
        "POST",
        f"{WORK_ORDERS}/{gate_order}/transitions",
        headers=head,
        body={"action": "submit_for_verification"},
    )
    if status not in (200, 201):
        findings.append(f"the job could not be resubmitted after a failed verification: {status}")
    status, body = _request(
        "POST",
        f"{WORK_ORDERS}/{gate_order}/transitions",
        headers=head,
        body={"action": "close"},
    )
    if status != 409:
        findings.append(
            f"a work order whose verification FAILED was closed with {status}; this is the "
            f"attempt a department actually makes"
        )

    status, verdict = _request(
        "POST",
        f"{WORK_ORDERS}/{gate_order}/closure/verification",
        headers=head,
        body={
            "before_media_sha256": media["before"],
            "after_media_sha256": media["after"],
        },
    )
    if status != 201 or verdict.get("passed") is not True:
        findings.append(
            f"the repaired pair did not verify: {status} {verdict}. The measurements are "
            f"recorded in nemesis/closure/imaging.py and held by test_closure_imaging.py"
        )
    elif verdict["ssim_score"] > verdict["ssim_threshold"]:
        findings.append(f"a verdict passed above its own threshold: {verdict}")
    elif verdict["resolved_complaints"] != 1:
        findings.append(f"the report was not resolved by the verification: {verdict}")

    resolved = _sql(
        f"SELECT count(*) FROM complaints WHERE tenant_id = '{tenant_id}' "
        f"AND status = 'resolved';"
    )
    if resolved != "1":
        findings.append(
            f"{resolved} report(s) reached 'resolved', expected 1 — the clause is about "
            f"the report's status, not the job's"
        )

    status, _ = _request(
        "POST",
        f"{WORK_ORDERS}/{gate_order}/transitions",
        headers=head,
        body={"action": "close"},
    )
    if status not in (200, 201):
        findings.append(f"a verified job could not be closed: {status}")

    findings.extend(_closure_check_findings())
    findings.extend(_seeded_closure_checks())
    print(
        f"{OK if len(findings) == before else FAIL} clause 1 — no closure reaches resolved "
        f"without a passing comparison, and the static check rejects all three back doors"
    )

    # --- clause 2: a resubmitted photograph is rejected --------------------
    before = len(findings)
    confirmed_order = scenario["orders"]["confirmed"]

    status, body = _request(
        "POST",
        f"{WORK_ORDERS}/{confirmed_order}/closure/verification",
        headers=head,
        body={
            "before_media_sha256": media["before"],
            "after_media_sha256": media["before"],
        },
    )
    if status != 422:
        findings.append(
            f"the same content address twice was accepted as a pair ({status}); it is "
            f"refused before the comparison so that the message names the client bug"
        )

    status, verdict = _request(
        "POST",
        f"{WORK_ORDERS}/{confirmed_order}/closure/verification",
        headers=head,
        body={
            "before_media_sha256": media["before"],
            "after_media_sha256": media["resubmitted"],
        },
    )
    if status != 201:
        findings.append(f"the re-encoded pair was not judged: {status} {verdict}")
    else:
        if verdict["failure_reason"] != "photograph_resubmitted":
            findings.append(
                f"a re-encode of the same photograph was refused as "
                f"{verdict['failure_reason']!r} rather than as a resubmission; the SSIM "
                f"check alone sends a crew back to a finished job"
            )
        if verdict["perceptual_hash_matched"] is not True:
            findings.append(f"the perceptual-hash guard did not fire: {verdict}")
        if verdict["perceptual_hash_distance"] != 0:
            findings.append(
                f"a re-encode moved the perceptual hash by "
                f"{verdict['perceptual_hash_distance']} bits; the measured table in "
                f"ClosurePolicy.min_perceptual_distance says 0"
            )
    print(
        f"{OK if len(findings) == before else FAIL} clause 2 — an identical and a "
        f"near-identical after-photograph are both rejected, and for different reasons"
    )

    # --- clause 3: silence and agreement stay distinguishable --------------
    before = len(findings)

    # The confirmed arm.
    status, _ = _request(
        "POST",
        f"{WORK_ORDERS}/{confirmed_order}/transitions",
        headers=head,
        body={"action": "submit_for_verification"},
    )
    status, verdict = _request(
        "POST",
        f"{WORK_ORDERS}/{confirmed_order}/closure/verification",
        headers=head,
        body={
            "before_media_sha256": media["before"],
            "after_media_sha256": media["after"],
        },
    )
    if status != 201 or verdict.get("passed") is not True:
        findings.append(f"the confirmed arm could not be verified: {status} {verdict}")

    # Every verified job in this gate was reported by the same device, so the
    # citizen's inbox holds a window per job and the one to answer is selected
    # by work order rather than by position. A gate that asserted "exactly one
    # pending" would be asserting its own seeding, not the surface.
    status, pending = _request("GET", f"{CLOSURES}/pending", headers=citizen)
    windows = {
        row["work_order_id"]: row for row in (pending or {}).get("confirmations", [])
    }
    if status != 200 or confirmed_order not in windows:
        findings.append(f"the citizen was not asked about the confirmed arm: {status} {pending}")
    else:
        window = windows[confirmed_order]
        if window["silence_auto_confirms"] is not True:
            findings.append(
                "the citizen was not told that silence counts as agreement; §21.2 requires "
                "the auto-confirmation to be visible"
            )
        status, answer = _request(
            "POST",
            f"{CLOSURES}/{window['confirmation_id']}/response",
            headers=citizen,
            body={"confirmed": True},
        )
        if status != 201 or answer.get("work_order_status") != "closed":
            findings.append(f"the citizen's confirmation did not close the job: {status} {answer}")

    # The swept arm: verify, then move the clock and run the real Beat task.
    swept_order = scenario["orders"]["swept"]
    status, _ = _request(
        "POST",
        f"{WORK_ORDERS}/{swept_order}/closure/verification",
        headers=head,
        body={
            "before_media_sha256": media["before"],
            "after_media_sha256": media["after"],
        },
    )
    if status != 201:
        findings.append(f"the swept arm could not be verified: {status}")
    # The whole window is moved, not just its end: the table carries
    # `ck_closure_confirmations_window_has_width`, so an expiry before the
    # request is not a row the database will hold — and a gate that worked
    # around that constraint would be testing a state production cannot reach.
    _sql(
        f"UPDATE closure_confirmations "
        f"SET requested_at = now() - interval '2 hours', "
        f"    expires_at = now() - interval '1 minute' "
        f"WHERE tenant_id = '{tenant_id}' AND work_order_id = '{swept_order}' "
        f"AND outcome = 'pending';"
    )
    code, output = _api_python(
        "from nemesis.closure.tasks import sweep_confirmations;"
        "print('SWEEP' + __import__('json').dumps(sweep_confirmations()))"
    )
    if code != 0 or "SWEEP" not in output:
        findings.append(f"the closure sweep task failed:\n{output}")
    else:
        result = json.loads(output.split("SWEEP", 1)[1].splitlines()[0])
        if result["auto_confirmed"] != 1:
            findings.append(
                f"the sweep auto-confirmed {result['auto_confirmed']} job(s), expected 1: "
                f"{result}"
            )

    # Surface 1: the operator record.
    kinds = {}
    for label, order_id in (("confirmed", confirmed_order), ("swept", swept_order)):
        status, record = _request("GET", f"{WORK_ORDERS}/{order_id}/closure", headers=head)
        if status != 200:
            findings.append(f"the {label} closure record is unreadable: {status} {record}")
            continue
        kinds[label] = record.get("confirmation_kind")
        if record.get("status") != "closed":
            findings.append(f"the {label} arm is {record.get('status')}, expected closed")
    if kinds.get("confirmed") != "citizen_confirmed":
        findings.append(
            f"a citizen-confirmed closure reads as {kinds.get('confirmed')!r} in the API"
        )
    if kinds.get("swept") != "auto_unconfirmed":
        findings.append(
            f"an auto-confirmed closure reads as {kinds.get('swept')!r} in the API; §44 "
            f"requires it to stay distinguishable from a real confirmation"
        )
    if kinds.get("confirmed") == kinds.get("swept"):
        findings.append("the API cannot tell silence from agreement")

    # Surface 2: the citizen's own streak.
    status, streak = _request("GET", f"{CLOSURES}/streak", headers=citizen)
    if status != 200:
        findings.append(f"the citizen's streak is unreadable: {status} {streak}")
    else:
        if streak.get("auto_confirmed_closures") != 1:
            findings.append(
                f"the streak reports {streak.get('auto_confirmed_closures')} auto-confirmed "
                f"closure(s), expected 1: {streak}"
            )
        if streak.get("verified_closures") != 1:
            findings.append(
                f"the streak reports {streak.get('verified_closures')} confirmed closure(s), "
                f"expected 1 — the confirmed arm, and nothing else: {streak}"
            )
        if streak.get("streak") != 1:
            findings.append(
                f"the streak is {streak.get('streak')}, expected 1: the newest report was "
                f"confirmed, and the run then breaks at the next one rather than counting "
                f"a closure nobody answered: {streak}"
            )

    # Surface 3: the contractor's computed rating, which does not exist yet.
    ratings = _sql(
        f"SELECT count(*) FROM contractors WHERE tenant_id = '{tenant_id}' "
        f"AND computed_rating IS NOT NULL AND computed_rating::text <> '{{}}';"
    )
    if ratings != "0":
        findings.append(
            f"{ratings} contractor(s) carry a computed rating after a closure, but nothing "
            f"in Phase 15 computes one — a rating written here would be a number with no "
            f"stated formula"
        )

    print(
        f"{OK if len(findings) == before else FAIL} clause 3 — silence and agreement are "
        f"distinguishable in the operator API and in the citizen's streak"
    )
    print(
        f"{GAP} clause 3, third surface — a contractor's computed rating is Phase 17's and "
        f"nothing computes one yet. The gate asserts the input is not collapsed and that no "
        f"closure writes a rating; it cannot assert a formula that does not exist."
    )

    print()
    if findings:
        print(f"{FAIL} Phase 15 gate: {len(findings)} finding(s)")
        for finding in findings:
            print(f"  - {finding}")
        return 1
    print(f"{OK} Phase 15 gate: the closure loop holds against the running stack")
    return 0


if __name__ == "__main__":
    sys.exit(main())
