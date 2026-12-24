"""Freezing labels: a version is reproducible, cannot drift, and stays in its tenant."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nemesis.config import Settings
from nemesis.db.models.complaint import Complaint
from nemesis.db.models.labelling import TrainingExample
from nemesis.db.models.taxonomy import TaxonomyNode
from nemesis.events.store import EventStore
from nemesis.labelling import datasets
from nemesis.labelling.judgements import judge_category
from nemesis.labelling.labels import LabelKind
from nemesis.tenancy.context import tenant_scope
from nemesis.trust.errors import ReviewNotFoundError, ReviewValidationError
from tests.conftest import postgres_required
from tests.test_trust_api import reviewer_headers
from tests.test_trust_review import make_complaint

pytestmark = [postgres_required, pytest.mark.integration]


@pytest.fixture
def sessions(migrated_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(migrated_engine, expire_on_commit=False)


async def add_category(
    session: AsyncSession, tenant_id: uuid.UUID, key: str, *, is_selectable: bool = True
) -> None:
    session.add(
        TaxonomyNode(
            tenant_id=tenant_id,
            key=key,
            path=key,
            display_name=key,
            is_selectable=is_selectable,
            severity_semantics={},
            routing_hints={},
            attributes={},
        )
    )
    await session.flush()


async def scored_report(session: AsyncSession, tenant_id: uuid.UUID) -> uuid.UUID:
    complaint_id = await make_complaint(session, tenant_id=tenant_id)
    await EventStore(session).append(
        entity_id=complaint_id,
        event_type="classification_scored",
        payload={
            "category": "pothole",
            "confidence": 0.61,
            "model_id": "text-encoder",
            "prompt_set_version": "p1",
            "margin": 0.12,
            "raw_similarities": {"pothole": 0.81, "water_leak": 0.7900000000000001},
        },
        tenant_id=tenant_id,
    )
    return complaint_id


async def judge(
    session: AsyncSession, tenant_id: uuid.UUID, complaint_id: uuid.UUID, category: str
) -> None:
    await judge_category(
        session,
        tenant_id=tenant_id,
        complaint_id=complaint_id,
        category=category,
        rationale="seen in the photograph",
        decided_by=None,
        decided_by_label="test reviewer",
    )


async def freeze(
    session: AsyncSession, tenant_id: uuid.UUID, *, as_of: datetime | None = None
) -> datasets.Built:
    return await datasets.build(
        session,
        tenant_id=tenant_id,
        kind=LabelKind.CATEGORY,
        built_by="tester",
        reason="a test",
        as_of=as_of,
    )


async def test_a_version_reproduces_after_more_judgements_arrive(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    with tenant_scope(tenant_id):
        async with sessions() as session:
            await add_category(session, tenant_id, "pothole")
            await add_category(session, tenant_id, "water_leak")
            first, second = [await scored_report(session, tenant_id) for _ in range(2)]
            await judge(session, tenant_id, first, "pothole")
            await session.commit()
        async with sessions() as session:
            one = (await freeze(session, tenant_id)).dataset
            await session.commit()
        async with sessions() as session:
            await judge(session, tenant_id, first, "water_leak")
            await judge(session, tenant_id, second, "pothole")
            await session.commit()
        async with sessions() as session:
            two = (await freeze(session, tenant_id)).dataset
            await session.commit()

        async with sessions() as session:
            # Read back from Postgres, not from the objects that were written.
            for version in (1, 2):
                stored = await datasets.get(
                    session, tenant_id=tenant_id, kind=LabelKind.CATEGORY, version=version
                )
                result = await datasets.verify(session, tenant_id=tenant_id, dataset=stored)
                assert result == datasets.Verification(True, 0, 0)

            assert (one.example_count, two.example_count) == (1, 2)
            assert two.parent_id == one.id
            assert two.unusable == {"superseded": 1}
            assert await datasets.change_from_parent(
                session, tenant_id=tenant_id, dataset=two
            ) == datasets.Change(added=1, removed=0, relabelled=1)

            # The same cut-off still gives the first version's exact labels.
            again = await datasets.read_labels(
                session, tenant_id=tenant_id, kind=LabelKind.CATEGORY, as_of=one.as_of
            )
            assert [example.label for example in again.examples] == ["pothole"]
            rebuilt = await freeze(session, tenant_id, as_of=one.as_of)
            assert rebuilt.dataset.content_hash == one.content_hash


async def test_building_twice_with_nothing_new_makes_one_version(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    with tenant_scope(tenant_id):
        async with sessions() as session:
            await add_category(session, tenant_id, "pothole")
            await judge(session, tenant_id, await scored_report(session, tenant_id), "pothole")
            await session.commit()
        async with sessions() as session:
            first = await freeze(session, tenant_id)
            await session.commit()
        async with sessions() as session:
            second = await freeze(session, tenant_id)
            assert first.is_new
            assert not second.is_new
            assert second.dataset.id == first.dataset.id


async def test_an_edited_version_is_caught(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    with tenant_scope(tenant_id):
        async with sessions() as session:
            await add_category(session, tenant_id, "pothole")
            await judge(session, tenant_id, await scored_report(session, tenant_id), "pothole")
            await session.commit()
        async with sessions() as session:
            dataset = (await freeze(session, tenant_id)).dataset
            await session.execute(
                update(TrainingExample)
                .where(TrainingExample.tenant_id == tenant_id)
                .values(label="water_leak")
            )
            result = await datasets.verify(session, tenant_id=tenant_id, dataset=dataset)
            assert not result.intact
            assert not result.ok


async def test_an_empty_or_unfixed_set_is_refused(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    with tenant_scope(tenant_id):
        async with sessions() as session:
            with pytest.raises(datasets.DatasetError, match="no category labels"):
                await freeze(session, tenant_id)
            with pytest.raises(datasets.DatasetError, match="future"):
                await freeze(session, tenant_id, as_of=datetime.now(tz=UTC) + timedelta(hours=1))


async def test_one_city_never_sees_anothers_labels(
    sessions: async_sessionmaker[AsyncSession], tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    mine, theirs = tenants
    with tenant_scope(mine):
        async with sessions() as session:
            await add_category(session, mine, "pothole")
            await judge(session, mine, await scored_report(session, mine), "pothole")
            await freeze(session, mine)
            await session.commit()
    with tenant_scope(theirs):
        async with sessions() as session:
            found = await datasets.read_labels(
                session, tenant_id=theirs, kind=LabelKind.CATEGORY, as_of=datetime.now(tz=UTC)
            )
            assert found.examples == ()
            assert await datasets.list_datasets(session, tenant_id=theirs) == []


async def test_a_judgement_does_not_move_the_report(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    with tenant_scope(tenant_id):
        async with sessions() as session:
            await add_category(session, tenant_id, "water_leak")
            complaint_id = await scored_report(session, tenant_id)
            await judge(session, tenant_id, complaint_id, "water_leak")
            await session.commit()
        async with sessions() as session:
            category = await session.scalar(
                select(Complaint.category).where(
                    Complaint.tenant_id == tenant_id, Complaint.id == complaint_id
                )
            )
            assert category == "pothole"


async def test_only_a_real_category_on_a_real_report_can_be_judged(
    sessions: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    with tenant_scope(tenant_id):
        async with sessions() as session:
            await add_category(session, tenant_id, "roads", is_selectable=False)
            await add_category(session, tenant_id, "pothole")
            complaint_id = await make_complaint(session, tenant_id=tenant_id)
            for category in ("roads", "no_such_category"):
                with pytest.raises(ReviewValidationError):
                    await judge(session, tenant_id, complaint_id, category)
            with pytest.raises(ReviewNotFoundError):
                await judge(session, tenant_id, uuid.uuid4(), "pothole")


async def test_a_reviewer_records_a_category_over_http(
    api_client: AsyncClient,
    app_settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
) -> None:
    with tenant_scope(tenant_id):
        async with sessions() as session:
            await add_category(session, tenant_id, "water_leak")
            complaint_id = await scored_report(session, tenant_id)
            await session.commit()

    path = f"/api/v1/review/complaints/{complaint_id}/category"
    body = {"category": "water_leak", "rationale": "water is coming up through the tar"}
    anonymous = await api_client.post(path, json=body, headers={"X-Tenant-ID": str(tenant_id)})
    assert anonymous.status_code == 401

    headers = await reviewer_headers(api_client, app_settings, tenant_id)
    accepted = await api_client.post(path, json=body, headers=headers)
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["category"] == "water_leak"
    assert accepted.json()["report_changed"] is False

    unknown = await api_client.post(path, json={**body, "category": "dragons"}, headers=headers)
    assert unknown.status_code == 422

    with tenant_scope(tenant_id):
        async with sessions() as session:
            found = await datasets.read_labels(
                session, tenant_id=tenant_id, kind=LabelKind.CATEGORY, as_of=datetime.now(tz=UTC)
            )
    (example,) = found.examples
    assert example.label == "water_leak"
    assert example.evidence is not None
    assert example.evidence["category"] == "pothole"
