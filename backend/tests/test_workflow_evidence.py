"""A crew's photograph, from the phone to the job's record — ADR-0083.

Two promises hold this file together. **Nothing the crew is told names an
image**: not the unblurred upload, and not the redacted copy. And **a photograph
is evidence only after redaction**, attached by the server as the person who
took it, or refused with a reason they can read.

The worker's half is called directly, against real image bytes and a detector
that finds exactly the boxes it was given.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from nemesis.config import Settings
from nemesis.db.models.event import Event
from nemesis.db.models.evidence import EvidenceUpload
from nemesis.db.models.trust import SubmissionMedia
from nemesis.domain.lifecycle import AssigneeType, WorkOrderStatus
from nemesis.identity import bootstrap, roles, users
from nemesis.identity import permissions as perms
from nemesis.policy.resolver import RESOLVER
from nemesis.tenancy.context import tenant_scope
from nemesis.trust import stores
from nemesis.trust.detectors import FaceBox, detector_scope
from nemesis.worker.celery_app import QUEUE_ML, TASK_MODULES, celery_app
from nemesis.workflow import assignment, evidence
from tests.conftest import postgres_required
from tests.test_work_orders_api import PASSWORD, engine_for_api, sign_in
from tests.trust_fixtures import FixedDetector, noisy_patch_image, region_variance
from tests.workflow_fixtures import Org, build_org, force_status, instant, make_work_order

__all__ = ["engine_for_api"]

pytestmark = [postgres_required, pytest.mark.integration]

WORK_ORDERS = "/api/v1/work-orders"
FACE = FaceBox(x=0, y=0, width=32, height=24, confidence=0.9)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """What the API handed to the worker, instead of a broker."""
    dispatched: list[uuid.UUID] = []

    def record(*, evidence_id: uuid.UUID, **_: Any) -> None:
        dispatched.append(evidence_id)

    monkeypatch.setattr("nemesis.api.v1.work_orders.dispatch_evidence", record)
    return dispatched


@pytest.fixture(autouse=True)
def one_upload_root(app_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The worker reads the directory the API wrote to, as it does in compose."""
    monkeypatch.setattr("nemesis.trust.stores.get_settings", lambda: app_settings)
    stores.reset()
    yield
    stores.reset()


class City:
    def __init__(self, org: Org) -> None:
        self.org = org
        self.jobs: list[uuid.UUID] = []
        self.rival_job: uuid.UUID
        self.unassigned: uuid.UUID
        self.staff_job: uuid.UUID


@pytest.fixture
async def city(engine_for_api: AsyncEngine, tenant_id: uuid.UUID) -> City:
    """Four jobs for one firm, one for its rival, one for nobody, one for a person."""
    async with async_sessionmaker(engine_for_api)() as session, session.begin():
        with tenant_scope(tenant_id):
            org = await build_org(session, tenant_id=tenant_id)
            made = City(org)
            policy = (await RESOLVER.assignment_policy(session, tenant_id=tenant_id)).body

            async def job(
                hours: int, kind: AssigneeType | None = None, who: uuid.UUID | None = None
            ) -> uuid.UUID:
                order, _ = await make_work_order(
                    session,
                    tenant_id=tenant_id,
                    department_id=org.departments["roads"],
                    deadline=instant(hours),
                )
                if kind is not None and who is not None:
                    await assignment.assign(
                        session,
                        tenant_id=tenant_id,
                        work_order_id=order,
                        assignee_type=kind,
                        assignee_id=who,
                        policy=policy,
                        actor_id=None,
                        actor_label="dispatcher",
                        now=instant(1),
                    )
                return order

            firm = org.contractors["bharat"]
            made.jobs = [await job(h, AssigneeType.CONTRACTOR, firm) for h in (90, 60, 70, 80)]
            made.rival_job = await job(50, AssigneeType.CONTRACTOR, org.contractors["deshmukh"])
            made.unassigned = await job(40)
            made.staff_job = await job(45, AssigneeType.STAFF, org.users["crew"])

            installed = await bootstrap.install_roles(
                session, tenant_id=tenant_id, section="tenant"
            )
            role_ids = {role.code: role.id for role in installed}
            for label, role, scope, ref, contractor in (
                ("firm_crew", "field_staff", perms.SCOPE_CONTRACTOR, firm, firm),
                (
                    "roads_head",
                    "department_head",
                    perms.SCOPE_DEPARTMENT,
                    org.departments["roads"],
                    None,
                ),
                (
                    "water_head",
                    "department_head",
                    perms.SCOPE_DEPARTMENT,
                    org.departments["water"],
                    None,
                ),
            ):
                user = await users.create_user(
                    session,
                    tenant_id=tenant_id,
                    display_name=label,
                    email=f"{label}@example.org",
                    password=PASSWORD,
                    kind=users.KIND_CONTRACTOR if contractor else users.KIND_OPERATOR,
                    contractor_id=contractor,
                )
                await roles.grant(
                    session,
                    tenant_id=tenant_id,
                    user_id=user.id,
                    role_id=role_ids[role],
                    scope_kind=scope,
                    scope_ref=ref,
                )
                org.users[label] = user.id
    return made


@pytest.fixture
async def crew(
    api_client: AsyncClient, city: City, tenant_id: uuid.UUID
) -> AsyncIterator[dict[str, str]]:
    yield await sign_in(api_client, tenant_id=tenant_id, label="firm_crew")


async def upload(
    client: AsyncClient,
    headers: dict[str, str],
    job: uuid.UUID,
    *,
    stage: str = "start",
    key: str = "key-0001",
    photo: bytes | None = None,
) -> Response:
    return await client.post(
        f"{WORK_ORDERS}/{job}/evidence",
        headers={**headers, "Idempotency-Key": key},
        data={"stage": stage},
        files={"photo": ("job.png", photo or noisy_patch_image(), "image/png")},
    )


async def work(engine: AsyncEngine, tenant_id: uuid.UUID, evidence_id: uuid.UUID) -> str:
    """One run of the worker's task, in its own transaction."""
    async with async_sessionmaker(engine)() as session, session.begin():
        with tenant_scope(tenant_id):
            return await evidence.process(session, tenant_id=tenant_id, evidence_id=evidence_id)


async def rows(engine: AsyncEngine, tenant_id: uuid.UUID, model: Any, *where: Any) -> list[Any]:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        with tenant_scope(tenant_id):
            statement = select(model).where(model.tenant_id == tenant_id, *where)
            return list((await session.execute(statement)).scalars().all())


async def stages(client: AsyncClient, headers: dict[str, str], job: uuid.UUID) -> dict[str, Any]:
    page = (await client.get(f"{WORK_ORDERS}/mine", headers=headers)).json()
    found = next(item for item in page["items"] if item["work_order_id"] == str(job))
    return {entry["stage"]: (entry["state"], entry["refusal"]) for entry in found["evidence"]}


# ---------------------------------------------------------------------------
# The photograph
# ---------------------------------------------------------------------------


async def test_a_photograph_becomes_evidence_once_it_is_redacted_and_names_nothing_before(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    job = city.jobs[1]
    response = await upload(api_client, crew, job)

    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == {"evidence_id", "work_order_id", "stage", "state"}
    assert body["state"] == "pending"
    assert sent == [uuid.UUID(body["evidence_id"])]
    assert await stages(api_client, crew, job) == {
        "start": ("pending", None),
        "complete": (None, None),
    }

    with detector_scope(FixedDetector([FACE])):
        assert await work(engine_for_api, tenant_id, sent[0]) == "recorded"

    [media] = await rows(
        engine_for_api, tenant_id, SubmissionMedia, SubmissionMedia.work_order_id == job
    )
    assert media.complaint_id is None
    assert media.faces_blurred == 1
    assert media.perceptual_hash is None, "a crew's photograph must not match a citizen's"
    assert media.exif_latitude is None

    [event] = await rows(
        engine_for_api,
        tenant_id,
        Event,
        Event.entity_id == job,
        Event.event_type == "milestone_evidence_uploaded",
    )
    assert event.payload["media_sha256"] == media.redacted_sha256
    assert event.payload["media_sha256"] != media.quarantine_sha256
    assert event.payload["actor_id"] == str(city.org.users["firm_crew"])

    served = stores.redacted_store().resolve(media.redacted_uri).read_bytes()
    box = (4, 4, 28, 20)
    assert region_variance(served, box) < region_variance(noisy_patch_image(), box) / 4

    page = await api_client.get(f"{WORK_ORDERS}/mine", headers=crew)
    assert await stages(api_client, crew, job) == {
        "start": ("recorded", None),
        "complete": (None, None),
    }
    for secret in ("nemesis+", media.quarantine_sha256, media.redacted_sha256):
        assert secret not in page.text
        assert secret not in response.text


async def test_a_retry_with_the_same_key_is_one_photograph(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    job = city.jobs[1]
    first = await upload(api_client, crew, job)
    # The job finishes before the phone, which never heard the answer, retries.
    async with async_sessionmaker(engine_for_api)() as session, session.begin():
        with tenant_scope(tenant_id):
            await force_status(
                session, tenant_id=tenant_id, work_order_id=job, status=WorkOrderStatus.CLOSED
            )
    again = await upload(api_client, crew, job)

    assert again.status_code == 202, again.text
    assert again.headers["Idempotent-Replay"] == "true"
    assert again.json()["evidence_id"] == first.json()["evidence_id"]
    assert len(sent) == 1
    assert len(await rows(engine_for_api, tenant_id, EvidenceUpload)) == 1


async def test_one_key_cannot_name_two_photographs(
    api_client: AsyncClient, city: City, crew: dict[str, str], sent: list[uuid.UUID]
) -> None:
    """Answering the second with the first's id would lose it without a word."""
    job = city.jobs[1]
    assert (await upload(api_client, crew, job)).status_code == 202
    assert (await upload(api_client, crew, job, stage="complete")).status_code == 409
    other = noisy_patch_image(80, 60)
    assert (await upload(api_client, crew, job, photo=other)).status_code == 409
    assert len(sent) == 1


async def test_a_delivered_task_run_twice_records_once(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    await upload(api_client, crew, city.jobs[1])
    with detector_scope(FixedDetector([])):
        assert await work(engine_for_api, tenant_id, sent[0]) == "recorded"
        assert await work(engine_for_api, tenant_id, sent[0]) == "recorded"
    events = await rows(
        engine_for_api, tenant_id, Event, Event.event_type == "milestone_evidence_uploaded"
    )
    assert len(events) == 1


async def test_the_same_picture_for_both_stages_is_one_artefact_and_two_milestones(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    """Recorded as sent. Refusing a photograph resubmitted as the repair is §21.2's."""
    job = city.jobs[1]
    await upload(api_client, crew, job)
    await upload(api_client, crew, job, stage="complete", key="key-0002")
    with detector_scope(FixedDetector([])):
        for one in sent:
            assert await work(engine_for_api, tenant_id, one) == "recorded"
    assert len(await rows(engine_for_api, tenant_id, SubmissionMedia)) == 1
    assert set((await stages(api_client, crew, job)).values()) == {("recorded", None)}


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


async def test_a_file_that_is_not_a_picture_is_refused_where_the_crew_can_see_it(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    job = city.jobs[1]
    broken = b"\xff\xd8\xff\xe0" + b"not really a jpeg" * 20
    assert (await upload(api_client, crew, job, photo=broken)).status_code == 202
    with detector_scope(FixedDetector([])):
        assert await work(engine_for_api, tenant_id, sent[0]) == "refused"
    assert (await stages(api_client, crew, job))["start"] == ("refused", "unreadable")
    assert await rows(engine_for_api, tenant_id, SubmissionMedia) == []


async def test_a_job_that_finished_first_leaves_no_trace_of_the_photograph(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    job = city.jobs[1]
    await upload(api_client, crew, job)
    async with async_sessionmaker(engine_for_api)() as session, session.begin():
        with tenant_scope(tenant_id):
            await force_status(
                session, tenant_id=tenant_id, work_order_id=job, status=WorkOrderStatus.CLOSED
            )
    with detector_scope(FixedDetector([])):
        assert await work(engine_for_api, tenant_id, sent[0]) == "refused"

    [row] = await rows(engine_for_api, tenant_id, EvidenceUpload)
    assert row.refusal == "job_moved_on"
    assert await rows(engine_for_api, tenant_id, SubmissionMedia) == []
    late = await upload(api_client, crew, job, key="key-0002")
    assert late.status_code == 409, late.text


async def test_a_worker_with_no_detector_keeps_the_photograph_waiting(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    """The fault is the deployment's. Refusing would ask the crew to pay for it."""
    await upload(api_client, crew, city.jobs[1])
    assert await work(engine_for_api, tenant_id, sent[0]) == "pending"
    assert await rows(engine_for_api, tenant_id, SubmissionMedia) == []


async def test_the_sweep_waits_longer_each_time_and_then_gives_up_out_loud(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    job = city.jobs[1]
    await upload(api_client, crew, job)
    clock = datetime.now(tz=UTC)

    async def sweep(at: datetime) -> list[uuid.UUID]:
        async with async_sessionmaker(engine_for_api)() as session, session.begin():
            return [one for _, one in await evidence.sweep(session, now=at)]

    assert await sweep(clock) == [], "the worker has had no time yet"
    clock += timedelta(minutes=2)
    assert await sweep(clock) == sent
    assert await sweep(clock + timedelta(seconds=90)) == [], "the second wait is two minutes"
    assert await sweep(clock + timedelta(minutes=3)) == sent

    async with async_sessionmaker(engine_for_api)() as session, session.begin():
        with tenant_scope(tenant_id):
            await session.execute(
                update(EvidenceUpload)
                .where(EvidenceUpload.tenant_id == tenant_id)
                .values(resends=evidence.MAX_RESENDS)
            )
    assert await sweep(clock + timedelta(days=2)) == []
    assert (await stages(api_client, crew, job))["start"] == ("refused", "not_processed")


# ---------------------------------------------------------------------------
# Whose job
# ---------------------------------------------------------------------------


async def test_a_crew_is_shown_three_of_its_firms_jobs_and_told_there_are_four(
    api_client: AsyncClient, city: City, crew: dict[str, str]
) -> None:
    page = await api_client.get(f"{WORK_ORDERS}/mine", headers=crew)
    assert page.status_code == 200, page.text
    assert page.headers["Cache-Control"] == "no-store"
    body = page.json()
    assert [item["work_order_id"] for item in body["items"]] == [
        str(job) for job in (city.jobs[1], city.jobs[2], city.jobs[3])
    ], "the most urgent first"
    assert body["total"] == 4
    assert uuid.UUID(body["crew_member_id"])


async def test_a_wide_grant_does_not_make_every_job_mine(
    api_client: AsyncClient, city: City, tenant_id: uuid.UUID
) -> None:
    head = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")
    body = (await api_client.get(f"{WORK_ORDERS}/mine", headers=head)).json()
    assert (body["items"], body["total"]) == ([], 0)


async def test_a_staff_member_is_shown_the_job_assigned_to_them(
    engine_for_api: AsyncEngine, city: City, tenant_id: uuid.UUID
) -> None:
    from nemesis.identity.scopes import Principal

    async with async_sessionmaker(engine_for_api)() as session:
        with tenant_scope(tenant_id):
            jobs, total = await evidence.list_jobs(
                session,
                principal=Principal(
                    user_id=city.org.users["crew"],
                    tenant_id=tenant_id,
                    subject="local:crew",
                    session_id=uuid.uuid4(),
                ),
                condition=None,
                now=instant(2),
            )
    assert [job.row.work_order_id for job in jobs] == [city.staff_job]
    assert total == 1


async def test_a_photograph_cannot_be_sent_to_somebody_elses_job(
    api_client: AsyncClient, city: City, crew: dict[str, str], sent: list[uuid.UUID]
) -> None:
    for job in (city.rival_job, city.unassigned, city.staff_job, uuid.uuid4()):
        response = await upload(api_client, crew, job)
        assert response.status_code in (403, 404), response.text
    assert sent == []


async def test_an_officer_may_open_the_photograph_and_the_crew_may_not(
    api_client: AsyncClient,
    engine_for_api: AsyncEngine,
    tenant_id: uuid.UUID,
    city: City,
    crew: dict[str, str],
    sent: list[uuid.UUID],
) -> None:
    await upload(api_client, crew, city.jobs[1])
    with detector_scope(FixedDetector([])):
        await work(engine_for_api, tenant_id, sent[0])
    [media] = await rows(engine_for_api, tenant_id, SubmissionMedia)
    path = f"/api/v1/review/media/{media.redacted_sha256}"

    roads = await sign_in(api_client, tenant_id=tenant_id, label="roads_head")
    opened = await api_client.get(path, headers=roads)
    assert opened.status_code == 200, opened.text
    assert opened.headers["content-type"] == "image/jpeg"
    assert (await api_client.get(path, headers=crew)).status_code == 403
    water = await sign_in(api_client, tenant_id=tenant_id, label="water_head")
    assert (await api_client.get(path, headers=water)).status_code in (403, 404)


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def test_the_work_goes_to_the_queue_that_has_the_detector() -> None:
    from nemesis.workflow.tasks import process_evidence, sweep_evidence

    assert process_evidence.queue == QUEUE_ML
    assert "nemesis.workflow.tasks" in TASK_MODULES
    scheduled = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    assert sweep_evidence.name in scheduled
