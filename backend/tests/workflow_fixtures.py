"""Shared setup for the Phase 14 (§15) department-workflow tests.

**Why a fixture module rather than fixtures in each file.** Seven test files
exercise the same shape — a tenant with two departments, a taxonomy with a
parent and a child, two contractors with certifications that differ, and work
orders opened through the event path. Copying that into each of them would make
the suite's description of a work order drift from file to file, and the thing
most likely to drift is the part the gate turns on: whether the row was created
by appending ``work_order_created`` or by inserting into ``work_orders``.

**Every work order here is born from an event.** ``make_work_order`` appends and
replays; it never inserts a row and never writes ``status``. That is not
fastidiousness — the Phase 14 gate clause is "every workflow transition is an
event; no status is directly editable", and a fixture that reached for an
``UPDATE`` to put a job into ``in_progress`` would be testing a state the
product cannot reach. Where a test needs a later status it walks there through
``workflow.transitions``, which is what a department does.

The one exception is ``force_status``, which exists for the two cases where the
state machine cannot get there at all (``closed`` without the Phase 15 closure
loop) and is documented at its definition.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.organisation import (
    Contractor,
    ContractorCertification,
    Department,
    User,
)
from nemesis.db.models.taxonomy import TaxonomyNode
from nemesis.db.models.trust import SubmissionMedia
from nemesis.db.models.work_order import WorkOrder
from nemesis.domain.lifecycle import ComplaintStatus, EntityType, WorkOrderStatus
from nemesis.events.store import EventStore
from nemesis.policy import service as policy_service
from nemesis.policy.documents import PolicyKind
from nemesis.policy.resolver import RESOLVER
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from tests.dedup_fixtures import BASE, PUNE_LAT, PUNE_LON, make_cluster, make_member

#: A hash that resolves to nothing. Sixty-four hex characters, so it passes the
#: *shape* check in ``milestones._require_redacted_artefact`` and fails only the
#: lookup — which is the half of that function worth testing.
UNKNOWN_SHA = "f" * 64

#: Rate card items the budget tests price against. ``asphalt`` is scoped to the
#: parent category, so a test can show that an item scoped to ``roads`` prices
#: work on ``roads/pothole`` — the taxonomy-tree rule. ``supervision`` is scoped
#: to nothing and prices anything, with a zero tolerance that makes it the
#: tightest line on any entry it appears in.
RATE_CARD_BODY: dict[str, object] = {
    "currency": "INR",
    "items": [
        {
            "code": "asphalt",
            "display_name": "Hot mix asphalt",
            "unit": "m2",
            "rate": "900.0000",
            "categories": ["roads"],
            "tolerance_fraction": 0.10,
        },
        {
            "code": "streetlight",
            "display_name": "Luminaire replacement",
            "unit": "each",
            "rate": "4500.0000",
            "categories": ["lighting"],
            "tolerance_fraction": 0.05,
        },
        {
            "code": "supervision",
            "display_name": "Supervisor hour",
            "unit": "hour",
            "rate": "350.5000",
            "categories": [],
            "tolerance_fraction": 0.0,
        },
    ],
}


@dataclass
class Org:
    """What a Phase 14 test works in. Mutable, because it is built in stages."""

    departments: dict[str, uuid.UUID] = field(default_factory=dict)
    contractors: dict[str, uuid.UUID] = field(default_factory=dict)
    users: dict[str, uuid.UUID] = field(default_factory=dict)
    taxonomy: dict[str, uuid.UUID] = field(default_factory=dict)


async def build_org(session: AsyncSession, *, tenant_id: uuid.UUID) -> Org:
    """Two departments, two taxonomy levels, two contractors, three people.

    **Two contractors with deliberately different certifications**, because the
    §15.3 ranking is only interesting when the field is not uniform: ``bharat``
    is certified on the parent node and never expires, ``deshmukh`` is certified
    on the child node and expires, and ``lapsed`` was certified and is not any
    more. A ranking test against three identical firms proves only that sorting
    works.
    """
    org = Org()
    for code, name in (("roads", "Roads"), ("water", "Water")):
        department_id = uuid.uuid4()
        session.add(
            Department(
                id=department_id,
                tenant_id=tenant_id,
                name=name,
                code=code,
                kind="department",
                path=code,
                depth=0,
                is_active=True,
                version=1,
            )
        )
        org.departments[code] = department_id

    for key, path, depth in (
        ("roads", "roads", 0),
        ("pothole", "roads/pothole", 1),
        ("lighting", "lighting", 0),
    ):
        node_id = uuid.uuid4()
        session.add(
            TaxonomyNode(
                id=node_id,
                tenant_id=tenant_id,
                key=key,
                path=path,
                depth=depth,
                display_name=key.title(),
            )
        )
        org.taxonomy[key] = node_id

    for label, registration, rating in (
        ("bharat", "REG-BHARAT", {"score": 0.9}),
        ("deshmukh", "REG-DESHMUKH", {"score": 0.4}),
        ("lapsed", "REG-LAPSED", {}),
    ):
        contractor_id = uuid.uuid4()
        session.add(
            Contractor(
                id=contractor_id,
                tenant_id=tenant_id,
                name=label.title(),
                registration_id=registration,
                computed_rating=rating,
            )
        )
        org.contractors[label] = contractor_id
    await session.flush()

    for label, node_key, valid_until in (
        ("bharat", "roads", None),
        ("deshmukh", "pothole", date(2027, 1, 1)),
        ("lapsed", "pothole", date(2026, 1, 1)),
    ):
        session.add(
            ContractorCertification(
                tenant_id=tenant_id,
                contractor_id=org.contractors[label],
                taxonomy_node_id=org.taxonomy[node_key],
                valid_from=date(2025, 1, 1),
                valid_until=valid_until,
            )
        )

    for label, department, active in (
        ("crew", "roads", True),
        ("water_crew", "water", True),
        ("retired", "roads", False),
    ):
        user_id = uuid.uuid4()
        session.add(
            User(
                id=user_id,
                tenant_id=tenant_id,
                subject=f"local:{label}",
                display_name=label,
                email=f"{label}@example.org",
                kind="operator",
                department_id=org.departments[department],
                is_active=active,
            )
        )
        org.users[label] = user_id
    await session.flush()
    return org


async def make_work_order(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    department_id: uuid.UUID | None = None,
    category: str | None = "pothole",
    severity: float = 6.0,
    report_count: int = 1,
    deadline: datetime | None = None,
    reported_at: datetime | None = None,
    ward: str | None = "ward-3",
) -> tuple[uuid.UUID, uuid.UUID]:
    """A work order and its cluster, opened the way Phase 12's routing opens one.

    Returns ``(work_order_id, cluster_id)``. The cluster carries the severity and
    the report count because that is where the queue reads them from — a card
    showing one reporter's severity for an incident five people reported would
    understate it by exactly the thing dedup measures.
    """
    when = reported_at or BASE
    cluster_id = await make_cluster(
        session,
        tenant_id=tenant_id,
        last_reported=when,
        first_reported=when,
        report_count=report_count,
    )
    await session.execute(
        update(ComplaintCluster)
        .where(ComplaintCluster.tenant_id == tenant_id, ComplaintCluster.id == cluster_id)
        .values(current_severity=severity)
    )
    for index in range(report_count):
        complaint_id = await make_member(
            session,
            tenant_id=tenant_id,
            cluster_id=cluster_id,
            category=category,
            reported_at=when + timedelta(minutes=index),
        )
        await session.execute(
            update(Complaint)
            .where(Complaint.tenant_id == tenant_id, Complaint.id == complaint_id)
            .values(ward=ward, severity_score=severity)
        )

    work_order_id = uuid.uuid4()
    store = EventStore(session)
    await store.append(
        entity_id=work_order_id,
        event_type="work_order_created",
        payload={
            "cluster_id": str(cluster_id),
            "department_id": str(department_id) if department_id else None,
            "routing_rule_id": "test_rule",
            "policy_version": "routing_rules@1",
        },
        tenant_id=tenant_id,
        occurred_at=when,
    )
    if deadline is not None:
        await store.append(
            entity_id=work_order_id,
            event_type="sla_assigned",
            payload={
                "response_deadline": (when + timedelta(hours=8)).isoformat(),
                "resolution_deadline": deadline.isoformat(),
                "escalate_at": (deadline - timedelta(hours=12)).isoformat(),
                "started_at": when.isoformat(),
                "response_hours": 8.0,
                "resolution_hours": 48.0,
                "escalate_at_fraction": 0.75,
                "policy_version": "sla_matrix@1",
                "calendar_code": None,
                "severity_tier": "urgent",
                "adjustments": {},
                "reason": "initial",
            },
            tenant_id=tenant_id,
            occurred_at=when,
        )
    await materialise(session, tenant_id=tenant_id, work_order_id=work_order_id)
    return work_order_id, cluster_id


async def materialise(
    session: AsyncSession, *, tenant_id: uuid.UUID, work_order_id: uuid.UUID
) -> None:
    """Replay one work order and write its projection."""
    projection = await replay_entity(
        session,
        tenant_id=tenant_id,
        entity_type=EntityType.WORK_ORDER.value,
        entity_id=work_order_id,
    )
    await write_projection(session, tenant_id=tenant_id, result=projection)


async def force_status(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    status: WorkOrderStatus,
) -> None:
    """Put a row into a status the state machine cannot reach from here.

    **Only for the terminal statuses, and only to prove a refusal.** ``closed``
    is reachable only through ``close``, which requires evidence submitted and
    verified, and Phase 15 owns the citizen-confirmation window in front of it;
    a test asserting "a budget cannot be entered against finished work" should
    not have to simulate three phases to get there.

    This is the one write of ``WorkOrder.status`` in the Phase 14 suite, and it
    is in a fixture rather than in a module, which is why
    ``scripts/check_work_order_status.py`` scans ``backend/nemesis`` and not
    ``backend/tests``: a check that forbade it here would be forbidding the
    construction of the states whose refusals it wants proved.
    """
    await session.execute(
        update(WorkOrder)
        .where(WorkOrder.tenant_id == tenant_id, WorkOrder.id == work_order_id)
        .values(status=status.value)
    )
    await session.flush()


async def make_redacted_media(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_id: uuid.UUID, digest: str
) -> None:
    """A ``submission_media`` row whose *redacted* copy has this address.

    Written against the cluster's first complaint, because the real row is, and
    because ``milestones`` looks the address up by ``redacted_sha256`` — the
    quarantine address must never resolve, so this fixture gives the two
    different values.
    """
    complaint_id = (
        await session.execute(
            select(Complaint.id)
            .where(Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id)
            .order_by(Complaint.reported_at)
            .limit(1)
        )
    ).scalar_one()
    session.add(
        SubmissionMedia(
            tenant_id=tenant_id,
            complaint_id=complaint_id,
            kind="image",
            content_type="image/jpeg",
            quarantine_uri="nemesis+quarantine://ab/" + "a" * 64 + ".jpg",
            quarantine_sha256="a" * 64,
            redacted_uri="nemesis+redacted://cd/" + digest + ".jpg",
            redacted_sha256=digest,
            detector_id="test:detector@1",
            faces_detected=0,
            faces_blurred=0,
            captured_or_reported_at=BASE,
            purge_raw_after=BASE + timedelta(days=30),
            purge_exif_after=BASE + timedelta(days=90),
        )
    )
    await session.flush()


async def unrouted_complaint(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    category: str = "pothole",
    severity: float = 8.0,
    reported_at: datetime | None = None,
) -> uuid.UUID:
    """A scored complaint that no routing rule matched, so it became no work.

    Inserted at ``scored`` rather than walked through the pipeline: the routing
    stage halts *without appending an event* when nothing matches, so there is
    no event path to this state — which is the whole reason ``list_unrouted``
    exists.
    """
    complaint_id = uuid.uuid4()
    await session.execute(
        insert(Complaint).values(
            id=complaint_id,
            tenant_id=tenant_id,
            status=ComplaintStatus.SCORED.value,
            category=category,
            description_text="a hole in the road",
            location=_point(),
            reported_at=reported_at or BASE,
            severity_score=severity,
            ward="ward-9",
            version=1,
        )
    )
    return complaint_id


def _point() -> object:
    return func.ST_SetSRID(func.ST_MakePoint(PUNE_LON, PUNE_LAT), 4326)


async def activate_policy(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    kind: PolicyKind,
    body: dict[str, object],
) -> str:
    """Draft, review, approve and activate one policy document, returning its stamp."""
    version = await policy_service.draft(
        session, tenant_id=tenant_id, kind=kind, body=body, change_reason="phase 14 test"
    )
    for verb in (policy_service.submit_for_review, policy_service.approve):
        await verb(
            session,
            tenant_id=tenant_id,
            kind=kind,
            revision=version.revision,
            reason="phase 14 test",
        )
    await policy_service.activate(
        session, tenant_id=tenant_id, kind=kind, revision=version.revision, reason="phase 14 test"
    )
    RESOLVER.invalidate(tenant_id=tenant_id)
    return f"{kind.value}@{version.revision}"


async def rate_card(session: AsyncSession, *, tenant_id: uuid.UUID) -> object:
    """The activated rate card, resolved — what ``budget`` takes as ``card``."""
    await activate_policy(
        session, tenant_id=tenant_id, kind=PolicyKind.RATE_CARD, body=RATE_CARD_BODY
    )
    resolved = await RESOLVER.rate_card(session, tenant_id=tenant_id)
    assert resolved is not None
    return resolved


def money(value: str) -> Decimal:
    return Decimal(value)


def instant(hours: float = 0.0) -> datetime:
    """An instant relative to the fixtures' base time, in UTC."""
    return BASE.astimezone(UTC) + timedelta(hours=hours)


__all__ = [
    "RATE_CARD_BODY",
    "UNKNOWN_SHA",
    "Org",
    "activate_policy",
    "build_org",
    "force_status",
    "instant",
    "make_redacted_media",
    "make_work_order",
    "materialise",
    "money",
    "rate_card",
    "unrouted_complaint",
]
