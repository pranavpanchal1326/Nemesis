"""Turn recorded human judgements into labels. Pure: no database, no clock.

Labels are derived from the event log and never written beside it, so there is
no second record to fall out of step and no decision that a forgotten hook can
miss. ``LABEL_RULES_VERSION`` names these rules; changing what counts as a label
means changing it, because two datasets built under different rules are not
comparable even when they cover the same reports.

**A judgement that does not answer the question is counted, not converted.**
Each kind returns the reasons it left something out, so a small dataset can be
told apart from a department that is not deciding anything.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from nemesis.trust.review import ReviewDecisionKind, ReviewReason

LABEL_RULES_VERSION: Final = "labels-v1"

#: The same share ``perception.corpus`` fits on. The rest is held out, because
#: the held-out half is the one a published number comes from.
CALIBRATION_FRACTION: Final = 1.0 / 3.0


class LabelKind(StrEnum):
    #: Which category a report belongs to.
    CATEGORY = "category"
    #: Whether a report belongs to the incident it was merged into.
    INCIDENT = "incident"
    #: Whether a repair the photograph check passed was really a repair.
    REPAIR = "repair"


class Split(StrEnum):
    CALIBRATION = "calibration"
    HOLDOUT = "holdout"


class Unusable(StrEnum):
    """Why a judgement produced no label."""

    #: The same report was judged again later. The later answer is the label.
    SUPERSEDED = "superseded"
    #: The queue offers "approve" and "reject" on a possible duplicate without
    #: saying whether approving means the reports are the same incident.
    ANSWER_NOT_DEFINED = "answer_not_defined"
    #: The reviewer said they could not decide, which is not an answer.
    ESCALATED = "escalated"
    #: The confirmation window ran out. Silence is not agreement (§44).
    NOBODY_ANSWERED = "nobody_answered"
    #: The report started the incident, so there was no match to be wrong about.
    NO_RECORDED_MATCH = "no_recorded_match"


#: The events each kind's judgements are recorded in.
JUDGEMENT_EVENTS: Final[Mapping[LabelKind, tuple[str, ...]]] = {
    LabelKind.CATEGORY: ("category_judged",),
    LabelKind.INCIDENT: ("cluster_merge_reverted", "review_decided"),
    LabelKind.REPAIR: ("citizen_confirmed", "citizen_disputed"),
}

#: The event holding what the machine had said when the person judged it.
EVIDENCE_EVENT: Final[Mapping[LabelKind, str]] = {
    LabelKind.CATEGORY: "classification_scored",
    LabelKind.INCIDENT: "cluster_match_found",
    LabelKind.REPAIR: "ssim_verification_completed",
}

#: What is copied out of that event. An allow-list, because a dataset outlives
#: the retention clock on the report: no transcript, no free text, no media.
_EVIDENCE_FIELDS: Final[Mapping[LabelKind, tuple[str, ...]]] = {
    LabelKind.CATEGORY: (
        "category",
        "confidence",
        "margin",
        "alternatives",
        "raw_similarities",
        "model_id",
        "model_ids",
        "prompt_set_version",
        "calibration_version",
        "detected_language",
    ),
    LabelKind.INCIDENT: (
        "geo_distance_meters",
        "image_similarity",
        "text_similarity",
        "combined_confidence",
        "policy_version",
    ),
    LabelKind.REPAIR: ("ssim_score", "threshold", "passed", "perceptual_hash_matched"),
}


@dataclass(frozen=True, slots=True)
class SourceEvent:
    """One stored event, already upcast to its latest version."""

    id: int
    event_hash: str
    entity_id: uuid.UUID
    sequence: int
    event_type: str
    occurred_at: datetime
    payload: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Example:
    """One label, what the machine had said, and where both are recorded."""

    #: A complaint, or a work order for ``REPAIR``.
    subject_id: uuid.UUID
    #: Subjects that must stay on the same side of the split.
    group_id: uuid.UUID
    label: str
    labelled_at: datetime
    label_event_id: int
    label_event_hash: str
    #: Null when the machine had said nothing, such as a report no model scored.
    evidence: Mapping[str, Any] | None = None
    evidence_event_id: int | None = None
    evidence_event_hash: str | None = None

    @property
    def split(self) -> Split:
        return split_of(self.group_id)


@dataclass(frozen=True, slots=True)
class Derivation:
    examples: tuple[Example, ...]
    unusable: Mapping[str, int] = field(default_factory=dict)


def split_of(group_id: uuid.UUID) -> Split:
    """Which side a group is on: a function of its id and nothing else.

    So a report already used for measuring can never move to the fitting side in
    a later version, however many reports arrive in between.
    """
    digest = hashlib.sha256(f"nemesis-label-split:{group_id}".encode()).digest()
    share = int.from_bytes(digest[:8], "big") / 2**64
    return Split.CALIBRATION if share < CALIBRATION_FRACTION else Split.HOLDOUT


def derive(
    kind: LabelKind,
    events: Iterable[SourceEvent],
    *,
    first_cluster: Mapping[uuid.UUID, uuid.UUID] | None = None,
) -> Derivation:
    """Every label of one kind, in the order the judgements were recorded.

    ``events`` holds the kind's judgements and evidence, in any order.
    ``first_cluster`` maps a complaint to the first incident it was put in. The
    first rather than the current one, because a later reversal must not move a
    report across the split.
    """
    chains: dict[uuid.UUID, list[SourceEvent]] = {}
    for event in events:
        chains.setdefault(event.entity_id, []).append(event)

    unusable: Counter[str] = Counter()
    examples: list[Example] = []
    for chain in chains.values():
        chain.sort(key=lambda event: event.sequence)
        if kind is LabelKind.CATEGORY:
            examples.extend(_category(chain, first_cluster or {}, unusable))
        elif kind is LabelKind.INCIDENT:
            examples.extend(_incident(chain, unusable))
        else:
            examples.extend(_repair(chain, unusable))
    examples.sort(key=lambda example: example.label_event_id)
    return Derivation(examples=tuple(examples), unusable=dict(sorted(unusable.items())))


def _category(
    chain: Sequence[SourceEvent],
    first_cluster: Mapping[uuid.UUID, uuid.UUID],
    unusable: Counter[str],
) -> Iterable[Example]:
    judged = [event for event in chain if event.event_type == "category_judged"]
    if not judged:
        return
    if len(judged) > 1:
        unusable[Unusable.SUPERSEDED.value] += len(judged) - 1
    latest = judged[-1]
    yield _example(
        LabelKind.CATEGORY,
        latest,
        label=str(latest.payload["category"]),
        subject_id=latest.entity_id,
        group_id=first_cluster.get(latest.entity_id, latest.entity_id),
        evidence=_last_before(chain, latest, LabelKind.CATEGORY),
    )


def _incident(chain: Sequence[SourceEvent], unusable: Counter[str]) -> Iterable[Example]:
    for event in chain:
        if event.event_type == "review_decided":
            if event.payload.get("reason") == ReviewReason.AMBIGUOUS_DEDUP.value:
                escalated = event.payload.get("decision") == ReviewDecisionKind.ESCALATE.value
                reason = Unusable.ESCALATED if escalated else Unusable.ANSWER_NOT_DEFINED
                unusable[reason.value] += 1
        elif event.event_type == "cluster_merge_reverted":
            complaint = str(event.payload["complaint_id"])
            match = _last_before(chain, event, LabelKind.INCIDENT, complaint=complaint)
            if match is None:
                unusable[Unusable.NO_RECORDED_MATCH.value] += 1
                continue
            yield _example(
                LabelKind.INCIDENT,
                event,
                label="different",
                subject_id=uuid.UUID(complaint),
                group_id=event.entity_id,
                evidence=match,
            )


def _repair(chain: Sequence[SourceEvent], unusable: Counter[str]) -> Iterable[Example]:
    # Every answer is a label, not only the last: a job disputed, redone and then
    # confirmed was judged twice, on two different pairs of photographs.
    for event in chain:
        if event.event_type == "citizen_confirmed":
            if event.payload["auto_confirmed"]:
                unusable[Unusable.NOBODY_ANSWERED.value] += 1
                continue
            label = "repaired"
        elif event.event_type == "citizen_disputed":
            label = "not_repaired"
        else:
            continue
        yield _example(
            LabelKind.REPAIR,
            event,
            label=label,
            subject_id=event.entity_id,
            group_id=event.entity_id,
            evidence=_last_before(chain, event, LabelKind.REPAIR),
        )


def _last_before(
    chain: Sequence[SourceEvent],
    judgement: SourceEvent,
    kind: LabelKind,
    *,
    complaint: str | None = None,
) -> SourceEvent | None:
    """What the machine had last said when the person answered, never after."""
    found = None
    for event in chain:
        if event.sequence >= judgement.sequence:
            break
        if event.event_type != EVIDENCE_EVENT[kind]:
            continue
        if complaint is None or str(event.payload.get("complaint_id")) == complaint:
            found = event
    return found


def _example(
    kind: LabelKind,
    judgement: SourceEvent,
    *,
    label: str,
    subject_id: uuid.UUID,
    group_id: uuid.UUID,
    evidence: SourceEvent | None,
) -> Example:
    return Example(
        subject_id=subject_id,
        group_id=group_id,
        label=label,
        labelled_at=judgement.occurred_at,
        label_event_id=judgement.id,
        label_event_hash=judgement.event_hash,
        evidence=(
            None
            if evidence is None
            else {name: evidence.payload.get(name) for name in _EVIDENCE_FIELDS[kind]}
        ),
        evidence_event_id=None if evidence is None else evidence.id,
        evidence_event_hash=None if evidence is None else evidence.event_hash,
    )


__all__ = [
    "CALIBRATION_FRACTION",
    "EVIDENCE_EVENT",
    "JUDGEMENT_EVENTS",
    "LABEL_RULES_VERSION",
    "Derivation",
    "Example",
    "LabelKind",
    "SourceEvent",
    "Split",
    "Unusable",
    "derive",
    "split_of",
]
