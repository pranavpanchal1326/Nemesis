"""What happens in the demo city, once ``seed_demo`` has provisioned it.

Residents file reports in three languages; the pipeline reads them; and a few of
the jobs that come out are assigned, worked, photographed, verified and answered.

**Everything here is a request somebody could have made.** Each step is the same
HTTP call the citizen app, the console or the field app makes, with the account
or the device that would make it. Nothing writes to the database and nothing
states a result: a job reaches ``closed`` because a crew's photographs passed the
server's comparison and the resident's device answered yes. If the pipeline reads
a report differently from the person who wrote this file, the city shows what the
pipeline said.

**One thing takes an hour.** "Nobody answered" is decided by the clock: the
closure sweep records it when the resident's window expires, and the shortest
window a policy accepts is one hour. So the seeder leaves one repair unanswered
and says when it will close itself, rather than moving a timestamp to pretend.
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import seed_demo
from demo_reports import CROWDS, DANGERS, REPORTS

ROOT: Final = Path(__file__).resolve().parent.parent
API: Final = f"{seed_demo.BASE}/api/v1"
DEVICE_HEADER: Final = "X-Nemesis-Device"

# --------------------------------------------------------------------------
# The city's own policies
# --------------------------------------------------------------------------

_RULES: Final = (
    (
        "roads",
        "Potholes and footpaths go to Roads",
        ("roads.pothole", "roads.footpath"),
        "PWD-ROADS",
    ),
    ("drains", "Drains go to Drains", ("water.drain",), "PWD-DRAINS"),
    ("water", "Leaks go to Water supply", ("water.leak",), "WATER"),
    ("lighting", "Lamps and wiring go to Electrical", ("light.out", "light.exposed"), "ELEC"),
    ("waste", "Waste goes to Solid waste", ("waste.dumping", "waste.uncollected"), "SWM"),
)

#: Kind → (document, why). Written only where the city has none of its own.
POLICIES: Final[dict[str, tuple[dict[str, Any], str]]] = {
    # One rule per department, and no catch-all: a report no rule matches should
    # be seen as unrouted rather than land on somebody who cannot act on it.
    "routing_rules": (
        {
            "rules": [
                {
                    "rule_id": rule_id,
                    "display_name": name,
                    "condition": f"category in {categories}"
                    if len(categories) > 1
                    else f"category == '{categories[0]}'",
                    "department_code": department,
                }
                for rule_id, name, categories, department in _RULES
            ]
        },
        "Every category the demo city declares has a department that answers for it.",
    ),
    # The platform's defaults suit neither encoder's scale: e5's similarities sit
    # within a few hundredths of each other, and at the default temperature most
    # of this city's reports got no category at all.
    "perception_calibration": (
        {"default_temperature": 0.012, "image_weight": 0.25},
        "Measured on 2026-12-24 against the shipped encoders: the 56 texts in "
        "scripts/demo_reports.py, each with 3 drawings of its category. 153 of 168 "
        "read correctly, 11 went to a person, 4 were wrong. The two numbers were "
        "chosen on those same texts, so this describes the demo and predicts "
        "nothing about a real city.",
    ),
    "closure_policy": (
        {"confirmation_window_hours": 1, "dispute_reopens_work_order": False},
        "One hour instead of 48, so that a repair nobody answers about can be seen "
        "to close unconfirmed on the day the demo is seeded. A dispute stays "
        "disputed until somebody reopens it, so the board has one to show.",
    ),
}


#: Provisioning writes the platform's defaults as a tenant's first revision, so
#: for these kinds revision 1 means nobody has decided anything yet. It writes no
#: routing rules, so any revision of those is somebody's.
_PROVISIONED: Final[dict[str, int]] = {"perception_calibration": 1, "closure_policy": 1}


def configure(headers: dict[str, str]) -> int:
    """Give the city the policies it has not already got one of."""
    written = []
    for kind, (document, reason) in POLICIES.items():
        base = f"{seed_demo.CONTROL_PLANE}/policies/{kind}"
        status, active = seed_demo._request("GET", f"{base}/active", headers=headers)
        revision = active.get("revision") if status == 200 and isinstance(active, dict) else None
        if revision is not None and revision > _PROVISIONED.get(kind, 0):
            continue  # somebody has decided this one already
        status, draft = seed_demo._request(
            "POST", base, headers=headers, body={"body": document, "change_reason": reason}
        )
        if status != 201 or not isinstance(draft, dict):
            sys.stderr.write(f"{seed_demo.FAIL} {kind} refused - {status}: {draft}\n")
            return 1
        for verb in ("submit", "approve", "activate"):
            status, answer = seed_demo._request(
                "POST",
                f"{base}/{draft['revision']}/{verb}",
                headers=headers,
                body={"reason": reason},
            )
            if status != 200:
                sys.stderr.write(f"{seed_demo.FAIL} {kind} {verb} - {status}: {answer}\n")
                return 1
        written.append(kind)
    said = f"activated {', '.join(written)}" if written else "already has its own"
    sys.stdout.write(f"{seed_demo.OK} policies: {said}.\n")
    return 0


# --------------------------------------------------------------------------
# The residents
# --------------------------------------------------------------------------

#: Enough for every ward to publish figures: under five reports the public
#: surface withholds a ward's numbers, however many of them were repaired.
REPORTS_PER_WARD: Final = 6


@dataclass
class Report:
    """One resident's report, and what the pipeline has made of it so far."""

    category: str
    locale: str
    text: str
    ward: str
    latitude: float
    longitude: float
    #: One citizen, one device. It is also how they answer about the repair.
    device: str = field(default_factory=lambda: f"demo-{uuid.uuid4().hex[:16]}")
    drawing: int = 0
    complaint_id: str = ""
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def job(self) -> str | None:
        found = self.state.get("work_order_id")
        return found if isinstance(found, str) else None

    @property
    def parked(self) -> bool:
        """The pipeline declined to say what it is, and left it for a person."""
        return bool(self.state.get("degraded_stage"))

    @property
    def stopped(self) -> bool:
        """A danger rule stopped it, so it goes to a person and nowhere else."""
        return self.state.get("status") == "flagged"

    @property
    def cluster(self) -> str | None:
        """The incident it belongs to, once it has been scored as part of one.

        A duplicate may not name a job yet when its cluster already has one.
        """
        found = self.state.get("cluster_id")
        scored = self.state.get("severity_score") is not None
        return found if scored and isinstance(found, str) else None


def _plan(rng: random.Random) -> list[Report]:
    wards = [ward for ward in seed_demo.WARDS if ward[6] == "ward"]
    half = seed_demo._HALF

    def somewhere(ward: Any, reach: float) -> tuple[float, float]:
        return (
            ward[4] + rng.uniform(-half * reach, half * reach),
            ward[5] + rng.uniform(-half * reach, half * reach),
        )

    # Dealt out one category at a time, so neighbouring reports differ and the
    # first wards are not all potholes.
    longest = max(len(texts) for texts in REPORTS.values())
    deck = [
        (category, *texts[row])
        for row in range(longest)
        for category, texts in REPORTS.items()
        if row < len(texts)
    ]
    plan = []
    for index in range(REPORTS_PER_WARD * len(wards)):
        category, locale, text = deck[index % len(deck)]
        # Each time round the wards starts one further on, or eight categories
        # over eight wards would give every ward one kind of problem.
        ward = wards[(index + index // len(wards)) % len(wards)]
        plan.append(Report(category, locale, text, ward[0], *somewhere(ward, 0.8)))

    scatter = seed_demo._CROWD_SCATTER_DEG
    for index, (category, voices) in enumerate(CROWDS):
        ward = wards[index * 2]
        latitude, longitude = somewhere(ward, 0.5)
        for locale, text in voices:
            plan.append(
                Report(
                    category,
                    locale,
                    text,
                    ward[0],
                    latitude + rng.uniform(-scatter, scatter),
                    longitude + rng.uniform(-scatter, scatter),
                )
            )
    for index, (category, locale, text) in enumerate(DANGERS):
        ward = wards[index * 3 + 1]
        plan.append(Report(category, locale, text, ward[0], *somewhere(ward, 0.8)))
    return plan


def file_reports(tenant: str, plan: list[Report], seed: int) -> list[Report]:
    """Send every report as its own resident. Returns the ones accepted."""
    from demo_imagery import Camera

    camera = Camera(seed)
    accepted = []
    for number, report in enumerate(plan, start=1):
        report.drawing, photo = camera.photograph(report.category)
        status, body = seed_demo._submit(
            tenant,
            {
                "latitude": f"{report.latitude:.6f}",
                "longitude": f"{report.longitude:.6f}",
                "device_fingerprint": report.device,
                "description_text": report.text,
                "locale": report.locale,
            },
            photo,
            f"report-{number}.jpg",
        )
        if status == 202 and isinstance(body, dict):
            report.complaint_id = str(body["complaint_id"])
            accepted.append(report)
        else:
            sys.stderr.write(f"{seed_demo.FAIL} {report.category} refused - {status}: {body}\n")
    languages = Counter(report.locale for report in accepted)
    sys.stdout.write(
        f"{seed_demo.OK} {len(accepted)} reports filed "
        f"({', '.join(f'{count} {name}' for name, count in sorted(languages.items()))}).\n"
    )
    return accepted


def wait_for_pipeline(tenant: str, reports: list[Report], timeout: float) -> list[Report]:
    """Read each report back until the pipeline has finished with all of them.

    Returns the ones it had not finished with.

    Silence is not an ending: a model worker that keeps being replaced on a busy
    laptop was measured saying nothing for over ten minutes and then catching up.
    Only ``timeout`` gives up, and the caller then stops rather than carrying on.
    """
    headers = {seed_demo.TENANT_HEADER: tenant}
    waiting = reports
    started = time.monotonic()
    before: Counter[str] = Counter()
    while True:
        for report in waiting:
            status, body = seed_demo._request(
                "GET", f"{API}/complaints/{report.complaint_id}", headers=headers
            )
            if status == 200 and isinstance(body, dict):
                report.state = body
        now: Counter[str] = Counter(str(report.state.get("status")) for report in reports)
        now["jobs"] = sum(report.job is not None for report in reports)
        if now != before:
            before = now
            sys.stdout.write(f"\r     {now['jobs']} of {len(reports)} have a job ")
            sys.stdout.flush()
        worked = {report.cluster for report in reports if report.job}
        waiting = [
            report
            for report in reports
            if not report.job
            and not report.parked
            and not report.stopped
            and (report.cluster is None or report.cluster not in worked)
        ]
        if not waiting or time.monotonic() - started > timeout:
            break
        time.sleep(3)
    sys.stdout.write("\r" + " " * 40 + "\r")
    return waiting


#: How long one photograph may wait for the model worker, which redacts it. As
#: patient as it is because that worker may be replaced while it waits.
_PHOTOGRAPH_SECONDS: Final = 600.0


# --------------------------------------------------------------------------
# The people who do the work
# --------------------------------------------------------------------------


class RefusedError(RuntimeError):
    """The server said no. Its own words, because they explain it."""


class Colleague:
    """A signed-in member of staff, or of a firm's crew."""

    def __init__(self, tenant: str, name: str, role: str, firm: str = "") -> None:
        email = f"{name}.{uuid.uuid4().hex[:8]}@demo.example.org"
        made = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "console_operator.py"),
                *("--tenant", tenant, "--email", email, "--roles", role, "--contractor", firm),
                *("--name", name.replace("-", " ").title()),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        password = next(
            (
                line.split(":", 1)[1].strip()
                for line in made.stdout.splitlines()
                if line.strip().startswith("password:")
            ),
            None,
        )
        if password is None:
            raise RefusedError(f"no account for {role}: {made.stderr.strip()}")
        status, body = seed_demo._request(
            "POST",
            f"{API}/auth/token",
            headers={seed_demo.TENANT_HEADER: tenant},
            body={"identifier": email, "password": password},
        )
        if status != 200 or not isinstance(body, dict):
            raise RefusedError(f"{role} could not sign in - {status}: {body}")
        self.headers = {
            "Authorization": f"Bearer {body['access_token']}",
            seed_demo.TENANT_HEADER: tenant,
        }

    def ask(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        status, answer = seed_demo._request(
            method, f"{API}/work-orders{path}", headers=self.headers, body=body
        )
        if not 200 <= status < 300 or not isinstance(answer, dict):
            raise RefusedError(f"{method} {path or '/'} - {status}: {answer}")
        return answer

    def move(self, job: str, action: str, reason: str | None = None) -> None:
        self.ask("POST", f"/{job}/transitions", {"action": action, "reason": reason})

    def photograph(self, job: str, stage: str, photo: bytes) -> str:
        """Upload a stage's photograph, and wait for the worker that redacts it."""
        body, content_type = seed_demo._multipart({"stage": stage}, photo, f"{stage}.jpg")
        request = urllib.request.Request(
            f"{API}/work-orders/{job}/evidence", data=body, method="POST"
        )
        for key, value in {**self.headers, "Content-Type": content_type}.items():
            request.add_header(key, value)
        request.add_header("Idempotency-Key", str(uuid.uuid4()))
        try:
            urllib.request.urlopen(request, timeout=60).close()
        except urllib.error.HTTPError as exc:
            raise RefusedError(f"{stage} photograph - {exc.code}: {exc.read().decode()}") from exc
        deadline = time.monotonic() + _PHOTOGRAPH_SECONDS
        while time.monotonic() < deadline:
            for milestone in self.ask("GET", f"/{job}")["milestones"]:
                if milestone.get("stage") == stage and milestone.get("media_sha256"):
                    return str(milestone["media_sha256"])
            time.sleep(1)
        raise RefusedError(f"the {stage} photograph was never attached to the job")


#: Firm → the certified categories its crew is sent to. The first is the one the
#: demo register always had.
FIRMS: Final[dict[str, tuple[str, ...]]] = {
    seed_demo.DEMO_CONTRACTOR["registration_id"]: ("roads.pothole", "roads.footpath"),
    seed_demo.LIGHTING_CONTRACTOR["registration_id"]: ("light.out", "light.exposed"),
}


@dataclass
class Staff:
    head: Colleague
    officer: Colleague
    crews: dict[str, Colleague]

    @classmethod
    def hire(cls, tenant: str) -> Staff:
        return cls(
            head=Colleague(tenant, "department-head", "department_head"),
            officer=Colleague(tenant, "zone-officer", "zone_officer"),
            crews={
                firm: Colleague(tenant, f"crew-{number}", "field_staff", firm)
                for number, firm in enumerate(FIRMS, start=1)
            },
        )

    def assign(self, report: Report) -> None:
        """To the firm the register says is certified for this kind of work."""
        firm = _firm_for(report)
        offered = self.head.ask("GET", f"/{report.job}/candidates")["items"]
        chosen = next((item for item in offered if item["registration_id"] == firm), None)
        if chosen is None:
            raise RefusedError(f"{firm} was not offered {report.category}")
        self.head.ask(
            "POST",
            f"/{report.job}/assignment",
            {"assignee_type": "contractor", "assignee_id": chosen["contractor_id"]},
        )

    def start(self, report: Report) -> None:
        self.assign(report)
        self.officer.move(str(report.job), "start")

    def finish(self, report: Report) -> tuple[str, str]:
        """Work the job through to "please check this". Returns the two photographs."""
        from demo_imagery import REPAIRS, render

        job = str(report.job)
        self.start(report)
        crew = self.crews[_firm_for(report)]
        before = crew.photograph(job, "start", render(report.category, report.drawing))
        after = crew.photograph(job, "complete", REPAIRS[report.category](report.drawing))  # type: ignore[operator]
        self.officer.move(job, "submit_for_verification")
        return before, after

    def verify(self, report: Report) -> dict[str, Any]:
        """Finish it, and have the server compare the photographs."""
        before, after = self.finish(report)
        verdict = self.officer.ask(
            "POST",
            f"/{report.job}/closure/verification",
            {"before_media_sha256": before, "after_media_sha256": after},
        )
        if not verdict["passed"]:
            raise RefusedError(f"the repair was not accepted: {verdict['failure_reason']}")
        return verdict


def _firm_for(report: Report) -> str:
    return next(firm for firm, kinds in FIRMS.items() if report.category in kinds)


def _answer(tenant: str, report: Report, *, confirmed: bool, reason: str | None = None) -> None:
    """The resident answers from the device they reported with."""
    headers = {seed_demo.TENANT_HEADER: tenant, DEVICE_HEADER: report.device}
    status, body = seed_demo._request("GET", f"{API}/closures/pending", headers=headers)
    asked = body.get("confirmations") if status == 200 and isinstance(body, dict) else None
    if not asked:
        raise RefusedError(f"nobody was asked about {report.job} - {status}: {body}")
    status, body = seed_demo._request(
        "POST",
        f"{API}/closures/{asked[0]['confirmation_id']}/response",
        headers=headers,
        body={"confirmed": confirmed, "reason": reason},
    )
    if status != 201:
        raise RefusedError(f"the resident's answer was refused - {status}: {body}")


# --------------------------------------------------------------------------
# The story
# --------------------------------------------------------------------------

#: How many jobs go each way. The rest stay where routing put them: created.
CONFIRMED: Final = 6
ASSIGNED: Final = 2
STARTED: Final = 2


def tell(tenant: str, seed: int, timeout: float) -> str | None:
    """File the reports, then carry some of them as far as a resident's answer.

    Returns one report the pipeline scored, or ``None`` having said what failed.
    """
    plan = _plan(random.Random(seed))
    reports = file_reports(tenant, plan, seed)
    if len(reports) < len(plan):
        return None
    unread = len(wait_for_pipeline(tenant, reports, timeout))

    jobs = {report.job for report in reports if report.job}
    wards = {r.ward for r in reports if r.state.get("severity_score") is not None}
    parked = sum(report.parked for report in reports)
    stopped = sum(report.stopped for report in reports)
    # A merged report names its neighbour's job as its own once the job exists.
    joined = len(reports) - len(jobs) - parked - stopped - unread
    sys.stdout.write(
        f"{seed_demo.OK} the pipeline opened {len(jobs)} jobs, with a scored report in "
        f"{len(wards)} wards.\n"
        f"       {joined} reports joined a neighbour's, {stopped} were stopped for danger, "
        f"{parked} need a person to read them.\n"
    )
    if unread:
        sys.stderr.write(
            f"{seed_demo.FAIL} {unread} reports were still being read after "
            f"{timeout / 60:.0f} minutes, so no job was carried on: the same worker has to\n"
            f"       redact every photograph of a repair. Look at `nem logs worker-ml`, then\n"
            f"       start another city with --slug. NEMESIS_DEMO_WAIT_SECONDS waits longer.\n"
        )
        return None
    if not jobs:
        sys.stderr.write(
            f"{seed_demo.FAIL} no report became a job, so there is nothing to carry on. "
            f"Is worker-ml up and healthy (`nem ps`)?\n"
        )
        return None

    try:
        silent = _carry(tenant, reports)
    except RefusedError as refusal:
        sys.stderr.write(
            f"{seed_demo.FAIL} {refusal}\n"
            f"       The city stays as far as it got, and a second run will not carry it on.\n"
            f"       Fix the cause, then start another with --slug.\n"
        )
        return None
    if silent is not None:
        closes = datetime.fromisoformat(silent).astimezone()
        at = (
            f"{closes:%H:%M}"
            if closes.date() == datetime.now(closes.tzinfo).date()
            else f"{closes:%d %B, %H:%M}"
        )
        sys.stdout.write(
            f"     One resident has not answered. Keep the stack up: that repair closes itself,\n"
            f"     counted as unconfirmed, within five minutes of {at}.\n"
        )
    return next(r.complaint_id for r in reports if r.state.get("severity_score") is not None)


def _carry(tenant: str, reports: list[Report]) -> str | None:
    """Work the jobs. Returns when the unanswered one closes itself."""
    from demo_imagery import REPAIRS

    # Only where the pipeline agreed about what was reported: sending the lighting
    # crew to a pothole would be this file overruling it.
    seen: set[str] = set()
    ready: list[Report] = []
    for report in reports:
        if (
            report.job
            and report.job not in seen
            and report.state.get("category") == report.category
        ):
            seen.add(report.job)
            ready.append(report)
    photographable = _spread([report for report in ready if report.category in REPAIRS])
    certified = {kind for kinds in FIRMS.values() for kind in kinds}
    others = [r for r in ready if r.category in certified and r.category not in REPAIRS]

    wanted = CONFIRMED + 3
    if len(photographable) < wanted:
        sys.stdout.write(
            f"     only {len(photographable)} of the {wanted} repairs planned can be shown: the "
            f"pipeline read the rest as something else.\n"
        )
    staff = Staff.hire(tenant)
    outcomes: Counter[str] = Counter()

    # The three that are not a plain yes go first, so that a pipeline that read
    # few reports still leaves one of each.
    silent = None
    queue = iter(photographable)
    if (report := next(queue, None)) is not None:
        staff.verify(report)
        _answer(tenant, report, confirmed=True)
        outcomes["confirmed by the resident"] += 1
    if (report := next(queue, None)) is not None:
        staff.verify(report)
        _answer(
            tenant,
            report,
            confirmed=False,
            reason="It was like this again the next morning. Please send somebody back.",
        )
        outcomes["disputed"] += 1
    if (report := next(queue, None)) is not None:
        silent = staff.verify(report)["confirmation_expires_at"]
        outcomes["repaired, waiting for an answer"] += 1
    if (report := next(queue, None)) is not None:
        staff.finish(report)
        outcomes["waiting to be verified"] += 1
    for _, report in zip(range(CONFIRMED - 1), queue, strict=False):
        staff.verify(report)
        _answer(tenant, report, confirmed=True)
        outcomes["confirmed by the resident"] += 1

    rest = [*others, *queue]
    for report in rest[:STARTED]:
        staff.start(report)
        outcomes["in progress"] += 1
    for report in rest[STARTED : STARTED + ASSIGNED]:
        staff.assign(report)
        outcomes["assigned"] += 1
    sys.stdout.write(f"{seed_demo.OK} jobs carried on:\n")
    for outcome, count in outcomes.items():
        sys.stdout.write(f"       {count} {outcome}\n")
    return silent if isinstance(silent, str) else None


def _spread(reports: list[Report]) -> list[Report]:
    """One from each ward before a second from any, so the repairs are not all in one place."""
    turn: Counter[str] = Counter()
    order = []
    for index, report in enumerate(reports):
        order.append((turn[report.ward], index, report))
        turn[report.ward] += 1
    return [report for _, _, report in sorted(order, key=lambda entry: entry[:2])]


#: How long to give the pipeline. Overridable because a laptop with four other
#: stacks on it is slower than this and no less healthy.
PIPELINE_SECONDS: Final = float(os.environ.get("NEMESIS_DEMO_WAIT_SECONDS", "1800"))
