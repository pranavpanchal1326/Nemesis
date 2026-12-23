"""Shared setup for the Phase 15 (§21) closure-loop tests.

**The synthetic street photograph is the important thing in this module**, and
it is a fixture rather than a committed image file for two reasons. A committed
JPEG would be a binary whose contents nobody can review in a diff, and the whole
Phase 15 gate turns on a number measured from it; and the numbers recorded in
``nemesis/closure/imaging.py`` were measured from *this* generator, so a reader
checking them can regenerate the pair rather than trust a filename.

**Why it is smooth and not noisy.** The first version of this fixture drew
asphalt as per-pixel pseudo-random noise, which looks like a photograph of
tarmac and behaves like nothing: JPEG quantises high-frequency noise
differently in two encodes, so re-encoding the *same* rendered image scored
0.786 instead of 1.000 and every pair looked like a repair. Real street
photography has correlated texture at a scale JPEG preserves, so the generator
draws a few harmonics instead. The property that matters is that an identical
render round-trips to 1.000: without it the suite cannot tell a repair from an
encoder.

What the three pairs are for, since each exercises a different branch of
``closure.verification.judge``:

``street_photograph()`` → ``street_photograph(repaired=True)``
    A filled pothole over about 5% of the frame. The pass case, and the pair
    that both of ``imaging``'s recorded measurements come from.
``street_photograph()`` → ``recoded(street_photograph())``
    The same photograph, re-encoded at a lower quality. A dHash distance of 0
    with an SSIM of 0.985 — which is the case the perceptual-hash floor exists
    for, and the reason the SSIM threshold alone cannot catch it: 0.985 is
    *not* a pass, so this pair would be refused either way, but it would be
    refused as "no structural change" and send a crew back to a finished job.
``street_photograph()`` → ``street_photograph(extra=HASH_ONLY_CHANGE)``
    A dark object in the sky band. The dHash moves by 9 bits, every scoring
    region is unchanged, and the verdict is ``no_structural_change``. It is
    also an honest demonstration of the hole ``imaging`` documents: a change
    confined to a region that is featureless in both frames is invisible to a
    windowed SSIM, because that region never scores at all.
"""

from __future__ import annotations

import hashlib
import io
import math
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.closure import verification
from nemesis.config import Settings
from nemesis.db.models.complaint import Complaint
from nemesis.db.models.trust import SubmissionMedia
from nemesis.domain.lifecycle import (
    AssigneeType,
    EntityType,
    NotificationChannel,
    WorkOrderAction,
)
from nemesis.events.store import EventStore
from nemesis.policy.documents import AssignmentPolicy, PolicyKind
from nemesis.policy.resolver import RESOLVER
from nemesis.projections.replay import replay_entity
from nemesis.projections.writer import write_projection
from nemesis.trust import stores
from nemesis.workflow import assignment, transitions
from tests.dedup_fixtures import BASE, PUNE_LAT, PUNE_LON
from tests.workflow_fixtures import Org, activate_policy, build_org, instant, make_work_order

#: Pixel dimensions of the generated photograph. Not square, because the
#: comparison resamples to a square canvas and a fixture that was already
#: square would never exercise that.
WIDTH: Final = 320
HEIGHT: Final = 240

#: The pothole's bounding box, ``(left, top, right, bottom)``. The ellipse
#: inscribed in it covers ``pi * 40 * 32 / (320 * 240)`` ≈ 5.2% of the frame,
#: which is the "about 5%" ``imaging``'s module docstring measures against.
POTHOLE: Final[tuple[int, int, int, int]] = (96, 128, 176, 192)

#: A dark object in the sky band: ``(left, top, right, bottom, grey)``. Large
#: enough to move the dHash by 9 bits, and entirely inside a region that is
#: featureless in both frames, so no region's SSIM changes. See the module
#: docstring.
HASH_ONLY_CHANGE: Final[tuple[int, int, int, int, int]] = (20, 10, 110, 60, 40)

#: A closure policy for the tests, differing from the baseline only where a test
#: needs it to. The window is short so a sweep test can step past it without
#: pretending two days have gone by, and the channel chain is push → in-app so
#: that the fallback has something to fall back *from*: a one-hop chain would
#: make ``notifications.deliver`` prove nothing.
CLOSURE_POLICY_BODY: Final[dict[str, object]] = {
    "ssim_threshold": 0.90,
    # The shipped default. Restated rather than omitted because this is the
    # number the first version of the policy got wrong — at 6 the fixture's
    # genuine repair was rejected as a resubmitted photograph, which is how the
    # measured table in ``ClosurePolicy.min_perceptual_distance`` came to exist.
    "min_perceptual_distance": 3,
    "confirmation_window_hours": 4,
    "auto_confirm_unconfirmed": True,
    "notification_channels": [
        NotificationChannel.PUSH.value,
        NotificationChannel.IN_APP.value,
    ],
    "dispute_reopens_work_order": True,
    "streak_display_minimum": 2,
}


def street_photograph(
    *,
    repaired: bool = False,
    extra: tuple[int, int, int, int, int] | None = None,
    quality: int = 88,
) -> bytes:
    """A deterministic JPEG of a road with a pothole, or with a filled one.

    Deterministic to the byte for a given set of arguments: no clock, no
    randomness, no seed to pass. A fixture whose output varied would make the
    recorded SSIM numbers unrepeatable and the gate script unprovable.
    """
    pixels = bytearray(WIDTH * HEIGHT)
    for y in range(HEIGHT):
        for x in range(WIDTH):
            if y < 70:
                # Sky: a smooth vertical gradient with one slow horizontal
                # harmonic. Flat enough that its windows fall below
                # `imaging.FLAT_VARIANCE_FLOOR`, which is what the sky does in a
                # real street photograph too.
                value = 170 + y * 0.4 + 8 * math.sin(x / 41.0)
            else:
                # Asphalt: three harmonics at scales JPEG preserves.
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
    centre_x, centre_y = (left + right) / 2, (top + bottom) / 2
    for y in range(top, bottom):
        for x in range(left, right):
            if ((x - centre_x) / ((right - left) / 2)) ** 2 + (
                (y - centre_y) / ((bottom - top) / 2)
            ) ** 2 > 1:
                continue
            value = (
                96 + 5 * math.sin((x + y) / 13.0)
                if repaired
                else 42 + 34 * math.sin(x / 4.0) * math.cos(y / 3.0)
            )
            pixels[y * WIDTH + x] = max(0, min(255, int(value)))

    if extra is not None:
        box_left, box_top, box_right, box_bottom, grey = extra
        for y in range(box_top, box_bottom):
            for x in range(box_left, box_right):
                pixels[y * WIDTH + x] = grey

    return _encode(pixels, quality=quality)


def recoded(data: bytes, *, quality: int = 70) -> bytes:
    """The same photograph, re-encoded. §15's resubmission case.

    A re-encode and not a byte-identical copy, because
    ``closure.verification.verify`` refuses an identical content address up
    front — the guard this pair exercises is the harder one, where the bytes
    differ and the picture does not.
    """
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def turned(data: bytes, way: str) -> bytes:
    """The same photograph with its *pixels* turned or mirrored, as an editor saves it.

    No EXIF tag, which is the whole difference from ``trust_fixtures.as_taken``:
    nothing in the file says it was turned, so nothing can undo it on the way in.
    ``way`` is a member of ``PIL.Image.Transpose`` by name.
    """
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        buffer = io.BytesIO()
        image.convert("RGB").transpose(Image.Transpose[way]).save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def flat_photograph(grey: int = 128) -> bytes:
    """A uniform frame. Two of these are a comparison that cannot be made.

    The lens-cap case from ``imaging.FLAT_VARIANCE_FLOOR``: every window is
    flat, no region scores, and ``judge`` refuses rather than recording a
    failure that would send a crew back to a job that may well be finished.
    """
    return _encode(bytearray([grey]) * (WIDTH * HEIGHT), quality=95)


def unreadable_photograph() -> bytes:
    """Bytes that are not an image. Decoding is a refusal, not a failed verdict."""
    return b"this is not a JPEG, and `imaging` must say so rather than guess"


def _encode(pixels: bytearray, *, quality: int) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    image = Image.frombytes("L", (WIDTH, HEIGHT), bytes(pixels))
    image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


@pytest.fixture
def redacted_root(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """Point the redacted store at a scratch directory for one test.

    ``stores.reset`` on both sides rather than constructing a ``RedactedStore``
    by hand, for the reason ``test_trust_verification`` gives: the caches exist
    so that one root is shared by every half of the pipeline, and a test that
    built its own store would leave the code under test reading the real one.
    """
    monkeypatch.setattr(
        "nemesis.trust.stores.get_settings",
        lambda: settings.model_copy(update={"upload_dir": tmp_path}),
    )
    stores.reset()
    yield tmp_path
    stores.reset()


async def store_redacted(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    cluster_id: uuid.UUID,
    data: bytes,
) -> str:
    """Write bytes into the redacted store and the row that addresses them.

    Returns the content address, computed from the bytes rather than passed in:
    ``closure.verification`` looks the artefact up by ``redacted_sha256`` and a
    fixture that invented a digest would be testing the lookup against a lie.

    Needs the ``redacted_root`` fixture to be active, because it writes a real
    file — the comparison reads bytes off disk, and a test that stubbed that
    read would exercise neither §22.1's redacted-only rule nor the retention
    sweep's failure mode.
    """
    digest = hashlib.sha256(data).hexdigest()
    store = stores.redacted_store()
    path = store.path_for(digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)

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
            quarantine_uri="nemesis+quarantine://ff/" + "f" * 64 + ".jpg",
            quarantine_sha256=hashlib.sha256(b"quarantine:" + data).hexdigest(),
            redacted_uri=store.uri_for(digest),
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
    return digest


#: Device fingerprints the fixture's reporters assert. Distinct per index so a
#: confirmation test can prove that one citizen's answer is scoped to one
#: citizen's device, and stable so a streak test can count across clusters.
def device_fingerprint(index: int) -> str:
    return f"device-{index:02d}-" + "0" * 20


async def seed_report_chains(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    cluster_id: uuid.UUID,
    reported_at: datetime | None = None,
) -> tuple[uuid.UUID, ...]:
    """Give every report in the cluster the chain production would have given it.

    **Needed, not tidiness.** ``tests/dedup_fixtures.make_member`` inserts a
    ``complaints`` row with no events behind it, which is the right shape for
    the dedup tests — they are about the row's columns. The closure loop
    appends ``complaint_closure_recorded`` to each report's chain and then
    *replays and rewrites that report's projection*, so a report with no chain
    makes the writer refuse: ``projected complaint … is missing 'reported_at'``.
    Which is the projection writer working correctly. Writing a row from a
    replay that contains no submission would be inventing current state for an
    entity with no history.

    So this fixture appends the two events a real report has by the time a work
    order exists — ``complaint_submitted`` and ``complaint_clustered`` — and
    projects them, which also puts the device fingerprint on the row that
    §21.2's confirmation window reads.

    ``reported_at`` is the first report's instant, with each later report in the
    cluster a minute after it. Worth a parameter rather than a constant because
    the §21.3 streak orders a citizen's history by it: reports that all share
    one timestamp have no "most recent", and a test about a run of closures
    would then assert against whichever row the planner returned first.

    The same constraint applies in production to exactly one place, and it is
    declared: ``nemesis/sandbox.py`` fabricates rows with no chains, so a
    closure verified against a sandbox work order would raise. That is recorded
    in the sandbox module's own docstring as the cost of synthetic history.
    """
    complaint_ids = (
        (
            await session.execute(
                select(Complaint.id)
                .where(Complaint.tenant_id == tenant_id, Complaint.cluster_id == cluster_id)
                .order_by(Complaint.reported_at, Complaint.id)
            )
        )
        .scalars()
        .all()
    )
    first = reported_at or BASE
    store = EventStore(session)
    for index, complaint_id in enumerate(complaint_ids):
        await store.append(
            entity_id=complaint_id,
            event_type="complaint_submitted",
            payload={
                "latitude": PUNE_LAT,
                "longitude": PUNE_LON,
                "description_text": "a hole in the road",
                "photo_url": None,
                "audio_url": None,
                "locale": "en",
                "device_fingerprint": device_fingerprint(index),
                "submitted_via": "web",
            },
            tenant_id=tenant_id,
            occurred_at=first + timedelta(minutes=index),
        )
        await store.append(
            entity_id=complaint_id,
            event_type="complaint_clustered",
            payload={
                "cluster_id": str(cluster_id),
                "outcome": "merge" if index else "distinct",
                "combined_confidence": 0.91 if index else None,
                "policy_version": "dedup_thresholds@1",
            },
            tenant_id=tenant_id,
            occurred_at=first + timedelta(minutes=index),
        )
        projection = await replay_entity(
            session,
            tenant_id=tenant_id,
            entity_type=EntityType.COMPLAINT.value,
            entity_id=complaint_id,
        )
        await write_projection(session, tenant_id=tenant_id, result=projection)
    await session.flush()
    return tuple(complaint_ids)


async def walk_to_pending_verification(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    org: Org,
) -> None:
    """Assign, start and submit — the three moves §21.2 runs after.

    Through ``workflow.assignment`` and ``workflow.transitions`` and never
    through an ``UPDATE``, for the reason ``workflow_fixtures`` states: a
    fixture that wrote the status would be building a state the product cannot
    reach, and ``pending_verification`` is precisely the state the Phase 15 gate
    is about.

    Assignment is not a transition and is deliberately not available through
    ``transitions.transition`` (``ACTIONS_OWNED_ELSEWHERE``) — §15.3 requires
    the ranking inputs to be recorded with the decision, so it has its own event
    and its own endpoint.
    """
    await assignment.assign(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        assignee_type=AssigneeType.STAFF,
        assignee_id=org.users["crew"],
        policy=AssignmentPolicy(),
        actor_id=None,
        actor_label="dispatcher",
        now=instant(0.5),
    )
    for index, action in enumerate(
        (WorkOrderAction.START, WorkOrderAction.SUBMIT_FOR_VERIFICATION), start=1
    ):
        await transitions.transition(
            session,
            tenant_id=tenant_id,
            work_order_id=work_order_id,
            action=action,
            actor_id=org.users["crew"],
            actor_label="crew",
            reason="phase 15 fixture",
            now=instant(index),
        )


async def verified_work_order(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    report_count: int = 2,
    org: Org | None = None,
    reported_at: datetime | None = None,
    **policy_overrides: object,
) -> tuple[uuid.UUID, uuid.UUID, Org]:
    """A work order with a **passing** closure verification on its chain.

    Everything the §21.2 confirmation window needs and nothing it does not: an
    org, a cluster whose reports have real chains and device fingerprints, an
    activated closure policy, and a comparison of the repaired pair that
    actually ran. Returns ``(work_order_id, cluster_id, org)``.

    Through ``verification.verify`` rather than by appending the event, because
    a fixture that wrote ``ssim_passed`` would be the exact back door
    ``scripts/check_closure_verification.py`` exists to forbid — and the tests
    that use this are about what happens *after* a verification, which is only
    meaningful if the verification was real.

    Requires the ``redacted_root`` fixture: it stores two photographs.

    Pass ``org`` to put a second job in a tenant that already has one:
    ``build_org`` is not idempotent — its contractors carry a unique
    registration id per tenant — and a test comparing two closures needs both of
    them in the same city.
    """
    org = org or await build_org(session, tenant_id=tenant_id)
    work_order_id, cluster_id = await make_work_order(
        session,
        tenant_id=tenant_id,
        department_id=org.departments["roads"],
        report_count=report_count,
    )
    await seed_report_chains(
        session, tenant_id=tenant_id, cluster_id=cluster_id, reported_at=reported_at
    )
    await walk_to_pending_verification(
        session, tenant_id=tenant_id, work_order_id=work_order_id, org=org
    )
    await activate_closure_policy(session, tenant_id=tenant_id, **policy_overrides)
    await record_passing_verification(
        session, tenant_id=tenant_id, work_order_id=work_order_id, cluster_id=cluster_id, org=org
    )
    return work_order_id, cluster_id, org


async def record_passing_verification(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    work_order_id: uuid.UUID,
    cluster_id: uuid.UUID,
    org: Org,
    now: datetime | None = None,
) -> None:
    """Store a repaired pair and run the real §21.2 comparison over it.

    Separate from ``verified_work_order`` because a work order that already
    exists also needs this: ``close`` is gated on a passing verification, so any
    test that walks a job to ``closed`` — including the Phase 14 lifecycle tests,
    which predate the gate — has to produce evidence rather than assert it. That
    is the clause working on our own suite, and the honest way to satisfy it is
    the same way a city does.

    Requires the ``redacted_root`` fixture and an activated closure policy.
    """
    before = await store_redacted(
        session, tenant_id=tenant_id, cluster_id=cluster_id, data=street_photograph()
    )
    after = await store_redacted(
        session,
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        data=street_photograph(repaired=True),
    )
    resolved = await RESOLVER.closure_policy(session, tenant_id=tenant_id)
    result = await verification.verify(
        session,
        tenant_id=tenant_id,
        work_order_id=work_order_id,
        before_sha256=before,
        after_sha256=after,
        policy=resolved.body,
        policy_version=resolved.stamp,
        actor_id=org.users["crew"],
        actor_label="crew",
        now=now or instant(6),
    )
    assert result.passed, "the fixture's repaired pair must verify; see test_closure_imaging"


async def activate_closure_policy(
    session: AsyncSession, *, tenant_id: uuid.UUID, **overrides: object
) -> str:
    """Activate ``CLOSURE_POLICY_BODY``, with any field replaced, and return its stamp."""
    return await activate_policy(
        session,
        tenant_id=tenant_id,
        kind=PolicyKind.CLOSURE_POLICY,
        body={**CLOSURE_POLICY_BODY, **overrides},
    )


__all__ = [
    "CLOSURE_POLICY_BODY",
    "HASH_ONLY_CHANGE",
    "HEIGHT",
    "POTHOLE",
    "WIDTH",
    "activate_closure_policy",
    "device_fingerprint",
    "flat_photograph",
    "recoded",
    "record_passing_verification",
    "redacted_root",
    "seed_report_chains",
    "store_redacted",
    "street_photograph",
    "unreadable_photograph",
    "verified_work_order",
    "walk_to_pending_verification",
]
