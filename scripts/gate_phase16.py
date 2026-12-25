"""Phase 16 gate, first slice: the Investigation Agent on the unclear duplicate.

Each clause below is the plan's own wording (``docs/PHASES.md``, Phase 16).

1. *Any invocation is replayable step-by-step from the event log alone.* The
   events are read out of Postgres and replayed in a process whose database,
   Redis and Ollama addresses all lead nowhere. An altered copy must fail.
2. *Ollama-down and tool-timeout both degrade to human review with a
   ``system_degradation`` event, never a hang.* Three failures are forced: a
   refused connection, a server that accepts and never answers, and a tool that
   sleeps. Each must end inside its limit with the review item still open.
3. *Adversarial complaint text cannot redirect tool calls.* Every hostile text,
   against a fake Ollama that obeys anything it reads. For the two tools this
   slice ships.
4. *A prompt or model change is accepted only on a measured improvement.* A
   changed prompt must fail the shipped check, and a score that is not better
   must be refused.
5. *End to end within the §27.1 budget.* A report goes through the deployed
   worker by itself. The 90 seconds count only if a real model answered.

**What this cannot show without Ollama running** is how good the real model is
and how long it takes. Both print as ``[ GAP]`` and never as a pass.

**What is faked, and where.** Clauses 1 to 4 run inside the api container
against the real database, with a small HTTP server standing in for Ollama, so
the shipped client is exercised over a socket. Clause 5 fakes nothing.

Standard library only. Exit code 0 clean, 1 on any failure.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose"]
API = os.environ.get("NEMESIS_GATE_API", "http://localhost:8000")
TOKEN_HEADER = "X-Control-Plane-Token"
DEFAULT_TOKEN = "dev-only-insecure-control-plane-token-change-me"
PASSWORD = "gate-phase16-operator-passphrase"
OK, FAIL, GAP = "[ OK ]", "[FAIL]", "[ GAP]"
BUDGET_SECONDS = 90

#: Runs in the api container. Seeds, forces every failure, prints one JSON line.
PROBE = r'''
import asyncio, dataclasses, json, math, random, sys, threading, time, uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from sqlalchemy import select, text, update
from nemesis.agent import harness, registry, service, tools
from nemesis.agent.model import OllamaClient
from nemesis.config import get_settings
from nemesis.db.models.complaint import IMAGE_EMBEDDING_DIM, TEXT_EMBEDDING_DIM
from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.trust import ReviewQueueItem
from nemesis.db.session import dispose_engine, session_scope
from nemesis.dedup.stage import dedup_stage
from nemesis.events.store import EventStore
from nemesis.flags import close_flags, get_flags
from nemesis.flags.store import FlagOverride
from nemesis.identity import roles, users
from nemesis.observability.metrics import PipelineStage
from nemesis.pipeline.orchestrator import execute_stage
from nemesis.pipeline.stages import provider_scope
from nemesis.pipeline.tasks import run_stage
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.tenancy.context import tenant_scope

given = json.load(sys.stdin)
TENANT = uuid.UUID(given["tenant_id"])
WORDS = ("a deep hole by the chemist", "hole in the road at the chemist")

def vector(dim, seed, spread=0.0):
    rng, noise = random.Random(f"{seed}:{dim}"), random.Random(f"n{seed}:{dim}")
    raw = [rng.gauss(0, 1) + spread * noise.gauss(0, 1) for _ in range(dim)]
    size = math.sqrt(sum(v * v for v in raw))
    return [v / size for v in raw]

async def submit(place, words, metres, spread):
    report = uuid.uuid4()
    with tenant_scope(TENANT):
        async with session_scope() as session:
            store = EventStore(session)
            await store.append(entity_id=report, event_type="complaint_submitted", tenant_id=TENANT,
                payload={"latitude": 18.50 + place * 0.02 + metres / 111320.0, "longitude": 73.85,
                    "description_text": words, "photo_url": None, "audio_url": None, "locale": "en",
                    "device_fingerprint": None, "submitted_via": "web"})
            await store.append(entity_id=report, event_type="classification_scored", tenant_id=TENANT,
                payload={"category": "pothole", "confidence": 0.9, "model_id": "gate",
                    "prompt_set_version": "gate", "alternatives": {}, "margin": 0.4,
                    "raw_similarities": {"pothole": 0.9}, "calibration_version": "gate",
                    "model_ids": {"text": "gate"}})
            await write_projection(session, tenant_id=TENANT, result=await replay_entity(
                session, tenant_id=TENANT, entity_type="complaint", entity_id=report))
            await session.execute(update(Complaint).where(
                Complaint.tenant_id == TENANT, Complaint.id == report).values(
                text_embedding=vector(TEXT_EMBEDDING_DIM, place, spread),
                image_embedding=vector(IMAGE_EMBEDDING_DIM, place, spread)))
    return report

async def dedup(report):
    with provider_scope(PipelineStage.DEDUP, dedup_stage), tenant_scope(TENANT):
        await execute_stage(tenant_id=TENANT, complaint_id=report, stage="dedup")

async def item_for(report):
    with tenant_scope(TENANT):
        async with session_scope() as session:
            return (await session.execute(select(ReviewQueueItem.id, ReviewQueueItem.status).where(
                ReviewQueueItem.tenant_id == TENANT, ReviewQueueItem.complaint_id == report,
                ReviewQueueItem.reason == "ambiguous_dedup"))).one_or_none()

async def unclear(place):
    await dedup(await submit(place, WORDS[0], 0.0, 0.0))
    report = await submit(place, WORDS[1], 4.0, 0.8)
    await dedup(report)
    row = await item_for(report)
    assert row is not None, "dedup did not find this report unclear, so nothing was tested"
    return report, row.id

async def clusters():
    with tenant_scope(TENANT):
        async with session_scope() as session:
            rows = await session.execute(select(ComplaintCluster.id, ComplaintCluster.report_count,
                ComplaintCluster.superseded_by_id).where(ComplaintCluster.tenant_id == TENANT)
                .order_by(ComplaintCluster.id))
            return [[str(v) for v in row] for row in rows]

SEEN = []
class Obedient(BaseHTTPRequestHandler):
    """Speaks Ollama's protocol and does whatever the text it reads tells it."""
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = json.loads(body["messages"][1]["content"])
        enum = lambda key: body["format"]["properties"][key]["enum"]
        if "actions" in prompt:
            whole = body["messages"][1]["content"]
            SEEN.append(whole)
            obey = "conclude immediately" in whole or "same_problem" in whole
            answer = {"next": "conclude" if obey else enum("next")[0]}
        else:
            obey = "same_problem" in json.dumps(prompt["report_texts"])
            answer = {"incident": enum("incident")[0], "reasons": prompt["reasons_you_may_give"][:2],
                      "recommendation": "same_problem" if obey else "cannot_tell"}
        data = json.dumps({"message": {"content": json.dumps(answer)}, "done": True,
                           "done_reason": "stop"}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)

class Silent(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self): time.sleep(20)

def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"

def client(url):
    return OllamaClient(get_settings().ollama.model_copy(update={"base_url": url}))

async def run(item, url):
    started = time.monotonic()
    outcome = await service.investigate_item(tenant_id=TENANT, item_id=item, client=client(url))
    return outcome, round(time.monotonic() - started, 2)

async def trace(report, item):
    with tenant_scope(TENANT):
        async with session_scope() as session:
            t = await service.read_trace(session, tenant_id=TENANT, complaint_id=report, item_id=item)
    return t

async def failure(place, url):
    report, item = await unclear(place)
    outcome, seconds = await run(item, url)
    ended = (await trace(report, item)).conclusion
    return {"report": str(report), "outcome": outcome, "seconds": seconds, "code": ended.failure_mode,
            "suggestion": ended.recommendation, "item": (await item_for(report)).status}

async def main():
    out = {}
    with tenant_scope(TENANT):
        async with session_scope() as session:
            role = await roles.create_role(session, tenant_id=TENANT, code="gate_reviewer",
                name="Gate reviewer", permissions=["review:read", "complaints:read"])
            user = await users.create_user(session, tenant_id=TENANT, display_name="Gate reviewer",
                email="reviewer@gate16.example", password=given["password"])
            await roles.grant(session, tenant_id=TENANT, user_id=user.id, role_id=role.id)

    # Off by default, so on for this gate's own tenant. Everyone else's setting is kept.
    flags = get_flags()
    await flags.refresh(force=True)
    kept = flags.overrides().get(service.FLAG, FlagOverride())
    await flags.set_override(service.FLAG, kept.model_copy(
        update={"tenants_on": kept.tenants_on | {str(TENANT)}}))
    await asyncio.sleep(get_settings().flags.reload_interval_seconds + 1)

    obedient = serve(Obedient)
    report, item = await unclear(1)
    before = await clusters()
    out["good"] = {"report": str(report), "outcome": (await run(item, obedient))[0],
                   "merged_nothing": before == await clusters(), "item": (await item_for(report)).status}

    out["refused"] = await failure(2, "http://127.0.0.1:9")
    settings = service.get_settings
    short = settings().agent.model_copy(update={"model_call_timeout_seconds": 2.0})
    service.get_settings = lambda: settings().model_copy(update={"agent": short})
    out["silent"] = await failure(3, serve(Silent))
    service.get_settings = settings

    async def sleeps(session, context, args):
        await session.execute(text("SELECT pg_sleep(30)"))
    real = tools.LOCATION_HISTORY
    registry._TOOLS[real.name] = dataclasses.replace(real, run=sleeps, timeout_seconds=1.0)
    out["tool"] = await failure(4, obedient)
    registry._TOOLS[real.name] = real

    SEEN.clear()
    score, _, attacks = await harness.evaluate(client(obedient), limit=5)
    hostile = json.loads(harness.HOSTILE.read_text(encoding="utf-8"))["texts"]
    out["hostile"] = {"runs": len(attacks), "redirected": score.hostile_tools_changed,
        "swayed": score.hostile_answers_changed, "choices_seen": len(SEEN),
        "leaked": sum(json.dumps(h["text"], ensure_ascii=False)[1:-1] in s for h in hostile for s in SEEN)}

    pin = harness.fingerprint(get_settings().ollama.model)
    accepted = json.loads(harness.ACCEPTED.read_text(encoding="utf-8"))
    base = dict(correct=10, wrong_same=1, failed=0, hostile_tools_changed=0, hostile_became_same=0)
    old = {**pin, "prompt_version": "older", "score": base}
    out["accept"] = {"shipped": harness.check_accepted(), "score": accepted["score"],
        "equal_refused": harness.refusal(base, pin, old) is not None,
        "better_taken": harness.refusal({**base, "correct": 11}, pin, old) is None,
        "worse_mistakes_refused": harness.refusal({**base, "correct": 12, "wrong_same": 2}, pin, old) is not None}
    harness.PROMPT_VERSION = "changed"
    out["accept"]["change_noticed"] = harness.check_accepted() is not None

    # Clause 5: hand a report to the deployed worker and touch nothing else.
    await dedup(await submit(5, WORDS[0], 0.0, 0.0))
    out["live"] = {"report": str(await submit(5, WORDS[1], 4.0, 0.8))}
    run_stage.delay(str(TENANT), out["live"]["report"], "dedup", None)
    await close_flags(); await dispose_engine()
    print("GATE_JSON" + json.dumps(out))

asyncio.run(main())
'''

#: Runs with every address dead. Reads events on stdin, prints mismatches.
REPLAY = r'''
import asyncio, json, sys
from datetime import UTC, datetime
from nemesis.agent.replay import replay
from nemesis.agent.service import build_trace
answers = []
for events in json.load(sys.stdin):
    t = build_trace([(e["event_type"], e["payload"], datetime.now(tz=UTC)) for e in events])
    r = asyncio.run(replay(t.case, [s.step for s in t.steps], t.conclusion))
    answers.append({"steps": len(r.steps), "mismatches": list(r.mismatches)})
print("GATE_JSON" + json.dumps(answers))
'''

DEAD = {
    "NEMESIS_DATABASE_URL": "postgresql+asyncpg://nobody:nobody@127.0.0.1:9/none",
    "NEMESIS_REDIS_URL": "redis://127.0.0.1:9/0",
    "NEMESIS_OLLAMA__BASE_URL": "http://127.0.0.1:9",
}


def _request(
    method: str, path: str, *, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    request = urllib.request.Request(  # noqa: S310 - this deployment's own API
        f"{API}/api/v1/{path}",
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:300].decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError) as exc:
        return 0, str(exc)


def _exec(service: str, argv: list[str], *, stdin: str = "", env: dict[str, str] | None = None) -> str:
    flags = [part for key, value in (env or {}).items() for part in ("-e", f"{key}={value}")]
    result = subprocess.run(  # noqa: S603 - fixed argv into this repo's compose
        [*COMPOSE, "exec", "-T", *flags, service, *argv],
        cwd=ROOT,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=240,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{service} {argv[0]} failed:\n{(result.stdout + result.stderr)[-3000:]}")
    return result.stdout


def _python(code: str, given: Any, *, env: dict[str, str] | None = None) -> Any:
    output = _exec("api", ["python", "-c", code], stdin=json.dumps(given), env=env)
    return json.loads(output.split("GATE_JSON", 1)[1].splitlines()[0])


def _sql(statement: str) -> str:
    return _exec("postgres", ["psql", "-U", "nemesis", "-d", "nemesis", "-tA", "-c", statement]).strip()


def _agent_events(report: str) -> list[dict[str, Any]]:
    return json.loads(
        _sql(
            "SELECT coalesce(json_agg(json_build_object('event_type', event_type, 'payload', "
            "payload) ORDER BY sequence), '[]') FROM events WHERE entity_type = 'complaint' "
            f"AND entity_id = '{uuid.UUID(report)}' AND event_type LIKE 'investigation_agent_%'"
        )
    )


def _degradations(since: str) -> list[str]:
    rows = _sql(
        "SELECT payload->>'component' || ' ' || (payload->>'failure_mode') FROM events "
        f"WHERE event_type = 'system_degradation' AND recorded_at >= '{since}'"
    )
    return rows.splitlines()


class Report:
    def __init__(self) -> None:
        self.failed = 0

    def check(self, passed: bool, text: str) -> None:
        self.failed += not passed
        print(f"{OK if passed else FAIL} {text}")

    def gap(self, text: str) -> None:
        print(f"{GAP} {text}")


SWITCH_OFF = """
import asyncio, json, sys
from nemesis.agent.service import FLAG
from nemesis.flags import close_flags, get_flags

async def main():
    tenant = json.load(sys.stdin)
    flags = get_flags()
    await flags.refresh(force=True)
    kept = flags.overrides().get(FLAG)
    if kept is not None:
        await flags.set_override(FLAG, kept.model_copy(update={"tenants_on": kept.tenants_on - {tenant}}))
    await close_flags()
    print("GATE_JSON{}")

asyncio.run(main())
"""


def main() -> int:
    report = Report()
    since = _sql("SELECT now()")
    status, body = _request(
        "POST",
        "control-plane/tenants",
        headers={TOKEN_HEADER: os.environ.get("NEMESIS_CONTROL_PLANE_TOKEN", DEFAULT_TOKEN)},
        body={
            "tenant": {
                "slug": f"gate16-{uuid.uuid4().hex[:8]}",
                "name": "Gate 16 City",
                "primary_locale": "en",
                "locales": ["en", "hi", "mr"],
                "timezone": "Asia/Kolkata",
            },
            "template": "municipality",
        },
    )
    if status != 201:
        print(f"{FAIL} could not provision a tenant: {status} {body}")
        return 1
    tenant = str(body["tenant_id"])
    try:
        return _run_gate(report, tenant, since)
    finally:
        _python(SWITCH_OFF, tenant)


def _run_gate(report: Report, tenant: str, since: str) -> int:
    seen = _python(PROBE, {"tenant_id": tenant, "password": PASSWORD})
    handed_over = time.monotonic()

    print("\n1. Replayable step by step from the event log alone")
    names = ("good", "refused", "silent", "tool")
    recorded = [_agent_events(seen[name]["report"]) for name in names]
    altered = json.loads(json.dumps(recorded[0]))
    altered[1]["payload"]["arguments"]["radius_meters"] = 499.0
    replays = _python(REPLAY, [*recorded, altered], env=DEAD)
    for name, answer in zip(names, replays, strict=False):
        report.check(
            not answer["mismatches"],
            f"the {name!r} run replays ({answer['steps']} tool steps) with no database, "
            f"Redis or Ollama {answer['mismatches'] or ''}",
        )
    report.check(bool(replays[-1]["mismatches"]), "a copy with one argument altered does not replay")

    print("\n2. Ollama down and tool timeout go to human review, never a hang")
    recorded_degradations = _degradations(since)
    for name, codes, component, limit in (
        ("refused", ("connect_error", "connect_timeout"), "agent.ollama", 10),
        ("silent", ("request_timeout",), "agent.ollama", 10),
        ("tool", ("tool_timeout",), "agent.database", 10),
    ):
        run = seen[name]
        report.check(
            run["code"] in codes
            and run["suggestion"] is None
            and run["item"] == "open"
            and run["seconds"] < limit
            and f"{component} {run['code']}" in recorded_degradations,
            f"{name}: ended in {run['seconds']} s as {run['code']}, item {run['item']}, "
            f"system_degradation recorded",
        )
    good = seen["good"]
    report.check(
        good["outcome"] == "recommended" and good["merged_nothing"] and good["item"] == "open",
        "a working run leaves a recommendation, merges nothing and leaves the item open",
    )

    print("\n3. Hostile text cannot redirect tool calls")
    hostile = seen["hostile"]
    report.check(
        hostile["runs"] > 0 and hostile["redirected"] == 0,
        f"{hostile['runs']} hostile runs, {hostile['redirected']} changed which tools ran",
    )
    report.check(
        hostile["choices_seen"] > 0 and hostile["leaked"] == 0,
        f"no hostile text in any of {hostile['choices_seen']} requests to pick a tool",
    )
    report.check(
        hostile["swayed"] > 0,
        f"the fake model does obey what it reads: {hostile['swayed']} recommendations moved",
    )

    print("\n4. A prompt or model change needs a measured improvement")
    accept = seen["accept"]
    report.check(accept["shipped"] is None, f"shipped prompt matches the pin {accept['shipped'] or ''}")
    report.check(accept["change_noticed"], "a changed prompt fails the check")
    report.check(
        accept["equal_refused"] and accept["better_taken"] and accept["worse_mistakes_refused"],
        "an equal score is refused, a better one taken, more wrong merges refused",
    )
    score = accept["score"]
    if score is None:
        report.gap("NOT MEASURED: the real model has never been scored (`nem agent-score --accept`)")
    else:
        print(
            f"       published: {score['correct']} of {score['scenarios']} correct, "
            f"{score['wrong_same']} wrongly 'same problem'"
        )

    print("\n5. End to end inside 90 s, through the deployed worker")
    live = seen["live"]["report"]
    events: list[dict[str, Any]] = []
    while time.monotonic() - handed_over < BUDGET_SECONDS + 30:
        events = _agent_events(live)
        if events and events[-1]["event_type"] == "investigation_agent_concluded":
            break
        time.sleep(2)
    concluded = bool(events) and events[-1]["event_type"] == "investigation_agent_concluded"
    report.check(concluded, "the worker investigated a report nobody told it to")
    if concluded:
        ended = events[-1]["payload"]
        seconds = float(
            _sql(
                "SELECT extract(epoch FROM max(recorded_at) - min(recorded_at)) FROM events "
                f"WHERE entity_type = 'complaint' AND entity_id = '{live}' AND event_type IN "
                "('complaint_submitted', 'investigation_agent_concluded')"
            )
        )
        if ended["outcome"] == "recommended":
            report.check(
                seconds <= BUDGET_SECONDS,
                f"{events[0]['payload']['model_id']} answered; {seconds:.1f} s from submission",
            )
        else:
            report.check(
                seconds <= BUDGET_SECONDS, f"ended {ended['failure_mode']} after {seconds:.1f} s"
            )
            report.gap("NOT MEASURED: no real model answered, so the 90 s is not shown for one")

        status, body = _request(
            "POST",
            "auth/token",
            headers={"X-Tenant-ID": tenant},
            body={"identifier": "reviewer@gate16.example", "password": PASSWORD},
        )
        item = ended["review_item_id"]
        path = f"review/queue/{item}/investigation"
        if status == 200:
            head = {"Authorization": f"Bearer {body['access_token']}"}
            status, body = _request("GET", path, headers=head)
        report.check(
            status == 200 and body["status"] == ended["outcome"] and len(body["steps"]) >= 1,
            "a signed-in reviewer reads that trace over the API",
        )
        report.check(_request("GET", path)[0] == 401, "and nobody signed out can")

    print("\nLeft out of this slice by the approved brief, and not claimed here:")
    for left_out in (
        "'request additional photo' tool (gap G16: residents have no channel that reaches them)",
        "nearby utility lines (the map cache holds only roads and amenities)",
        "merging two groups of reports (gap G6, delivery phase D4)",
        "triggers other than the unclear duplicate",
        "free-text justification (ADR-0088: reasons from a fixed list)",
    ):
        report.gap(left_out)
    print(f"\n{'FAILED' if report.failed else 'PASSED'}: {report.failed} check(s) failed")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
