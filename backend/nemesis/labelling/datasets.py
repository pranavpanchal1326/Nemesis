"""Freezing labels into numbered versions, and proving one has not changed.

A number measured on "the labels so far" cannot be checked a month later,
because by then there are more labels. So a measurement names a version. A
version holds its own copy of every example and a hash over all of them:
``verify`` recomputes the hash, and compares each example with the event it
came from for as long as that event is still in the log.

Nothing here commits, for the reason ``trust.review`` states.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.event import Event
from nemesis.db.models.labelling import TrainingDataset, TrainingExample
from nemesis.events.canonical import JSONValue, canonicalise
from nemesis.events.hashing import format_timestamp
from nemesis.events.registry import upcast
from nemesis.labelling.labels import (
    EVIDENCE_EVENT,
    JUDGEMENT_EVENTS,
    LABEL_RULES_VERSION,
    Derivation,
    LabelKind,
    SourceEvent,
    derive,
)

_CHUNK: Final = 1_000


class DatasetError(Exception):
    """A dataset could not be built or read."""


@dataclass(frozen=True, slots=True)
class Built:
    dataset: TrainingDataset
    #: False when the labels were identical to the newest version's, which is
    #: then returned instead of a second name for the same thing.
    is_new: bool


@dataclass(frozen=True, slots=True)
class Change:
    """What moved between a version and the one before it."""

    added: int
    removed: int
    relabelled: int


@dataclass(frozen=True, slots=True)
class Verification:
    #: The stored examples still hash to what was recorded when it was built.
    intact: bool
    #: Source events whose hash no longer matches the one this version recorded.
    mismatched_events: int
    #: Source events no longer in the live log, normally because they were archived.
    missing_events: int

    @property
    def ok(self) -> bool:
        return self.intact and self.mismatched_events == 0


async def read_labels(
    session: AsyncSession, *, tenant_id: uuid.UUID, kind: LabelKind, as_of: datetime
) -> Derivation:
    """Derive every label recorded up to ``as_of``, without storing anything."""
    judged = await _events(
        session, tenant_id=tenant_id, as_of=as_of, event_types=JUDGEMENT_EVENTS[kind]
    )
    entities = sorted({event.entity_id for event in judged})
    evidence = await _events(
        session,
        tenant_id=tenant_id,
        as_of=as_of,
        event_types=(EVIDENCE_EVENT[kind],),
        entities=entities,
    )
    first_cluster: dict[uuid.UUID, uuid.UUID] = {}
    if kind is LabelKind.CATEGORY:
        clustered = await _events(
            session,
            tenant_id=tenant_id,
            as_of=as_of,
            event_types=("complaint_clustered",),
            entities=entities,
        )
        for event in sorted(clustered, key=lambda event: event.sequence):
            first_cluster.setdefault(event.entity_id, uuid.UUID(str(event.payload["cluster_id"])))
    return derive(kind, [*judged, *evidence], first_cluster=first_cluster)


async def build(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    kind: LabelKind,
    built_by: str,
    reason: str,
    as_of: datetime | None = None,
) -> Built:
    """Freeze the labels up to ``as_of`` as this kind's next version."""
    if not built_by.strip() or not reason.strip():
        raise DatasetError("a dataset records who built it and why; both are required")
    now = datetime.now(tz=UTC)
    cutoff = as_of or now
    if cutoff.tzinfo is None:
        raise DatasetError("the cut-off needs a timezone")
    if cutoff > now:
        raise DatasetError("the cut-off is in the future, so the version would not be fixed")

    derivation = await read_labels(session, tenant_id=tenant_id, kind=kind, as_of=cutoff)
    if not derivation.examples:
        left_out = ", ".join(f"{name}: {n}" for name, n in derivation.unusable.items())
        raise DatasetError(
            f"there are no {kind.value} labels to freeze yet"
            + (f" (left out: {left_out})" if left_out else "")
        )

    rows: list[dict[str, Any]] = [
        {
            "subject_id": example.subject_id,
            "group_id": example.group_id,
            "split": example.split.value,
            "label": example.label,
            "labelled_at": example.labelled_at,
            "label_event_id": example.label_event_id,
            "label_event_hash": example.label_event_hash,
            "evidence": None if example.evidence is None else dict(example.evidence),
            "evidence_event_id": example.evidence_event_id,
            "evidence_event_hash": example.evidence_event_hash,
        }
        for example in derivation.examples
    ]
    digest = content_hash(kind.value, LABEL_RULES_VERSION, rows)
    newest = await latest(session, tenant_id=tenant_id, kind=kind)
    if newest is not None and newest.content_hash == digest:
        return Built(dataset=newest, is_new=False)

    dataset = TrainingDataset(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        kind=kind.value,
        version=1 if newest is None else newest.version + 1,
        parent_id=None if newest is None else newest.id,
        as_of=cutoff,
        rules_version=LABEL_RULES_VERSION,
        content_hash=digest,
        example_count=len(rows),
        unusable=dict(derivation.unusable),
        built_by=built_by.strip()[:128],
        reason=reason.strip(),
    )
    session.add(dataset)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise DatasetError(
            f"somebody else built {kind.value} version {dataset.version} at the same moment; "
            "run this again to build on theirs"
        ) from exc
    for chunk in _chunks(rows):
        await session.execute(
            insert(TrainingExample),
            [{**row, "tenant_id": tenant_id, "dataset_id": dataset.id} for row in chunk],
        )
    return Built(dataset=dataset, is_new=True)


async def latest(
    session: AsyncSession, *, tenant_id: uuid.UUID, kind: LabelKind
) -> TrainingDataset | None:
    found: TrainingDataset | None = await session.scalar(
        select(TrainingDataset)
        .where(TrainingDataset.tenant_id == tenant_id, TrainingDataset.kind == kind.value)
        .order_by(TrainingDataset.version.desc())
        .limit(1)
    )
    return found


async def get(
    session: AsyncSession, *, tenant_id: uuid.UUID, kind: LabelKind, version: int
) -> TrainingDataset:
    found = await session.scalar(
        select(TrainingDataset).where(
            TrainingDataset.tenant_id == tenant_id,
            TrainingDataset.kind == kind.value,
            TrainingDataset.version == version,
        )
    )
    if found is None:
        raise DatasetError(f"there is no {kind.value} version {version} for this tenant")
    return found


async def list_datasets(
    session: AsyncSession, *, tenant_id: uuid.UUID
) -> Sequence[TrainingDataset]:
    rows = await session.scalars(
        select(TrainingDataset)
        .where(TrainingDataset.tenant_id == tenant_id)
        .order_by(TrainingDataset.kind, TrainingDataset.version)
    )
    return rows.all()


async def examples(
    session: AsyncSession, *, tenant_id: uuid.UUID, dataset_id: uuid.UUID
) -> list[dict[str, Any]]:
    """A version's examples in their hashed order, as plain rows."""
    columns = [getattr(TrainingExample, name) for name in _HASHED_COLUMNS]
    rows = await session.execute(
        select(*columns)
        .where(TrainingExample.tenant_id == tenant_id, TrainingExample.dataset_id == dataset_id)
        .order_by(TrainingExample.label_event_id)
    )
    return [dict(row) for row in rows.mappings()]


async def change_from_parent(
    session: AsyncSession, *, tenant_id: uuid.UUID, dataset: TrainingDataset
) -> Change | None:
    """What this version changed, or ``None`` for a first version."""
    if dataset.parent_id is None:
        return None
    before = _labels_by_subject(
        await examples(session, tenant_id=tenant_id, dataset_id=dataset.parent_id)
    )
    after = _labels_by_subject(await examples(session, tenant_id=tenant_id, dataset_id=dataset.id))
    return Change(
        added=len(after.keys() - before.keys()),
        removed=len(before.keys() - after.keys()),
        relabelled=sum(1 for key in after.keys() & before.keys() if after[key] != before[key]),
    )


async def verify(
    session: AsyncSession, *, tenant_id: uuid.UUID, dataset: TrainingDataset
) -> Verification:
    rows = await examples(session, tenant_id=tenant_id, dataset_id=dataset.id)
    intact = (
        len(rows) == dataset.example_count
        and content_hash(dataset.kind, dataset.rules_version, rows) == dataset.content_hash
    )

    recorded: dict[int, str] = {}
    for row in rows:
        recorded[row["label_event_id"]] = row["label_event_hash"]
        if row["evidence_event_id"] is not None:
            recorded[row["evidence_event_id"]] = row["evidence_event_hash"]
    stored: dict[int, str] = {}
    for chunk in _chunks(sorted(recorded)):
        found = await session.execute(
            select(Event.id, Event.event_hash).where(
                Event.tenant_id == tenant_id, Event.id.in_(chunk)
            )
        )
        stored.update({row.id: row.event_hash for row in found})
    return Verification(
        intact=intact,
        mismatched_events=sum(1 for key, value in stored.items() if recorded[key] != value),
        missing_events=len(recorded) - len(stored),
    )


def content_hash(kind: str, rules_version: str, rows: Iterable[dict[str, Any]]) -> str:
    """SHA-256 over everything a measurement could depend on.

    The cut-off is left out: the same labels read an hour later are the same
    set, and should not become a new version.
    """
    body: dict[str, JSONValue] = {
        "kind": kind,
        "rules_version": rules_version,
        "examples": [as_json(row) for row in rows],
    }
    return hashlib.sha256(canonicalise(body)).hexdigest()


def as_json(row: dict[str, Any]) -> dict[str, JSONValue]:
    return {name: _plain(row[name]) for name in _HASHED_COLUMNS}


#: Written out rather than read off the model, so adding a column cannot change
#: the hash of a version that already exists.
_HASHED_COLUMNS: Final = (
    "subject_id",
    "group_id",
    "split",
    "label",
    "labelled_at",
    "label_event_id",
    "label_event_hash",
    "evidence",
    "evidence_event_id",
    "evidence_event_hash",
)


def _plain(value: Any) -> JSONValue:
    if isinstance(value, datetime):
        return format_timestamp(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    plain: JSONValue = value
    return plain


def _labels_by_subject(rows: Iterable[dict[str, Any]]) -> dict[uuid.UUID, Counter[str]]:
    # A counter, because a job disputed and then confirmed carries two labels.
    found: dict[uuid.UUID, Counter[str]] = {}
    for row in rows:
        found.setdefault(row["subject_id"], Counter())[row["label"]] += 1
    return found


async def _events(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    as_of: datetime,
    event_types: Sequence[str],
    entities: Sequence[uuid.UUID] | None = None,
) -> list[SourceEvent]:
    """Stored events, upcast. Cut on ``recorded_at``, the time the log wrote them.

    Not ``occurred_at``: that is supplied by the caller, so an event written
    tomorrow could carry yesterday's date and change a version already cut.
    """
    base = select(Event).where(
        Event.tenant_id == tenant_id,
        Event.event_type.in_(event_types),
        Event.recorded_at <= as_of,
    )
    statements = (
        [base]
        if entities is None
        else [base.where(Event.entity_id.in_(chunk)) for chunk in _chunks(entities)]
    )
    found: list[SourceEvent] = []
    for statement in statements:
        for event in (await session.scalars(statement)).all():
            found.append(
                SourceEvent(
                    id=event.id,
                    event_hash=event.event_hash,
                    entity_id=event.entity_id,
                    sequence=event.sequence,
                    event_type=event.event_type,
                    occurred_at=event.occurred_at,
                    payload=upcast(event.event_type, event.event_version, event.payload),
                )
            )
    return found


def _chunks[T](values: Sequence[T]) -> Iterator[Sequence[T]]:
    for start in range(0, len(values), _CHUNK):
        yield values[start : start + _CHUNK]


__all__ = [
    "Built",
    "Change",
    "DatasetError",
    "Verification",
    "as_json",
    "build",
    "change_from_parent",
    "content_hash",
    "examples",
    "get",
    "latest",
    "list_datasets",
    "read_labels",
    "verify",
]
