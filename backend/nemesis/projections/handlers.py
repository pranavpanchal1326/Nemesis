"""Projection handlers for the three aggregates that have current-state tables.

Each handler is a pure ``(state, event) -> state`` fold. They are grouped in one
module because reading them together is how you check the invariant that matters
most: **no handler reads anything the event did not carry.** That is easy to
verify across forty short functions in one file and easy to lose across three.

Status transitions are recorded here rather than enforced here. A projector's
job is to say what the log implies; refusing an out-of-order transition would
mean the projection disagrees with history, and history wins. Phase 14's state
machine is what prevents the invalid event from being appended in the first
place — the guard belongs at the write, not at the read.
"""

from __future__ import annotations

from typing import Any

from nemesis.domain.lifecycle import (
    ComplaintStatus,
    DegradationFallback,
    EntityType,
    WorkOrderStatus,
)
from nemesis.events.catalog import COMPLAINT_CLOSURE_OUTCOMES
from nemesis.projections.registry import ProjectedState, ProjectionEvent, projector

# ---------------------------------------------------------------------------
# Complaint
# ---------------------------------------------------------------------------


@projector(EntityType.COMPLAINT, "complaint_submitted")
def _complaint_submitted(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    state.update(
        {
            "status": ComplaintStatus.SUBMITTED.value,
            "latitude": payload["latitude"],
            "longitude": payload["longitude"],
            "description_text": payload.get("description_text"),
            "photo_url": payload.get("photo_url"),
            "audio_url": payload.get("audio_url"),
            "locale": payload.get("locale"),
            "submitter_device_fingerprint": payload.get("device_fingerprint"),
            "reported_at": event.occurred_at,
            # Trust starts neutral and is moved by evidence. Recorded in the
            # projection because §11.1 makes "we could not verify this" a
            # first-class outcome rather than an absence.
            "trust_score": 0.0,
            "is_safety_flagged": False,
            "is_fraud_flagged": False,
        }
    )
    return state


@projector(EntityType.COMPLAINT, "exif_check_completed")
def _exif_check_completed(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    state["exif_present"] = payload["exif_present"]
    state["exif_distance_meters"] = payload.get("distance_meters")
    state["trust_score"] = round(float(state.get("trust_score", 0.0)) + payload["trust_delta"], 6)
    return state


@projector(EntityType.COMPLAINT, "safety_trigger_fired")
def _safety_trigger_fired(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§11.2. Sets the flag *and* the status, because a safety trigger bypasses
    the queue — a projection showing the flag while the status still reads
    ``submitted`` would put the report back in the normal work list."""
    state["is_safety_flagged"] = True
    state["status"] = ComplaintStatus.FLAGGED.value
    state["safety_rule_id"] = event.payload["rule_id"]
    state["safety_ruleset_version"] = event.payload["ruleset_version"]
    return state


@projector(EntityType.COMPLAINT, "classification_scored")
def _classification_scored(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    state.update(
        {
            "category": payload["category"],
            "classification_confidence": payload["confidence"],
            "classifier_model_id": payload["model_id"],
            "prompt_set_version": payload["prompt_set_version"],
        }
    )
    if payload.get("transcript") is not None:
        state["transcript"] = payload["transcript"]
        state["detected_language"] = payload.get("detected_language")
    # Phase 9's v2 fields, read with `.get` because this projector is replayed
    # over v1 events too. The upcaster fills them, so the `.get` is belt and
    # braces rather than the mechanism — but a projector that assumed the
    # upcaster had run would break the moment somebody replayed a raw payload,
    # and a projector must be total over everything the log can hand it.
    state["classification_margin"] = payload.get("margin")
    state["calibration_version"] = payload.get("calibration_version")
    # A safety flag outranks classification: it was routed out of the normal
    # pipeline and must not be walked back into it by a later stage completing.
    if not state.get("is_safety_flagged"):
        state["status"] = ComplaintStatus.CLASSIFIED.value
    return state


@projector(EntityType.COMPLAINT, "media_transcribed")
def _media_transcribed(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§8.4. Puts the transcript in current state whether or not scoring follows.

    **The status is untouched, deliberately.** Transcription is not a lifecycle
    step — the report is still awaiting classification, and moving it forward
    here would show a citizen "classified" for a report nothing has classified.
    The one thing this projector must do is make the text visible, because a
    voice report whose classification later abstains is exactly the report a
    human has to work, and they cannot work it from an audio file they are not
    allowed to be handed.
    """
    payload = event.payload
    state["transcript"] = payload["transcript"]
    state["detected_language"] = payload["language"]
    state["language_confidence"] = payload["language_confidence"]
    state["language_uncertain"] = payload.get("language_uncertain", False)
    state["transcriber_model_id"] = payload["model_id"]
    return state


@projector(EntityType.COMPLAINT, "pipeline_stage_degraded")
def _pipeline_stage_degraded(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§24.2. Records *that* the pipeline degraded, and moves the status only
    for the one fallback whose whole purpose is a status.

    Unrecognised fallback values are recorded and change nothing. A projector
    must be total — it is replayed by builds newer and older than the writer —
    and inventing a status for a fallback this build has never heard of would be
    a guess written into current state.
    """
    payload = event.payload
    state["degraded_stage"] = payload["stage"]
    state["degraded_fallback"] = payload["fallback_taken"]
    state["degraded_failure_mode"] = payload["failure_mode"]
    state["degraded_at"] = event.occurred_at
    # Same precedence rule as classification: a safety flag means the report was
    # routed out of the normal pipeline, and a later degradation must not walk
    # it back into the ordinary work list.
    if payload[
        "fallback_taken"
    ] == DegradationFallback.PENDING_CLASSIFICATION.value and not state.get("is_safety_flagged"):
        state["status"] = ComplaintStatus.PENDING_CLASSIFICATION.value
    return state


@projector(EntityType.COMPLAINT, "severity_scored")
def _severity_scored(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§13.1's breakdown, written so the score can be recomputed from it alone.

    **The breakdown carries every term of the formula, not just the weighted
    inputs.** It used to hold ``components`` and ``weights`` only, which is
    §9.4's v1 shape and cannot keep Phase 12's first gate clause: the score is
    ``max(sum(c*w) * multiplier, floor) * density``, so a complaint in a category
    with an override logged a table that visibly did not add up to its own
    score. The payload is upcast before it reaches here, so a v1 event projects
    with the identity values and still reproduces.

    ``score`` is repeated inside the JSONB although ``severity_score`` sits
    beside it in its own column. That redundancy is deliberate: the breakdown is
    what §13.1 shows a citizen and what the public API serves, and a reader
    holding it must be able to check the arithmetic without also being handed
    the column it came from.
    """
    payload = event.payload
    state.update(
        {
            "severity_score": payload["score"],
            "severity_breakdown": {
                "score": payload["score"],
                "components": payload["components"],
                "weights": payload["weights"],
                "multiplier_applied": payload["multiplier_applied"],
                "floor_applied": payload["floor_applied"],
                "density_multiplier": payload["density_multiplier"],
                # Which components were defaulted rather than measured. A 5.0
                # that was defaulted and a 5.0 that was measured are the same
                # float, and §13.1 owes a citizen the difference.
                "missing_components": payload["missing_components"],
                "reason": payload["reason"],
            },
            "severity_policy_version": payload["policy_version"],
        }
    )
    if not state.get("is_safety_flagged"):
        state["status"] = ComplaintStatus.SCORED.value
    return state


# ---------------------------------------------------------------------------
# Complaint — trust spine (Phase 8)
# ---------------------------------------------------------------------------
#
# **None of these five moves the status, and that is the design.** §11.3 is
# explicit that coordinated-abuse detection *flags, does not auto-block*, and
# §11.1 is explicit that absent EXIF *reduces trust rather than rejecting*. A
# projector that set ``FLAGGED`` on a fraud signal would turn every one of those
# stated non-blocking checks into a block, silently, at the projection layer —
# which is where such a change is hardest to find and easiest to make.
#
# The safety fail-safe is the one §11 check that *does* bypass the pipeline, and
# it already has its own projector above that says so.


@projector(EntityType.COMPLAINT, "media_redacted")
def _media_redacted(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§22.1. Appends rather than overwrites: a report may carry a photo *and*
    an audio clip, and the second redaction must not erase the record of the
    first — which is what a single ``redacted_sha256`` field would do."""
    payload = event.payload
    artefacts = list(state.get("redacted_media", []))
    artefacts.append(
        {
            "source_sha256": payload["source_sha256"],
            "redacted_sha256": payload["redacted_sha256"],
            "media_kind": payload["media_kind"],
            "content_type": payload["content_type"],
            "faces_detected": payload["faces_detected"],
            "faces_blurred": payload["faces_blurred"],
            "detector_id": payload["detector_id"],
            "exif_stripped": payload["exif_stripped"],
            "redacted_at": event.occurred_at,
        }
    )
    state["redacted_media"] = artefacts
    return state


@projector(EntityType.COMPLAINT, "perceptual_duplicate_detected")
def _perceptual_duplicate_detected(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§11.1. Sets the fraud flag and moves trust; leaves the status alone.

    ``is_fraud_flagged`` is the column §9.2 already reserves for this, and it is
    what the review queue filters on. It is not a verdict — §22.2 forbids
    presenting a system flag as settled fact, and the flag's whole destination
    is a human."""
    payload = event.payload
    state["is_fraud_flagged"] = True
    state["trust_score"] = round(float(state.get("trust_score", 0.0)) + payload["trust_delta"], 6)
    matches = list(state.get("perceptual_matches", []))
    matches.append(
        {
            "matched_complaint_id": payload["matched_complaint_id"],
            "matched_media_sha256": payload["matched_media_sha256"],
            "hamming_distance": payload["hamming_distance"],
            "threshold": payload["threshold"],
            "age_hours": payload["age_hours"],
        }
    )
    state["perceptual_matches"] = matches
    return state


@projector(EntityType.COMPLAINT, "abuse_pattern_flagged")
def _abuse_pattern_flagged(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§11.3. Same posture: flag, move trust, never block."""
    payload = event.payload
    state["is_fraud_flagged"] = True
    state["trust_score"] = round(float(state.get("trust_score", 0.0)) + payload["trust_delta"], 6)
    patterns = list(state.get("abuse_patterns", []))
    patterns.append(
        {
            "pattern": payload["pattern"],
            "observation_count": payload["observation_count"],
            "window_hours": payload["window_hours"],
            "evidence": payload.get("evidence", {}),
        }
    )
    state["abuse_patterns"] = patterns
    return state


@projector(EntityType.COMPLAINT, "review_queued")
def _review_queued(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§11.4. Keyed by reason, so a repeat updates the entry it already has.

    A list that grew on every occurrence would make "how many things is a human
    waiting on for this report" a number that counts retries, and the queue's
    own uniqueness constraint says otherwise."""
    payload = event.payload
    reviews = dict(state.get("reviews", {}))
    reviews[payload["reason"]] = {
        "review_item_id": payload["review_item_id"],
        "status": "open",
        "priority": payload["priority"],
        "occurrences": payload["occurrences"],
        "evidence_hash": payload["evidence_hash"],
        "queued_at": event.occurred_at,
    }
    state["reviews"] = reviews
    state["open_review_count"] = sum(1 for item in reviews.values() if item["status"] == "open")
    return state


@projector(EntityType.COMPLAINT, "review_decided")
def _review_decided(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """The decision, folded onto the item it decided.

    Total over an unrecognised ``reason``: a build replaying a log written by a
    newer build must record the decision rather than raise, so an entry is
    created if the queueing event is one this build does not project."""
    payload = event.payload
    reviews = dict(state.get("reviews", {}))
    entry = dict(reviews.get(payload["reason"], {}))
    entry.update(
        {
            "review_item_id": payload["review_item_id"],
            "status": "decided",
            "decision": payload["decision"],
            "rationale": payload["rationale"],
            "decided_by": payload.get("decided_by"),
            "decided_by_label": payload["decided_by_label"],
            "evidence_hash": payload["evidence_hash"],
            "decided_at": event.occurred_at,
        }
    )
    reviews[payload["reason"]] = entry
    state["reviews"] = reviews
    state["open_review_count"] = sum(1 for item in reviews.values() if item["status"] == "open")
    return state


@projector(EntityType.COMPLAINT, "complaint_clustered")
def _complaint_clustered(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """The complaint-side half of a dedup decision.

    Sets ``cluster_id``, which ``projections.writer`` materialises onto the
    ``complaints`` row — the column every downstream join uses and which nothing
    before Phase 10 wrote. ``status`` advances to ``clustered`` only from the
    states where that is the next step: a report that was flagged for safety or
    parked as unclassifiable has a status that means something, and dedup
    running afterwards must not overwrite it with a routine one.
    """
    payload = event.payload
    state["cluster_id"] = str(payload["cluster_id"])
    state["dedup_outcome"] = payload["outcome"]
    state["dedup_confidence"] = payload.get("combined_confidence")
    state["dedup_policy_version"] = payload["policy_version"]
    if state.get("status") in (
        ComplaintStatus.CLASSIFIED.value,
        ComplaintStatus.VERIFYING.value,
        ComplaintStatus.SUBMITTED.value,
    ):
        state["status"] = ComplaintStatus.CLUSTERED.value
    return state


@projector(EntityType.COMPLAINT, "complaint_closure_recorded")
def _complaint_closure_recorded(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§21.2's closure, applied to the report — Phase 15.

    **Unconditional, unlike ``complaint_clustered`` above.** That projector
    guards its status write because dedup runs *after* safety and must not
    overwrite a flag that means something. A closure is the other way round: it
    is the last thing that happens to a report, and a complaint that was
    safety-flagged and then had its work order verified and confirmed is
    closed — the flag is still in its chain and on ``is_safety_flagged``, which
    is where a reader looks for it. Refusing to close a flagged report would
    leave the §11.2 fail-safe quietly holding reports open forever.

    The outcome-to-status mapping lives in ``events.catalog`` beside the payload
    that validates against it, so the vocabulary and its meaning cannot drift
    into two files.
    """
    payload = event.payload
    outcome = payload["outcome"]
    state["status"] = COMPLAINT_CLOSURE_OUTCOMES[outcome]
    state["closure_outcome"] = outcome
    state["closure_work_order_id"] = str(payload["work_order_id"])
    # Recorded on the report's own chain, so the citizen-facing read does not
    # have to reach into a work order to answer §44's question.
    state["closure_auto_confirmed"] = payload.get("auto_confirmed")
    state["closure_ssim_score"] = payload.get("ssim_score")
    state["closure_recorded_at"] = event.occurred_at
    return state


# ---------------------------------------------------------------------------
# Cluster
# ---------------------------------------------------------------------------


@projector(EntityType.COMPLAINT_CLUSTER, "cluster_created")
def _cluster_created(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    state.update(
        {
            "latitude": payload["latitude"],
            "longitude": payload["longitude"],
            "complaint_ids": [str(payload["seed_complaint_id"])],
            "report_count": 1,
            "first_reported": event.occurred_at,
            "last_reported": event.occurred_at,
        }
    )
    return state


@projector(EntityType.COMPLAINT_CLUSTER, "cluster_match_found")
def _cluster_match_found(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    members: list[str] = list(state.get("complaint_ids", []))
    complaint_id = str(payload["complaint_id"])
    # Idempotent membership. A retried merge task must not inflate the report
    # count — §12.5 re-scores on report count crossing a threshold, so a double
    # count is a severity escalation manufactured by a redelivery.
    if complaint_id not in members:
        members.append(complaint_id)
    state["complaint_ids"] = members
    state["report_count"] = len(members)
    state["last_reported"] = event.occurred_at
    state["confidence"] = payload["combined_confidence"]
    state["dedup_policy_version"] = payload["policy_version"]
    return state


@projector(EntityType.COMPLAINT_CLUSTER, "cluster_merge_reverted")
def _cluster_merge_reverted(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§14.3. The compensating event removes the member; the merge event stays
    in the log. History records the mistake and the correction, not just the
    corrected result."""
    members: list[str] = [
        member
        for member in state.get("complaint_ids", [])
        if member != str(event.payload["complaint_id"])
    ]
    state["complaint_ids"] = members
    state["report_count"] = len(members)
    # The report that left takes its score with it. Guarded so an incident that
    # was never scored projects exactly as it did before severity was recorded.
    if "member_severity" in state:
        _combine_severity(state, state["member_severity"])
    reverts: list[Any] = list(state.get("reverted_merges", []))
    reverts.append(
        {
            "complaint_id": str(event.payload["complaint_id"]),
            "reason": event.payload["reason"],
            "at": event.occurred_at,
        }
    )
    state["reverted_merges"] = reverts
    return state


@projector(EntityType.COMPLAINT_CLUSTER, "cluster_severity_recorded")
def _cluster_severity_recorded(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """Latest score per report; the incident takes the highest (ADR-0093)."""
    payload = event.payload
    _combine_severity(
        state,
        {**state.get("member_severity", {}), str(payload["complaint_id"]): payload["score"]},
    )
    return state


def _combine_severity(state: ProjectedState, scores: dict[str, float]) -> None:
    """Set the incident's severity from the scores of its current members.

    **The highest, not the average.** The reports describe one defect, so a
    milder second report is a worse photograph of it and not evidence that it is
    less dangerous. An average would let each duplicate push a severe job down
    the queue. How *many* people reported it is already in every score, through
    the ``cluster_count`` component and §12.5's density rule.

    Scores of reports that are not members are dropped, so a score that arrives
    after its merge was undone cannot raise an incident it no longer belongs to.
    """
    members = set(state.get("complaint_ids", []))
    kept = {member: score for member, score in scores.items() if member in members}
    state["member_severity"] = kept
    state["current_severity"] = max(kept.values(), default=None)


# ---------------------------------------------------------------------------
# Work order
# ---------------------------------------------------------------------------


@projector(EntityType.WORK_ORDER, "work_order_created")
def _work_order_created(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    state.update(
        {
            "status": WorkOrderStatus.CREATED.value,
            "cluster_id": str(payload["cluster_id"]),
            "department_id": _optional_str(payload.get("department_id")),
            "routing_rule_id": payload.get("routing_rule_id"),
            "routing_policy_version": payload.get("policy_version"),
        }
    )
    return state


@projector(EntityType.WORK_ORDER, "sla_assigned")
def _sla_assigned(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§27.2's three instants, plus the budget that produced them.

    A later ``sla_assigned`` supersedes an earlier one — a retuned matrix, a
    redrawn calendar, a reassignment to a department that works different hours
    — and because it is a separate event rather than a field on
    ``work_order_created``, the history shows the deadline moving instead of
    requiring an edit the chain forbids.

    ``sla_escalated_at`` is cleared, deliberately. A deadline that moves outward
    un-breaches the work order, and leaving the flag set would mean the new
    deadline could never escalate — a job silently exempted from §27.2 by having
    once been late.
    """
    payload = event.payload
    state.update(
        {
            "sla_deadline": payload["resolution_deadline"],
            "sla_response_deadline": payload["response_deadline"],
            "sla_escalate_at": payload["escalate_at"],
            "sla_policy_version": payload["policy_version"],
            "sla_escalated_at": None,
        }
    )
    return state


@projector(EntityType.WORK_ORDER, "sla_escalated")
def _sla_escalated(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """Records that an escalation fired, which is what makes the sweep idempotent.

    The status is untouched. §27.2 escalation is a notification, not a state
    transition: a breached job is still in progress, and moving it to some
    `escalated` status would take it out of whatever queue the crew is actually
    working from.
    """
    state["sla_escalated_at"] = event.payload["observed_at"]
    state["sla_escalation_kind"] = event.payload["kind"]
    return state


@projector(EntityType.WORK_ORDER, "work_order_assigned")
def _work_order_assigned(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    state.update(
        {
            "status": WorkOrderStatus.ASSIGNED.value,
            "assignee_type": payload["assignee_type"],
            "assignee_id": str(payload["assignee_id"]),
            "sla_policy_version": payload.get("sla_policy_version"),
            "selection_rank": payload.get("selection_rank"),
        }
    )
    # **Only set when the payload carries one.** v2 made ``sla_deadline``
    # nullable (a tenant with no SLA matrix, an unscored incident), and
    # assigning the null through would *clear* a deadline ``sla_assigned`` had
    # already established — silently exempting the job from the §27.2 sweep,
    # with a row that still looks complete. An assignment is not the event that
    # decides a deadline; ``sla_assigned`` is.
    if payload.get("sla_deadline") is not None:
        state["sla_deadline"] = payload["sla_deadline"]
    return state


@projector(EntityType.WORK_ORDER, "work_order_transitioned")
def _work_order_transitioned(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """Apply one move of the §9.2 state machine.

    The status is taken from ``to_status`` rather than recomputed from the
    action, and that is safe because the payload schema refuses a triple the
    state machine does not contain — ``WorkOrderTransitionedV1`` validates
    ``(action, from_status, to_status)`` against
    ``domain.lifecycle.WORK_ORDER_TRANSITIONS``. Recomputing here would put the
    table in two places, and the projection layer must not import
    ``nemesis.workflow``.

    ``from_status`` is deliberately **not** checked against the state the
    replay has reached. A projector that refused a mismatch would make one bad
    historical row poison every subsequent replay of that work order, which is
    an outage with no recovery path; the append path is where legality is
    enforced, and it was.
    """
    payload = event.payload
    state.update(
        {
            "status": payload["to_status"],
            "last_action": payload["action"],
            "last_action_reason": payload.get("reason"),
            "last_action_at": event.occurred_at,
        }
    )
    return state


@projector(EntityType.WORK_ORDER, "budget_allocated")
def _budget_allocated(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """A costing, superseding any earlier one.

    Superseding rather than accumulating: a budget is an estimate of what the
    job will cost, revising an estimate is ordinary, and two allocations that
    summed would make the total depend on how many times somebody opened the
    form. The history keeps both, which is the point of recording it as an
    event rather than as a column write.
    """
    payload = event.payload
    state.update(
        {
            "budgeted_cost": payload["total"],
            "budget_currency": payload["currency"],
            "budget_lines": payload["lines"],
            "rate_card_version": payload["rate_card_version"],
            "funding_source": payload.get("funding_source"),
            "fiscal_year": payload.get("fiscal_year"),
        }
    )
    return state


@projector(EntityType.WORK_ORDER, "budget_spent")
def _budget_spent(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    state.update(
        {
            "actual_cost": payload["total"],
            "budget_currency": payload["currency"],
            "spend_lines": payload["lines"],
            "spend_deviation_fraction": payload.get("deviation_fraction"),
            # Recorded, never recomputed: the tolerance belonged to the rate
            # card revision that applied, and a later card can legitimately
            # loosen it. See ``BudgetSpentV1``.
            "spend_within_tolerance": payload["within_tolerance"],
            "invoice_ref": payload.get("invoice_ref"),
        }
    )
    return state


@projector(EntityType.WORK_ORDER, "milestone_evidence_uploaded")
def _milestone_evidence_uploaded(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """Append to the milestone trail, and advance the current stage.

    The trail is a list rather than a stage column alone, because the question
    the fund-release gate asks is "has evidence been recorded at *completion*",
    and a single column only remembers the most recent stage — a crew that
    photographed completion and then logged a follow-up note at ``mid`` would
    appear never to have finished.
    """
    payload = event.payload
    trail: list[Any] = list(state.get("milestones", []))
    trail.append(
        {
            "stage": payload["stage"],
            "media_sha256": payload.get("media_sha256"),
            "note": payload.get("note"),
            "actor_label": payload.get("actor_label"),
            "at": event.occurred_at,
        }
    )
    state["milestones"] = trail
    state["milestone_stage"] = payload["stage"]
    return state


@projector(EntityType.WORK_ORDER, "fund_release_simulated")
def _fund_release_simulated(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """SIMULATED (§44). Sets a flag; nothing in this system disburses.

    The projected key is ``fund_released`` because that is the column §9.2
    named, and the column comment, the event type's own name
    (``fund_release_simulated``) and the API response all carry the label. There
    is no event in this registry that records a real disbursement.
    """
    state["fund_released"] = True
    state["fund_release_amount"] = event.payload.get("amount")
    state["fund_released_at"] = event.occurred_at
    state["fund_release_justification"] = event.payload["justification"]
    return state


@projector(EntityType.WORK_ORDER, "ssim_verification_completed")
def _ssim_verification_completed(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    payload = event.payload
    state["ssim_score"] = payload["ssim_score"]
    state["ssim_threshold"] = payload["threshold"]
    state["ssim_passed"] = payload["passed"]
    state["perceptual_hash_matched"] = payload["perceptual_hash_matched"]
    # Phase 15, v2 of the payload. ``.get`` rather than ``[]`` because a v1
    # event recorded before the field existed is still in the log and still
    # replays — the upcaster supplies ``None``, and a projector that indexed it
    # would turn every historic verification into a replay failure.
    state["perceptual_distance"] = payload.get("perceptual_hash_distance")
    state["verified_at"] = event.occurred_at
    # A perceptual-hash match means the "after" photo *is* the "before" photo.
    # It cannot advance to pending_verification however high the SSIM score is —
    # in fact a resubmitted photo scores near 1.0, which is why the two signals
    # are read together here rather than either one alone.
    if payload["passed"] and not payload["perceptual_hash_matched"]:
        state["status"] = WorkOrderStatus.PENDING_VERIFICATION.value
    else:
        state["status"] = WorkOrderStatus.IN_PROGRESS.value
    return state


@projector(EntityType.WORK_ORDER, "citizen_confirmation_requested")
def _citizen_confirmation_requested(
    state: ProjectedState, event: ProjectionEvent
) -> ProjectedState:
    state["confirmation_requested_at"] = event.occurred_at
    state["confirmation_window_hours"] = event.payload["window_hours"]
    state["confirmation_channel"] = event.payload["channel"]
    return state


@projector(EntityType.WORK_ORDER, "citizen_confirmed")
def _citizen_confirmed(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    """§44 requires an auto-confirmed closure to stay distinguishable from a
    real one everywhere it surfaces — so the projection carries the distinction
    rather than collapsing both into ``closed``."""
    state["status"] = WorkOrderStatus.CLOSED.value
    state["auto_confirmed"] = event.payload["auto_confirmed"]
    state["confirmed_by"] = _optional_str(event.payload.get("confirmed_by"))
    state["closed_at"] = event.occurred_at
    return state


@projector(EntityType.WORK_ORDER, "citizen_disputed")
def _citizen_disputed(state: ProjectedState, event: ProjectionEvent) -> ProjectedState:
    state["status"] = WorkOrderStatus.DISPUTED.value
    state["dispute_reason"] = event.payload["reason"]
    state["disputed_by"] = _optional_str(event.payload.get("disputed_by"))
    state["disputed_at"] = event.occurred_at
    return state


def _optional_str(value: Any) -> str | None:
    return None if value is None else str(value)
