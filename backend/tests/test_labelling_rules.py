"""What counts as a label, and what must never be turned into one (ADR-0094)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from nemesis.labelling.labels import LabelKind, SourceEvent, Split, derive, split_of

WHEN = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
REPORT = uuid.UUID(int=1)
CLUSTER = uuid.UUID(int=2)
JOB = uuid.UUID(int=3)


def event(sequence: int, event_type: str, entity: uuid.UUID, **payload: Any) -> SourceEvent:
    return SourceEvent(
        id=entity.int * 100 + sequence,
        event_hash=f"{entity.int}-{sequence}",
        entity_id=entity,
        sequence=sequence,
        event_type=event_type,
        occurred_at=WHEN,
        payload=payload,
    )


def scored(sequence: int, category: str) -> SourceEvent:
    return event(
        sequence,
        "classification_scored",
        REPORT,
        category=category,
        confidence=0.6,
        margin=0.1,
        raw_similarities={"pothole": 0.8, "water_leak": 0.7},
        transcript="my name is Asha and I live at number 4",
    )


def test_a_label_carries_what_the_classifier_said_before_the_person_answered() -> None:
    found = derive(
        LabelKind.CATEGORY,
        [
            scored(1, "pothole"),
            event(2, "category_judged", REPORT, category="water_leak"),
            scored(3, "streetlight"),
        ],
    )
    (example,) = found.examples
    assert example.label == "water_leak"
    assert example.evidence is not None
    assert example.evidence["category"] == "pothole"
    assert example.evidence_event_hash == "1-1"
    assert example.label_event_hash == "1-2"


def test_nothing_the_citizen_said_is_copied_into_a_label() -> None:
    found = derive(
        LabelKind.CATEGORY,
        [
            scored(1, "pothole"),
            event(2, "category_judged", REPORT, category="pothole", rationale="Asha's road"),
        ],
    )
    assert "Asha" not in repr(found.examples)


def test_a_report_no_model_scored_can_still_be_labelled() -> None:
    found = derive(LabelKind.CATEGORY, [event(2, "category_judged", REPORT, category="pothole")])
    (example,) = found.examples
    assert example.evidence is None
    assert example.evidence_event_id is None


def test_the_latest_answer_wins_and_the_earlier_one_is_counted() -> None:
    found = derive(
        LabelKind.CATEGORY,
        [
            event(5, "category_judged", REPORT, category="water_leak"),
            event(2, "category_judged", REPORT, category="pothole"),
        ],
    )
    assert [example.label for example in found.examples] == ["water_leak"]
    assert found.unusable == {"superseded": 1}


def test_an_undone_merge_is_a_label_about_that_match() -> None:
    other = str(uuid.UUID(int=9))
    found = derive(
        LabelKind.INCIDENT,
        [
            event(2, "cluster_match_found", CLUSTER, complaint_id=str(REPORT), text_similarity=0.9),
            event(3, "cluster_match_found", CLUSTER, complaint_id=other, text_similarity=0.4),
            event(4, "cluster_merge_reverted", CLUSTER, complaint_id=str(REPORT), reason="no"),
        ],
    )
    (example,) = found.examples
    assert (example.label, example.subject_id, example.group_id) == ("different", REPORT, CLUSTER)
    assert example.evidence is not None
    assert example.evidence["text_similarity"] == 0.9


def test_undoing_the_report_that_started_the_incident_is_not_a_label() -> None:
    found = derive(
        LabelKind.INCIDENT,
        [event(4, "cluster_merge_reverted", CLUSTER, complaint_id=str(REPORT), reason="no")],
    )
    assert found.examples == ()
    assert found.unusable == {"no_recorded_match": 1}


def test_approve_on_a_possible_duplicate_is_never_read_as_same_or_different() -> None:
    """The queue does not say what approving one means, so a guess would be a
    label nobody gave."""
    found = derive(
        LabelKind.INCIDENT,
        [
            event(1, "review_decided", REPORT, reason="ambiguous_dedup", decision="approve"),
            event(2, "review_decided", REPORT, reason="ambiguous_dedup", decision="escalate"),
            event(3, "review_decided", REPORT, reason="exif_mismatch", decision="reject"),
        ],
    )
    assert found.examples == ()
    assert found.unusable == {"answer_not_defined": 1, "escalated": 1}


def test_a_citizen_who_never_answered_did_not_confirm_a_repair() -> None:
    found = derive(
        LabelKind.REPAIR,
        [
            event(1, "ssim_verification_completed", JOB, ssim_score=0.7),
            event(2, "citizen_disputed", JOB, reason="still broken"),
            event(3, "ssim_verification_completed", JOB, ssim_score=0.9),
            event(4, "citizen_confirmed", JOB, auto_confirmed=False),
            event(5, "citizen_confirmed", JOB, auto_confirmed=True),
        ],
    )
    assert [
        (example.label, example.evidence and example.evidence["ssim_score"])
        for example in found.examples
    ] == [("not_repaired", 0.7), ("repaired", 0.9)]
    assert found.unusable == {"nobody_answered": 1}


def test_reports_of_one_incident_never_straddle_the_split() -> None:
    reports = [uuid.UUID(int=n) for n in range(10, 40)]
    found = derive(
        LabelKind.CATEGORY,
        [event(1, "category_judged", report, category="pothole") for report in reports],
        first_cluster=dict.fromkeys(reports, CLUSTER),
    )
    assert len(found.examples) == len(reports)
    assert {example.split for example in found.examples} == {split_of(CLUSTER)}


def test_the_split_is_fixed_by_id_and_holds_out_about_two_thirds() -> None:
    held_out = sum(split_of(uuid.UUID(int=n)) is Split.HOLDOUT for n in range(3_000))
    assert 0.63 < held_out / 3_000 < 0.70
    # Pinned: changing the rule would move measured reports onto the fitting side.
    fitted = [n for n in range(1, 13) if split_of(uuid.UUID(int=n)) is Split.CALIBRATION]
    assert fitted == [2, 3, 8, 9, 10]
