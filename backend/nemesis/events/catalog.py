"""The §9.4 event catalog as versioned, validated payload schemas.

**What is registered here, and what deliberately is not.**

Registering an event type fixes its payload shape under a compatibility rule
that is expensive to change on purpose — that is the whole point of the
registry. So inventing a payload for a stage whose implementation is six phases
away would be the opposite of careful: it locks in a guess, and the phase that
finally builds it pays for the guess with a version bump and an upcaster that
exist only to correct something nobody had learned yet.

The catalog therefore registers the events whose shape the blueprint already
determines, and records the rest in ``DEFERRED_EVENT_TYPES`` with the phase that
owns them. ``scripts/check_event_schemas.py`` parses §9.4 **from the blueprint**
and fails if a catalogued type is neither registered nor explicitly deferred —
so a type added to the blueprint later fails CI instead of being noticed never.

**Deviation from §9.4's naming.** The blueprint names the scoring event
``severity_rubric_v1_scored``, versioning the rubric inside the event *type*.
This registers ``severity_scored`` with the rubric identifier in the payload
instead. Encoding a version in the type name means rubric v2 is a *different
event type* with no upcaster path from v1 — replay would have to know that two
unrelated names mean the same thing, which is critique-log defect #11 arriving
by a side door. The version belongs in the two places built to carry it: the
registry's ``event_version`` for payload shape, and ``policy_version`` for which
rubric did the scoring.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from nemesis.domain.lifecycle import ComplaintStatus, EntityType
from nemesis.events.canonical import MAX_SAFE_INTEGER, CanonicalisationError, canonicalise
from nemesis.events.registry import register_event

#: What a ``complaint_closure_recorded`` may say happened, and the status
#: ``projections.handlers`` maps each one to. A dict rather than a set
#: because the mapping *is* the vocabulary's meaning: a value here with no
#: status would validate and project nothing, which is the one failure a
#: closed set is supposed to prevent.
#:
#: ``verified`` → ``resolved`` is the pair worth reading twice. §21.2 makes
#: "resolved" the state of a repair that has *passed verification and is
#: awaiting its citizen*, not the state of a closed report — which is why
#: the Phase 15 gate clause is that nothing reaches ``resolved`` without a
#: passing SSIM delta, and why ``closed`` is a separate, later fact.
COMPLAINT_CLOSURE_OUTCOMES: Final[dict[str, str]] = {
    "verified": ComplaintStatus.RESOLVED.value,
    "confirmed": ComplaintStatus.CLOSED.value,
    #: A department closed the job itself. **A third, distinguishable thing**,
    #: and not a variant of ``confirmed``: no citizen was behind it and no
    #: window expired, so neither value of ``auto_confirmed`` would be honest.
    #: §44 requires an auto-confirmed closure to stay distinguishable from a
    #: confirmed one; folding a department's own closure into either would have
    #: made a third kind of closure invisible, which is the same mistake one
    #: step further out.
    "closed_by_department": ComplaintStatus.CLOSED.value,
    "disputed": ComplaintStatus.DISPUTED.value,
    "reopened": ComplaintStatus.IN_PROGRESS.value,
}

#: A probability or normalised score. Bounded here rather than checked at the
#: call site, so an out-of-range confidence is rejected before it is hashed into
#: a permanent record.
Confidence = Annotated[float, Field(ge=0.0, le=1.0)]

#: WGS84. Bounds are the real ones, not a sanity range: a longitude of 200 is a
#: bug in the client, and storing it would place a complaint outside the planet.
Latitude = Annotated[float, Field(ge=-90.0, le=90.0)]
Longitude = Annotated[float, Field(ge=-180.0, le=180.0)]


class EventPayload(BaseModel):
    """Base for every event payload.

    ``extra="forbid"`` because a field the schema does not declare is a field
    replay cannot interpret, and accepting it means the log quietly accumulates
    data with no owner. ``frozen=True`` because a payload that can be mutated
    after validation can be mutated after hashing.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=False)

    @model_validator(mode="after")
    def _must_be_canonicalisable(self) -> EventPayload:
        """Reject at the boundary anything the chain could not hash stably.

        Validation and canonicalisation are checked together on purpose. A
        payload that validates but cannot be canonicalised — a NaN severity, an
        integer beyond double precision — would fail inside
        ``EventStore.append``, after the caller believed the event was accepted
        and possibly after other work in the same transaction had been done.
        """
        dumped = self.model_dump(mode="json")
        _reject_unsafe_integers(dumped)
        try:
            canonicalise(dumped)
        except CanonicalisationError as exc:
            raise ValueError(f"payload cannot be canonicalised: {exc}") from exc
        return self


def _reject_unsafe_integers(value: Any, path: str = "") -> None:
    """Refuse integers that lose precision as doubles.

    The canonicaliser accepts them — it has to, because re-reading its own
    output produces them — but a *payload* containing one is a design mistake
    with a knowable consequence: any JavaScript consumer of the §16.3 public API
    reads a different number than the one that was signed.
    """
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if not -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
            raise ValueError(
                f"integer at {path or 'root'} exceeds safe double precision; "
                f"use a string if the exact digits matter"
            )
    elif isinstance(value, dict):
        for key, item in value.items():
            _reject_unsafe_integers(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_unsafe_integers(item, f"{path}[{index}]")


# ---------------------------------------------------------------------------
# Complaint chain
# ---------------------------------------------------------------------------


@register_event("complaint_submitted", version=1, entity_type=EntityType.COMPLAINT)
class ComplaintSubmittedV1(EventPayload):
    """A citizen submitted a report (§10 step 1).

    Media are referenced by URL, never embedded. A photo inlined into the
    payload would be hashed into an append-only log that must live for years and
    can never be deleted — which collides head-on with the §22 face-blur
    obligation and Phase 26's erasure requirement.
    """

    latitude: Latitude
    longitude: Longitude
    description_text: str | None = None
    photo_url: str | None = None
    audio_url: str | None = None
    #: The tenant's locale tag for the submission, so transcription and
    #: classification know which language models to reach for.
    locale: str | None = None
    #: §11.3 abuse clustering. Never leaves the system; Phase 4 scrubs it.
    device_fingerprint: str | None = None
    submitted_via: str = "web"


@register_event("exif_check_completed", version=1, entity_type=EntityType.COMPLAINT)
class ExifCheckCompletedV1(EventPayload):
    """§11.1 EXIF/GPS cross-check.

    ``exif_present=False`` **reduces trust**; it is not a rejection, and the
    schema keeps that distinction visible by making the distance optional rather
    than defaulting it to zero. A default of zero would read downstream as
    "EXIF confirmed the location", which is the opposite of what happened.
    """

    exif_present: bool
    distance_meters: float | None = Field(default=None, ge=0.0)
    trust_delta: float
    reason: str | None = None


@register_event("safety_trigger_fired", version=1, entity_type=EntityType.COMPLAINT)
class SafetyTriggerFiredV1(EventPayload):
    """§11.2 deterministic fail-safe. Bypasses the queue, so it records *why*."""

    #: Which rule matched. Phase 6 makes the ruleset governed data; the id is
    #: recorded so a decision can always be traced to the exact approved version
    #: that produced it, even after the ruleset changes.
    rule_id: str
    ruleset_version: str
    matched_terms: list[str] = Field(default_factory=list)
    detection_source: str = Field(description="'keyword' | 'visual' | 'both'")


@register_event("classification_scored", version=1, entity_type=EntityType.COMPLAINT)
class ClassificationScoredV1(EventPayload):
    """§10 step 3. CLIP zero-shot against the tenant's taxonomy prompt set."""

    #: A tenant taxonomy node key — never one of a fixed five categories.
    category: str
    confidence: Confidence
    model_id: str
    prompt_set_version: str
    #: Runner-up scores, kept because Phase 11's active learning ranks review
    #: candidates by margin, and a margin cannot be reconstructed after the fact
    #: from the winner alone.
    alternatives: dict[str, float] = Field(default_factory=dict)
    transcript: str | None = None
    detected_language: str | None = None


def _classification_scored_v1_to_v2(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Fill the Phase 9 evidence fields for an event written before Phase 9.

    Every default here is a statement that the information *was not recorded*,
    never a reconstruction. ``margin`` is 0.0 rather than derived from
    ``alternatives``, because a v1 event's alternatives were whatever its writer
    chose to include and a margin computed from a partial distribution is a
    number with no provenance. ``calibration_version`` says so in words for the
    same reason: the alternative — restating today's stamp — would attribute a
    historical decision to a document that did not exist when it was made.
    """
    upcast = dict(payload)
    upcast.setdefault("margin", 0.0)
    upcast.setdefault("raw_similarities", {})
    upcast.setdefault("calibration_version", "unrecorded:pre-phase-9")
    upcast.setdefault("model_ids", {})
    upcast.setdefault("language_confidence", None)
    return upcast


@register_event(
    "classification_scored",
    version=2,
    entity_type=EntityType.COMPLAINT,
    upcaster_from_previous=_classification_scored_v1_to_v2,
)
class ClassificationScoredV2(EventPayload):
    """§10 step 3, as Phase 9 actually performs it.

    **Why a version rather than an edit.** v1 was registered in Phase 2 from
    §9.4's description, before anything could produce one. Editing it would still
    be the wrong move — ``schema_lock.json`` exists so that "nothing has been
    written yet" is never the argument, because the next schema change will be
    made by somebody for whom it is not true, and the rule has to hold before it
    is tested rather than after.

    **What the four new fields buy, concretely.** They make a *calibration*
    change backtestable. Phase 7 replays the log to ask "what would this document
    have decided", and for a rubric or an SLA the log already carries the inputs.
    For classification it did not: v1 recorded the calibrated probabilities and
    nothing about the similarities they were computed from, so replaying a new
    temperature would have required re-embedding every photograph — which costs
    more than the change is worth and silently folds *model* drift into a report
    about *policy*. ``raw_similarities`` is the model's output before any
    governed number touched it, which is exactly the boundary a backtest needs.

    **``model_ids`` is a map rather than more scalar fields.** A submission can
    be scored by up to three models — the image tower, the text encoder, the
    transcriber — and which of them ran depends on what the citizen attached. A
    fixed set of nullable columns would encode today's three into a schema that
    lives forever; the map records what actually ran, keyed by role.
    """

    #: A tenant taxonomy node key — never one of a fixed five categories.
    category: str
    confidence: Confidence
    #: The model that produced the winning modality. Kept from v1 unchanged: it
    #: is what ``complaints.classifier_model_id`` projects from, and Phase 11
    #: will group training examples by it.
    model_id: str
    prompt_set_version: str
    #: Runner-up scores, kept because Phase 11's active learning ranks review
    #: candidates by margin, and a margin cannot be reconstructed after the fact
    #: from the winner alone.
    alternatives: dict[str, float] = Field(default_factory=dict)
    transcript: str | None = None
    detected_language: str | None = None

    #: The winner's lead over the runner-up, after calibration. Recorded rather
    #: than derived on read: ``alternatives`` is truncated by nothing today, but
    #: a future writer that caps it at five entries would silently change what a
    #: derived margin meant for every event after the change.
    margin: float = 0.0
    #: Category → cosine similarity, before temperature, bias, or softmax. The
    #: model's own opinion, which is the only part of this event a calibration
    #: change does not invalidate.
    raw_similarities: dict[str, float] = Field(default_factory=dict)
    #: Which ``perception_calibration`` revision turned those similarities into
    #: the confidence above. The same contract ``severity_scored.policy_version``
    #: has, for the same reason.
    calibration_version: str = "unrecorded"
    #: Role → model id, for every model that contributed. Roles are
    #: ``image``/``text``/``transcribe``, matching ``EncoderKind``.
    model_ids: dict[str, str] = Field(default_factory=dict)
    #: How sure the transcriber was about the language, when one ran. ``None``
    #: for a submission with no audio — distinct from 0.0, which would mean a
    #: transcriber ran and had no idea.
    language_confidence: Confidence | None = None


@register_event("media_transcribed", version=1, entity_type=EntityType.COMPLAINT)
class MediaTranscribedV1(EventPayload):
    """§8.4. A voice complaint became text, and in which language.

    **Not in §9.4, and deliberately added anyway** — the same argument the trust
    spine's events make below. §8.4 promises a citizen can report in Hindi,
    Marathi or English by speaking, and without this event the *only* record that
    a transcription happened is a field inside ``classification_scored``. That
    fails in the case §8.4 cares most about: a voice report whose classification
    abstains emits no ``classification_scored`` at all, so the transcript — the
    thing a human reviewer needs in order to work the report — would exist
    nowhere in the log.

    **Why the transcript is also carried on ``classification_scored``.** Not an
    oversight and not redundancy for its own sake: a classification is only
    re-arguable if the exact text it scored sits next to it, and "read the
    preceding transcription event, assuming one exists and assuming nothing
    re-transcribed in between" is a chain of assumptions a reviewer should not
    have to make. This event records *that a transcription happened*; that field
    records *what was scored*.

    **No audio, ever.** The clip stays in quarantine under §22.4's retention
    clock, exactly like the photograph, for all of ADR-0031's reasons — the log
    lives for years and cannot be redacted after the fact.
    """

    transcript: str
    #: BCP-47, from the model's own detection. Not constrained to the tenant's
    #: declared locales: a citizen who speaks something the tenant did not list
    #: is precisely the population §8.4 exists for, and recording their language
    #: as one of the declared ones would be a fabrication.
    language: str
    language_confidence: Confidence
    #: The clip's length, not the inference time. §27.1's budget is meaningless
    #: without it — a p95 over four-second and ninety-second clips mixed together
    #: tracks the length distribution rather than the model.
    audio_seconds: float = Field(ge=0.0)
    model_id: str
    #: True when detection scored below the tenant's ``min_language_confidence``
    #: and the locale-specific prompt set was therefore *not* used. Recorded
    #: because the alternative is a reviewer wondering why a Marathi report was
    #: scored against the default locale's prompts.
    language_uncertain: bool = False


def _media_transcribed_v1_to_v2(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Nothing limited how much of a clip was heard before v2, so none was cut."""
    upcast = dict(payload)
    upcast.setdefault("cut_short", False)
    return upcast


@register_event(
    "media_transcribed",
    version=2,
    entity_type=EntityType.COMPLAINT,
    upcaster_from_previous=_media_transcribed_v1_to_v2,
)
class MediaTranscribedV2(EventPayload):
    """§8.4, now that a clip can run on past what is listened to.

    In v1 the clip's length and the part that was heard were one fact. They are
    two once ``max_audio_seconds`` is enforced, and a transcript that stops in the
    middle has to say so itself: nobody can be handed the clip to find out.
    """

    transcript: str
    #: From the model's own detection, and never constrained. See v1.
    language: str
    language_confidence: Confidence
    #: How much was listened to: the whole clip, unless ``cut_short``.
    audio_seconds: float = Field(ge=0.0)
    model_id: str
    #: The tenant's default prompts were used, not this language's. See v1.
    language_uncertain: bool = False
    #: The clip ran on. What was said after ``audio_seconds`` was never heard, by
    #: the safety check included.
    cut_short: bool = False


@register_event("pipeline_stage_degraded", version=1, entity_type=EntityType.COMPLAINT)
class PipelineStageDegradedV1(EventPayload):
    """§24.2: a stage took its fallback path instead of doing its job.

    **Not in §9.4, and deliberately added anyway.** ``system_degradation``
    already records that a dependency failed, but it lives on the ``system``
    chain — which is correct for "Ollama was unreachable for nine minutes" and
    useless for "*this* complaint was processed without a classifier". §24.2
    requires the degraded report to reach ``pending_classification``, and a
    status is projected state: reaching it without an event on the complaint's
    own chain would mean mutating a row the log does not explain, which is the
    one thing §9.1 forbids.

    So both are emitted, and they are not redundant. The system event answers
    "what broke"; this one answers "which citizen reports were affected", six
    months later, from the complaint's own history.

    ``fallback_taken`` is a plain string carrying a ``DegradationFallback``
    value rather than a ``Literal``. A closed set here would make adding a
    fourth fallback a payload version bump plus an upcaster, for a change that
    invalidates nothing already written — and the projector is total over
    unrecognised values (it records the degradation and leaves the status
    alone), so the open type costs no determinism.
    """

    stage: str
    failure_mode: str
    fallback_taken: str = Field(
        description="A DegradationFallback value: what was done instead of the stage's work"
    )
    #: Attempts made before giving up, so the retry budget that was actually
    #: spent is recoverable from the log rather than only from worker logs that
    #: have long since rotated away.
    attempts: int = Field(ge=1)
    correlation_id: str | None = None


# **Superseded by v2, which is what Phase 12 emits.** The note is a comment and
# not an addition to the docstring below, because the schema fingerprint covers
# `model_json_schema()` and a docstring is its `description`: editing the prose
# of a released model is a shape change, and `schema_lock.json` fails CI for it.
# It caught exactly that here. `SeverityScoredV2` explains what v1 got wrong.
@register_event("severity_scored", version=1, entity_type=EntityType.COMPLAINT)
class SeverityScoredV1(EventPayload):
    """§13.5 rubric evaluation — see the module docstring on the type name.

    ``components`` is the whole point: Phase 12's gate requires a scored
    complaint to reproduce its score from its own logged breakdown, which is
    only possible if every weighted input is recorded next to the total.
    """

    score: float = Field(ge=0.0, le=10.0)
    components: dict[str, float]
    weights: dict[str, float]
    #: Which rubric produced this. Phase 6 makes it a policy document id.
    policy_version: str


#: What produced a score. A label on an event and a metric, so an enum rather
#: than a free string: §12.5 is emphatic that the cluster-density re-score must
#: be described as the rule it is and never blurred into the Investigation Agent
#: claim, and that distinction is only durable if the log carries it.
SEVERITY_SCORING_REASONS: Final = ("initial", "cluster_density", "rescore_requested")

#: §27.2 escalation kinds. An enum rather than a free string because this is
#: a metric label and an alert-routing key: the warning and the breach go to
#: different places, and a typo in one would silently empty a panel.
ESCALATION_KINDS: Final = ("approaching", "breached")


def _severity_scored_v1_to_v2(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Fill the reproduction fields for an event written before Phase 12.

    Every default states that the adjustment *did not happen*, which is the one
    safe reading: v1 was registered in Phase 2 from §9.4 and nothing ever emitted
    it, so there is no historical event whose floor or multiplier is being
    guessed at. ``1.0`` and ``0.0`` are the identity values — a v1 payload
    upcast this way reproduces its own score exactly, which is the property the
    gate checks and would otherwise fail on the oldest events in the log.

    ``missing_components`` becomes empty rather than inferred. A v1 writer did
    not record which measurements were absent, and deriving it from components
    equal to ``missing_component_score`` would be a guess that reads as a fact —
    a genuine measurement of exactly 5.0 is indistinguishable from a default.
    """
    upcast = dict(payload)
    upcast.setdefault("floor_applied", 0.0)
    upcast.setdefault("multiplier_applied", 1.0)
    upcast.setdefault("density_multiplier", 1.0)
    upcast.setdefault("missing_components", [])
    upcast.setdefault("reason", "initial")
    return upcast


@register_event(
    "severity_scored",
    version=2,
    entity_type=EntityType.COMPLAINT,
    upcaster_from_previous=_severity_scored_v1_to_v2,
)
class SeverityScoredV2(EventPayload):
    """§13.5 rubric evaluation, in a shape the score can be reproduced from.

    **Why a version rather than an edit.** v1 was registered in Phase 2 from
    §9.4's description, before anything could produce one, and nothing has ever
    emitted it. Editing it would still be wrong, for the reason
    ``ClassificationScoredV2`` gives: ``schema_lock.json`` exists so that
    "nothing has been written yet" is never the argument, because the next schema
    change will be made by somebody for whom it is not true.

    **What v1 got wrong, and it is not an omission of detail.** Its docstring
    promises that a scored complaint reproduces its score from its own logged
    breakdown — Phase 12's first gate clause. It cannot. ``score_severity``
    computes *weighted sum, then multiplier, then floor, then clamp*, and the
    multiplier and floor come from a per-category override. A v1 payload records
    the sum's inputs and the total, so any complaint in a category with an
    override logs a breakdown whose components do not add up to its score, and
    the only way to check it would be to re-read today's rubric — which is the
    one thing a historical audit cannot rely on. The fields below are not extra
    telemetry; they are the difference between a reproducible score and a number
    with a plausible-looking table beside it.

    The reproduction, stated so a reader can check it by hand and a test can
    assert it::

        total = sum(components[k] * weights[k] for k in weights)
        score = min(max(total * multiplier_applied, floor_applied)
                    * density_multiplier, 10.0)
    """

    score: float = Field(ge=0.0, le=10.0)
    components: dict[str, float]
    weights: dict[str, float]
    #: Which rubric produced this. Phase 6 makes it a policy document id.
    policy_version: str

    #: The per-category override from the rubric, applied to the weighted sum
    #: before the floor. ``1.0`` when no override matched the category lineage.
    multiplier_applied: float = Field(default=1.0, ge=0.0)
    #: The per-category floor, applied *after* the multiplier so it means "never
    #: below this, whatever else happened". ``0.0`` when no override matched.
    floor_applied: float = Field(default=0.0, ge=0.0, le=10.0)
    #: §12.5's cluster-density multiplier, applied last. ``1.0`` on an initial
    #: score and on any complaint whose cluster never crossed the threshold.
    #: **This is a rule, not a judgement** — see ``SEVERITY_SCORING_REASONS``.
    density_multiplier: float = Field(default=1.0, ge=1.0)

    #: Components that had no measurement and therefore took the rubric's
    #: ``missing_component_score``. Recorded because the value alone cannot say
    #: so: a defaulted 5.0 and a measured 5.0 are the same number, and §13.1
    #: owes a citizen the difference between "we looked" and "we could not".
    missing_components: list[str] = Field(default_factory=list)
    #: Why this scoring happened. One of ``SEVERITY_SCORING_REASONS``.
    reason: str = "initial"

    @field_validator("reason")
    @classmethod
    def _reason_is_known(cls, value: str) -> str:
        if value not in SEVERITY_SCORING_REASONS:
            raise ValueError(
                f"severity scoring reason {value!r} is not one of "
                f"{', '.join(SEVERITY_SCORING_REASONS)}. This value is a metric label "
                f"and the §12.5 honesty distinction, so an unrecognised one is either "
                f"a typo that empties a panel or a new scoring path nobody declared"
            )
        return value

    @model_validator(mode="after")
    def _component_keys_match_weight_keys(self) -> SeverityScoredV2:
        """A component without a weight, or a weight without a component, makes
        the reproduction above ambiguous — and the gate asserts that formula."""
        if set(self.components) != set(self.weights):
            missing = sorted(set(self.weights) - set(self.components))
            extra = sorted(set(self.components) - set(self.weights))
            raise ValueError(
                f"components and weights describe different component sets "
                f"(no component for: {missing or 'none'}; no weight for: "
                f"{extra or 'none'}). The logged breakdown would not reproduce the "
                f"score, which is Phase 12's first gate clause"
            )
        return self

    @model_validator(mode="after")
    def _missing_components_are_components(self) -> SeverityScoredV2:
        unknown = sorted(set(self.missing_components) - set(self.components))
        if unknown:
            raise ValueError(
                f"missing_components names {', '.join(unknown)}, which the rubric "
                f"does not have. A breakdown that reports an absent measurement for a "
                f"component nobody scored describes a different rubric"
            )
        return self


# ---------------------------------------------------------------------------
# Trust spine (Phase 8) — still the complaint's own chain
# ---------------------------------------------------------------------------
#
# **Why these are not in §9.4, and are registered anyway.** The blueprint's
# catalog names ``exif_check_completed`` and ``safety_trigger_fired`` — the two
# §11 outcomes it anticipated — and stops there. §11.1's perceptual hashing,
# §11.3's coordinated-abuse detection, §11.4's review queue and §22.1's face
# blur are all stated obligations with no event to record them, which would make
# each one a state change the log does not explain. The blueprint is a floor
# (see the tenant-chain note below); ``check_event_catalog.py`` requires every
# §9.4 row to be registered or deferred and does not forbid types §9.4 omitted.
#
# **Why they live on the complaint's chain rather than a chain of their own.**
# Every one of them is a fact *about this report*: the photograph attached to it
# was redacted, this report looks like an earlier one, this report was queued
# and a human decided. The question they exist to answer is "what happened to my
# complaint", and the answer has to be readable in order from one place.


@register_event("media_redacted", version=1, entity_type=EntityType.COMPLAINT)
class MediaRedactedV1(EventPayload):
    """§22.1 face blur, recorded as the thing that makes the claim auditable.

    **``faces_detected`` and ``faces_blurred`` are separate fields and both are
    required.** They are equal on every successful redaction, which is exactly
    why the schema keeps them apart: a future change that blurs only the largest
    face, or that drops a box for being too small, shows up here as a divergence
    rather than as an unchanged "we blurred it" boolean. §22.1 is a promise
    about *every* face, and a single flag cannot express failing it.

    ``detector_id`` carries the model and its version. "Faces were blurred" with
    no record of what did the blurring is not evidence — it is the same claim
    the pre-Phase-8 code could have made by doing nothing.

    ``exif_stripped`` is here rather than assumed because the redacted copy is
    the one the review queue and every later phase serve, and a served image
    still carrying its capture GPS would re-leak the location §22.1 coarsens.
    """

    #: SHA-256 of the uploaded bytes. Identifies which artefact this is about
    #: without the payload carrying a path, which would tie the log to a storage
    #: layout that will change.
    source_sha256: str = Field(min_length=64, max_length=64)
    #: SHA-256 of the redacted bytes — a different value, always, when a face
    #: was blurred, and the handle a dispute uses to prove which image was shown.
    redacted_sha256: str = Field(min_length=64, max_length=64)
    media_kind: str = Field(description="'image' | 'audio'")
    content_type: str
    faces_detected: int = Field(ge=0)
    faces_blurred: int = Field(ge=0)
    detector_id: str
    exif_stripped: bool

    @model_validator(mode="after")
    def _blurred_cannot_exceed_detected(self) -> MediaRedactedV1:
        if self.faces_blurred > self.faces_detected:
            raise ValueError(
                f"faces_blurred ({self.faces_blurred}) exceeds faces_detected "
                f"({self.faces_detected}); the redaction reported blurring regions "
                f"the detector never found, which means the two numbers came from "
                f"different runs and neither can be trusted"
            )
        return self


@register_event("perceptual_duplicate_detected", version=1, entity_type=EntityType.COMPLAINT)
class PerceptualDuplicateDetectedV1(EventPayload):
    """§11.1 perceptual hashing found this photograph before.

    **Not a dedup event, and the distinction is the whole reason this is a
    separate type.** §14's ``cluster_match_found`` says *two citizens reported
    the same problem*, which is the system working. This says *the same image
    file was submitted twice*, which is a fraud signal: a screenshot, a re-used
    photograph, a report padded to inflate a ward's numbers. Merging the two
    would make a successful dedup indistinguishable from an attempted fraud.

    ``hamming_distance`` and ``threshold`` are both recorded so a disputed flag
    can be re-argued against the number that produced it rather than against
    whatever the threshold has since become.
    """

    matched_complaint_id: uuid.UUID
    matched_media_sha256: str = Field(min_length=64, max_length=64)
    hamming_distance: int = Field(ge=0, le=64)
    threshold: int = Field(ge=0, le=64)
    #: Hours between the two captures. A re-upload minutes apart and one a year
    #: apart are different claims, and the window is policy that will change.
    age_hours: float = Field(ge=0.0)
    trust_delta: float
    policy_version: str


@register_event("abuse_pattern_flagged", version=1, entity_type=EntityType.COMPLAINT)
class AbusePatternFlaggedV1(EventPayload):
    """§11.3 coordinated abuse. **Flags, never blocks** — and says so in its shape.

    There is no ``blocked`` field and no ``action_taken`` field, because §11.3 is
    explicit that detection routes to human review rather than auto-rejecting.
    A schema with a slot for an enforcement action is a schema that invites one,
    and the first false positive would suppress a real citizen's report about a
    real hazard on the strength of a device fingerprint.

    ``evidence`` is a free-shaped map for the same reason
    ``pipeline_stage_degraded.fallback_taken`` is an open string: the detectors
    are the part of this phase most likely to gain a signal, and a closed schema
    would make each new one a payload version bump plus an upcaster for a change
    that invalidates nothing already written. What is *not* open is the field
    list around it — the pattern, the window, and the count are the three things
    every detector must be able to state.
    """

    #: An ``AbusePattern`` value: which detector fired.
    pattern: str
    #: How many submissions the detector saw inside the window.
    observation_count: int = Field(ge=1)
    window_hours: float = Field(gt=0.0)
    trust_delta: float
    policy_version: str
    evidence: dict[str, Any] = Field(default_factory=dict)


@register_event("review_queued", version=1, entity_type=EntityType.COMPLAINT)
class ReviewQueuedV1(EventPayload):
    """§11.4: a flag reached its destination. "No flag is ever a dead end."

    ``evidence_hash`` rather than the bundle itself. The bundle contains the
    photograph reference, the EXIF distance, and similarity scores — it is
    exactly the material §22 requires to expire on a retention clock, and an
    append-only log is the one place a value cannot be expired from. The hash
    pins *which* bundle a reviewer saw without making the log the place it
    lives, and it is what ``review_decided`` matches against so a label can
    never be attributed to evidence that did not produce it.
    """

    review_item_id: uuid.UUID
    #: A ``ReviewReason`` value.
    reason: str
    priority: int = Field(ge=0)
    #: Rising on a repeat rather than a second event, so the log shows one
    #: escalating item instead of a queue of identical ones.
    occurrences: int = Field(ge=1)
    trust_score: float
    evidence_hash: str = Field(min_length=64, max_length=64)


@register_event("review_decided", version=1, entity_type=EntityType.COMPLAINT)
class ReviewDecidedV1(EventPayload):
    """A human decided, and the decision becomes a Phase 11 label.

    Architectural principle 4 — *every human decision is training data* — is
    only true if the decision and the inputs it was made against are recorded
    together. ``evidence_hash`` is repeated from ``review_queued`` deliberately:
    matching them is what proves the label belongs to that example, and a label
    whose inputs cannot be identified is noise with a confident tone.

    ``decided_by`` is optional and ``decided_by_label`` is not. Until Phase 13
    gives operators identities, the control-plane token is a shared secret, and
    recording a shared secret's use as a named person would be a worse record
    than recording none — so the label says what is actually known.
    """

    review_item_id: uuid.UUID
    reason: str
    #: ``approve`` | ``reject`` | ``escalate`` — §11.4's three actions.
    decision: str
    #: Required. A decision with no stated reason answers "what" and refuses to
    #: answer "why", which is the objection ``admin_action.justification`` closes.
    rationale: str = Field(min_length=1)
    decided_by: uuid.UUID | None = None
    decided_by_label: str
    evidence_hash: str = Field(min_length=64, max_length=64)


@register_event("category_judged", version=1, entity_type=EntityType.COMPLAINT)
class CategoryJudgedV1(EventPayload):
    """A person said which category this report belongs to. Phase 11's category label.

    It is an answer, not an instruction: the report keeps the category it was
    processed under, because its severity, deadline and department all follow
    from that one (ADR-0094). Recorded whether or not the person agrees with the
    classifier, and may be recorded again; the latest answer is the label.
    """

    #: A tenant taxonomy node key, as in ``classification_scored``.
    category: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    decided_by: uuid.UUID | None = None
    decided_by_label: str


@register_event("complaint_clustered", version=1, entity_type=EntityType.COMPLAINT)
class ComplaintClusteredV1(EventPayload):
    """Which incident this report belongs to, on the report's own chain.

    **Why this exists alongside ``cluster_match_found``, which records the same
    merge.** The two are on different chains and neither can be read from the
    other. §9.1's rule is that an entity's current state derives from its own
    event log, and a complaint whose ``cluster_id`` could only be learned by
    replaying every cluster in the tenant would break that rule in the most
    expensive possible direction — the projector for one complaint would have to
    scan an unbounded number of unrelated chains. So the cluster chain records
    *what happened to the incident* and the complaint chain records *what
    happened to the report*, and the dedup stage appends both in one
    transaction.

    ``outcome`` is carried because a cluster of one is produced by three quite
    different situations — nothing nearby, something nearby that scored too low,
    and something nearby that scored high enough to be ambiguous — and a reader
    who cannot tell them apart will read the third as the first. It is also the
    field that makes §14.1's middle band observable: an ``investigate`` rate of
    zero means the ambiguous band has collapsed and dedup has quietly become
    binary, which is the failure ``DedupBand`` validates against at authoring
    time and this makes visible at run time.
    """

    cluster_id: uuid.UUID
    #: ``merge``, ``investigate`` or ``distinct``.
    outcome: str
    #: Absent when the report was the first thing in its neighbourhood, so there
    #: was nothing to be confident about.
    combined_confidence: Confidence | None = None
    #: The Phase 6 policy version whose bands decided. Stamped here as well as
    #: on the cluster event so the report's own chain is self-contained.
    policy_version: str


@register_event("complaint_closure_recorded", version=1, entity_type=EntityType.COMPLAINT)
class ComplaintClosureRecordedV1(EventPayload):
    """§21.2's closure, on the *report's* chain — Phase 15.

    **Why this exists alongside the four work-order closure events**, which is
    the same question ``complaint_clustered`` answers and the same answer:
    §9.1's rule is that an entity's current state derives from its own event
    log. A complaint whose status could only be learned by replaying a work
    order would need its projector to read another entity's chain, and a cluster
    of forty reports would make forty projections depend on one. So the work
    order's chain records *what happened to the job* — the SSIM comparison, the
    question, the answer — and each complaint's chain records *what happened to
    the report*, appended in the same transaction.

    **``outcome`` is a closure outcome, not a status**, and the projector maps
    it. The distinction matters because two outcomes land on the same status: a
    citizen confirmation and an unanswered window both close the report, and
    §44 requires them to stay distinguishable. A payload that carried
    ``status: "closed"`` would have thrown that away before the projector saw
    it, and no later reader could recover it from this chain.

    **``auto_confirmed`` is mandatory on the two outcomes that can carry it and
    absent on the others**, rather than defaulting to ``false``: a default would
    make "the department closed this by hand" indistinguishable from "a citizen
    confirmed it", which is the §3.1 conflation the whole loop exists to break.
    """

    work_order_id: uuid.UUID
    #: One of ``verified``, ``confirmed``, ``disputed``, ``reopened`` — see
    #: ``ClosureOutcome`` for the three that are also confirmation outcomes.
    #: ``verified`` is the one that is not: it is the moment the photographs
    #: passed and the citizen was asked, which is when the report becomes
    #: ``resolved`` and *not* yet ``closed``.
    outcome: str
    #: Set on ``confirmed`` only, where it is §44's whole point. ``None``
    #: elsewhere, which the validator enforces so the field cannot be read as a
    #: silent ``false`` on an outcome that never had a citizen in it.
    auto_confirmed: bool | None = None
    #: The structural-similarity score that admitted the closure, carried so the
    #: citizen's own chain can answer *"what made you say this was fixed"*
    #: without reading the work order. ``None`` on ``reopened``.
    ssim_score: float | None = Field(default=None, ge=-1.0, le=1.0)

    @field_validator("outcome")
    @classmethod
    def _outcome_is_known(cls, value: str) -> str:
        if value not in COMPLAINT_CLOSURE_OUTCOMES:
            raise ValueError(
                f"closure outcome {value!r} is not one of "
                f"{', '.join(sorted(COMPLAINT_CLOSURE_OUTCOMES))}. The projector maps "
                f"each one to a complaint status; an unlisted value would project no "
                f"status at all and leave the report frozen at whatever it last was."
            )
        return value

    @model_validator(mode="after")
    def _auto_confirmed_only_where_it_means_something(self) -> ComplaintClosureRecordedV1:
        if self.outcome == "confirmed" and self.auto_confirmed is None:
            raise ValueError(
                "a 'confirmed' closure must say whether a citizen confirmed it or the "
                "window expired. §44 requires the two to stay distinguishable in the "
                "API, the UI and the contractor's rating, and this chain is where a "
                "citizen reads it."
            )
        if self.outcome != "confirmed" and self.auto_confirmed is not None:
            raise ValueError(
                f"auto_confirmed is set on a {self.outcome!r} closure, where there was "
                f"no citizen to confirm. Carrying it would make 'false' mean two "
                f"different things on one field."
            )
        return self


# ---------------------------------------------------------------------------
# Cluster chain
# ---------------------------------------------------------------------------


@register_event("cluster_created", version=1, entity_type=EntityType.COMPLAINT_CLUSTER)
class ClusterCreatedV1(EventPayload):
    """No match found — this report is a new incident."""

    seed_complaint_id: uuid.UUID
    latitude: Latitude
    longitude: Longitude


@register_event("cluster_match_found", version=1, entity_type=EntityType.COMPLAINT_CLUSTER)
class ClusterMatchFoundV1(EventPayload):
    """§14 dedup merged a report into an existing incident.

    Records both stage scores and the band that decided, so a disputed merge can
    be re-argued from the event rather than from a screenshot — and so Phase 7
    can backtest a threshold change against what the old thresholds actually did.
    """

    complaint_id: uuid.UUID
    geo_distance_meters: float = Field(ge=0.0)
    image_similarity: Confidence | None = None
    text_similarity: Confidence | None = None
    combined_confidence: Confidence
    #: The Phase 6 policy version whose bands produced this decision.
    policy_version: str
    report_count_after: int = Field(ge=1)


@register_event("cluster_merge_reverted", version=1, entity_type=EntityType.COMPLAINT_CLUSTER)
class ClusterMergeRevertedV1(EventPayload):
    """§14.3 merge reversibility, as a compensating event.

    An incorrect merge suppresses a real citizen report, so undoing one must be
    possible — and it is done by appending this, never by deleting the merge.
    History records that the system was wrong and then corrected itself; editing
    the log would record only that it was always right.
    """

    complaint_id: uuid.UUID
    reverted_by: uuid.UUID | None = None
    reason: str


@register_event("cluster_severity_recorded", version=1, entity_type=EntityType.COMPLAINT_CLUSTER)
class ClusterSeverityRecordedV1(EventPayload):
    """One member report's score, on the *incident's* chain (ADR-0093).

    **Why this exists alongside ``severity_scored``**, which records the same
    number on the report's chain: an entity's current state derives from its own
    log (§9.1), and work is opened against the incident. Without this event the
    incident's severity could only be learned by reading other entities' chains,
    so nothing set it and every job read as unscored.

    **It carries the report's score, not the incident's.** How several scores
    combine is the projector's rule, and a reverted merge has to be able to take
    one report's score away again. A payload holding only the combined figure
    would leave nothing to recompute it from.
    """

    complaint_id: uuid.UUID
    score: float = Field(ge=0.0, le=10.0)
    #: The rubric version that produced ``score``, copied from the report.
    policy_version: str


# ---------------------------------------------------------------------------
# Work order chain
# ---------------------------------------------------------------------------

#: An exact money amount, carried as a **string**. The same choice
#: ``SlaAssignedV1.adjustments`` makes for its multipliers, and for the same
#: reason: a JSON number is a double, the columns these land in are ``NUMERIC``,
#: and §17.2's deviation detector compares a budgeted line against a rate card.
#: In binary floating point that comparison manufactures discrepancies of its
#: own, which are then raised against a contractor who did nothing wrong.
#:
#: Up to 14 integer digits and 4 decimal places — the widest shape
#: ``RateCardItem.rate`` and ``db.models.work_order.MONEY`` between them need.
MoneyString = Annotated[str, Field(pattern=r"^-?\d{1,14}(\.\d{1,4})?$")]


class BudgetLine(EventPayload):
    """One priced line of a budget or a spend record.

    ``rate`` is the rate from the card, not a price the client sent:
    ``workflow.budget`` resolves every line against the effective document and
    multiplies there. The field is in the payload so the arithmetic is
    reproducible from the log alone, which is what makes a variance defensible
    to the firm it is raised against.
    """

    item_code: str = Field(min_length=1, max_length=63)
    display_name: str = Field(min_length=1, max_length=200)
    unit: str = Field(min_length=1, max_length=32)
    quantity: MoneyString
    rate: MoneyString
    amount: MoneyString
    tolerance_fraction: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _amount_is_rate_times_quantity(self) -> BudgetLine:
        """Exact, in ``Decimal``, rounded to paise.

        A line whose amount does not follow from its own rate and quantity is
        either a client that priced its own work or a rounding bug, and the
        difference matters too much to leave unchecked in an append-only record.
        """
        expected = (Decimal(self.rate) * Decimal(self.quantity)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if Decimal(self.amount) != expected:
            raise ValueError(
                f"amount {self.amount} is not rate {self.rate} x quantity "
                f"{self.quantity} = {expected}"
            )
        return self


@register_event("work_order_created", version=1, entity_type=EntityType.WORK_ORDER)
class WorkOrderCreatedV1(EventPayload):
    cluster_id: uuid.UUID
    department_id: uuid.UUID | None = None
    #: Which routing rule fired, so silent misrouting is diagnosable.
    routing_rule_id: str | None = None
    policy_version: str | None = None


# The two §27.2 SLA types. Neither is in §9.4's catalog, and both are registered
# rather than deferred for the reason the Phase 8 note above gives: the blueprint
# is a floor, `check_event_catalog.py` requires every §9.4 row to be covered and
# does not forbid types §9.4 omitted, and a deadline with no event to establish it
# is a state change the log does not explain.
#
# **Why `sla_assigned` is its own event rather than fields on
# `work_order_created`.** A deadline can legitimately move: a retuned matrix, a
# redrawn calendar, a reassignment to a department that works different hours. An
# event of its own means each of those appends a new fact and the history shows
# the deadline moving and why. Folding the fields into the creation event would
# make a moved deadline an *edit* of a past event, which the chain forbids
# outright — so the shape that looks simpler is the one that cannot express the
# domain.


@register_event("sla_assigned", version=1, entity_type=EntityType.WORK_ORDER)
class SlaAssignedV1(EventPayload):
    """§27.2's clock, started — with the calendar walk that produced it.

    §6.1's rule is *prove, don't log*: a department told "this was due on
    Tuesday" can ask why, and the answer has to be reconstructible without
    re-running the walk against a calendar that may since have changed. So this
    carries the budget, the calendar it was spent against, and every seasonal
    span that stretched it — not just the resulting instants.
    """

    #: Both §27.2 budgets. The response deadline is time to acknowledge, the
    #: resolution deadline time to finish; ``SlaEntry`` has always had both.
    response_deadline: datetime
    resolution_deadline: datetime
    #: When §27.2's early warning is due — ``escalate_at_fraction`` of the
    #: working-time budget, as an instant, because the fraction is not
    #: proportional in wall time once a weekend or a holiday is in the way.
    escalate_at: datetime
    #: When the clock started. The incident's *first* report rather than the
    #: moment the job opened: a citizen's SLA runs from when they told the city,
    #: and charging the pipeline's own latency to the department would be both
    #: unfair and an incentive to route slowly.
    started_at: datetime

    #: The working-hour budgets, as approved.
    response_hours: float = Field(gt=0.0)
    resolution_hours: float = Field(gt=0.0)
    escalate_at_fraction: float = Field(gt=0.0, lt=1.0)

    #: Which SLA matrix revision decided, and which calendar it was spent
    #: against. ``None`` for the calendar means the tenant default was used.
    policy_version: str
    calendar_code: str | None = None
    #: The tier the severity resolved to, or ``None`` when the complaint was
    #: never scored. Recorded because the matrix row is chosen by it.
    severity_tier: str | None = None

    #: Seasonal spans (§13.4) that stretched the budget: label → multiplier, the
    #: multiplier as a decimal *string* so an exact ``NUMERIC(6,3)`` survives the
    #: round trip. A float would make "1.5x during monsoon" reproduce as
    #: 1.4999999999999998 in an audit.
    adjustments: dict[str, str] = Field(default_factory=dict)
    #: ``initial`` on the first assignment, ``recomputed`` when a later one
    #: supersedes it.
    reason: str = "initial"

    @model_validator(mode="after")
    def _resolution_is_not_before_response(self) -> SlaAssignedV1:
        if self.resolution_deadline < self.response_deadline:
            raise ValueError(
                f"resolution_deadline ({self.resolution_deadline.isoformat()}) is before "
                f"response_deadline ({self.response_deadline.isoformat()}); the deadline "
                f"to finish the work would fall before the deadline to acknowledge it. "
                f"SlaEntry validates the same thing on the budgets, so reaching this "
                f"means the calendar walk, not the document, produced the inversion"
            )
        return self

    @model_validator(mode="after")
    def _warning_precedes_the_deadline(self) -> SlaAssignedV1:
        if self.escalate_at > self.resolution_deadline:
            raise ValueError(
                f"escalate_at ({self.escalate_at.isoformat()}) is after "
                f"resolution_deadline ({self.resolution_deadline.isoformat()}); an early "
                f"warning that fires after the deadline is a notification about a breach "
                f"that already happened, which is what escalate_at_fraction < 1.0 exists "
                f"to prevent"
            )
        return self


@register_event("sla_escalated", version=1, entity_type=EntityType.WORK_ORDER)
class SlaEscalatedV1(EventPayload):
    """§27.2's escalation, fired by the sweeper.

    ``kind`` separates the warning from the breach, and they are genuinely
    different events to be woken by: one says there is still time, the other says
    there is not. Collapsing them into a single "escalated" flag would make the
    only question an on-call actually has — *am I late or nearly late* —
    unanswerable from the log.
    """

    #: ``approaching`` (the ``escalate_at_fraction`` warning) or ``breached``.
    kind: str
    #: The resolution deadline this is about, carried so the event stands alone.
    deadline: datetime
    #: When the sweep observed it. Not the same as the event's ``occurred_at``
    #: when a sweep runs behind: the gap between this and ``deadline`` is the
    #: measurement the §27.2 gate clause is about.
    observed_at: datetime
    policy_version: str | None = None

    @field_validator("kind")
    @classmethod
    def _kind_is_known(cls, value: str) -> str:
        if value not in ESCALATION_KINDS:
            raise ValueError(
                f"escalation kind {value!r} is not one of {', '.join(ESCALATION_KINDS)}. "
                f"This value is a metric label and an alert-routing key, so an "
                f"unrecognised one is either a typo that empties a panel or a new "
                f"escalation path nobody declared"
            )
        return value


@register_event("work_order_assigned", version=1, entity_type=EntityType.WORK_ORDER)
class WorkOrderAssignedV1(EventPayload):
    """§15.3. Records the ranking inputs, which is what makes §17's favouritism
    detection possible: an assignment with no recorded reason cannot be audited.

    **Superseded by v2, and kept because the registry requires it.** Reads
    upcast through ``_assignment_v1_to_v2``; nothing writes this version any
    more. See v2 for what changed and why it needed a version rather than an
    edit.
    """

    assignee_type: str = Field(description="'staff' | 'contractor'")
    assignee_id: uuid.UUID
    sla_deadline: str
    sla_policy_version: str | None = None
    selection_rank: int | None = Field(default=None, ge=1)


def _assignment_v1_to_v2(payload: Mapping[str, Any]) -> dict[str, Any]:
    """v1 → v2. A pass-through, and the reason is the interesting part.

    v2 only *widens* ``sla_deadline`` from required to nullable, so every v1
    payload is already a valid v2 payload — the upcaster copies. It exists
    because the registry requires one for every version above 1, which is the
    right rule even when a particular step is an identity: an upcaster that may
    be omitted "when it is obvious" is an upcaster somebody omits when it is
    not.
    """
    return dict(payload)


@register_event(
    "work_order_assigned",
    version=2,
    entity_type=EntityType.WORK_ORDER,
    upcaster_from_previous=_assignment_v1_to_v2,
)
class WorkOrderAssignedV2(EventPayload):
    """§15.3, with a deadline that is allowed not to exist.

    **Why this needed a version bump rather than a one-character edit.** v1
    declared ``sla_deadline`` required, which was written in Phase 12 before
    anything had ever assigned a work order. Phase 14 met the case the
    requirement forbids: a tenant whose SLA matrix was archived, or an incident
    the scorer never reached, has a work order with a null deadline — and the
    only ways to satisfy a required field there are to refuse the assignment
    (dispatch blocked by a missing policy document) or to write a sentinel (a
    deadline in the log that nobody set). Both are worse than admitting the
    field is optional.

    The shape change is handled the way ``schema_lock.json`` exists to force:
    a new version with an upcaster, not an edit to a released model. That no v1
    event has ever been written in production is not a reason to skip the
    mechanism — it is the cheapest possible occasion to prove it works.
    """

    assignee_type: str = Field(description="'staff' | 'contractor'")
    assignee_id: uuid.UUID
    #: ``None`` when the incident has no deadline. See the class docstring.
    sla_deadline: str | None = None
    sla_policy_version: str | None = None
    selection_rank: int | None = Field(default=None, ge=1)


@register_event("work_order_transitioned", version=1, entity_type=EntityType.WORK_ORDER)
class WorkOrderTransitionedV1(EventPayload):
    """Phase 14. One move through the §9.2 work-order state machine.

    **One event type for every transition, with the action as data.** The
    alternative — ``work_order_started``, ``work_order_returned``,
    ``work_order_closed_by_officer`` — would be seven registered schemas, seven
    projectors and seven §E27 rows carrying the same three fields.
    ``workflow.transitions`` holds the full argument.

    **The triple is validated against the state machine itself**, not merely
    against the status vocabulary. An event claiming ``in_progress → closed``
    under the ``close`` action would be a legal-looking payload describing a
    move no code path can make, and the log is the one place such a thing must
    not be storable: a projector would apply it and the row would then disagree
    with every rule the product enforces.
    """

    from_status: str
    to_status: str
    action: str
    #: Required for the transitions ``workflow.transitions.ACTIONS_REQUIRING_REASON``
    #: names, and optional here. The *document* cannot know which action it is
    #: carrying until it is validated, and duplicating that table into this
    #: schema would be two places to change — so the service enforces the
    #: requirement and this enforces the shape.
    reason: str | None = None
    actor_id: uuid.UUID | None = None
    #: Who acted, as text, for the case the actor id cannot cover: the
    #: deprecated control-plane token (ADR-0066) is "somebody with the
    #: deployment secret", and ``Authorized.actor_label`` says so rather than
    #: inventing a user.
    actor_label: str = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def _is_a_legal_transition(self) -> WorkOrderTransitionedV1:
        from nemesis.domain.lifecycle import WORK_ORDER_TRANSITIONS, WorkOrderAction

        try:
            action = WorkOrderAction(self.action)
        except ValueError:
            raise ValueError(
                f"action {self.action!r} is not a work order action. The vocabulary is "
                f"{', '.join(sorted(member.value for member in WorkOrderAction))}"
            ) from None
        legal_from, produces = WORK_ORDER_TRANSITIONS[action]
        if self.from_status not in legal_from:
            raise ValueError(
                f"{self.action!r} cannot be taken from {self.from_status!r}; it is legal "
                f"from {', '.join(sorted(legal_from))}"
            )
        if self.to_status != produces:
            raise ValueError(
                f"{self.action!r} produces {produces!r}, not {self.to_status!r}. A payload "
                f"that named a different outcome would be applied by the projector, and "
                f"the row would then disagree with the state machine"
            )
        return self


@register_event("budget_allocated", version=1, entity_type=EntityType.WORK_ORDER)
class BudgetAllocatedV1(EventPayload):
    """Phase 14, §15.4. What the job was costed at, against which rate card.

    **Money is carried as decimal strings**, like ``SlaAssignedV1.adjustments``
    and for the same reason: the columns are ``NUMERIC``, §17.2's deviation
    detector compares a line against a card, and a float round trip would
    manufacture sub-rupee discrepancies that get raised against a contractor who
    did nothing wrong.

    ``rate_card_version`` is the stamp of the document that priced it. A budget
    is only auditable against the prices that were live when it was entered, and
    a card is effective-dated — so the stamp is not metadata, it is half the
    record.
    """

    currency: str = Field(pattern=r"^[A-Z]{3}$")
    rate_card_version: str
    lines: list[BudgetLine] = Field(min_length=1, max_length=200)
    total: MoneyString
    funding_source: str | None = None
    fiscal_year: str | None = None
    actor_id: uuid.UUID | None = None
    actor_label: str = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def _total_is_the_sum_of_the_lines(self) -> BudgetAllocatedV1:
        """The total must reproduce from the lines, exactly.

        §6.1's *prove, don't log* applied to arithmetic: a total that does not
        equal its own lines is a number somebody can neither check nor defend,
        and the event is the permanent record. Computed in ``Decimal`` so the
        check is exact — doing it in ``float`` would reject correct totals.
        """
        summed = sum((Decimal(line.amount) for line in self.lines), Decimal(0))
        if summed != Decimal(self.total):
            raise ValueError(
                f"total {self.total} is not the sum of the lines ({summed}). An allocation "
                f"whose total does not reproduce from its own lines cannot be audited "
                f"against an invoice"
            )
        return self


@register_event("budget_spent", version=1, entity_type=EntityType.WORK_ORDER)
class BudgetSpentV1(EventPayload):
    """Phase 14, §17.2. What was actually spent, and how far from the budget.

    ``within_tolerance`` is recorded rather than recomputed on read, because the
    tolerance is a property of the *rate card revision that applied* and a later
    card can legitimately loosen it. A dashboard that recomputed the flag from
    today's card would silently re-litigate last year's variances.

    No finding is made here. Phase 17 owns ``anomaly_flagged`` and, with it, the
    appeal path §6.5 requires to ship alongside any accusation.
    """

    currency: str = Field(pattern=r"^[A-Z]{3}$")
    rate_card_version: str
    lines: list[BudgetLine] = Field(min_length=1, max_length=200)
    total: MoneyString
    #: ``None`` when nothing was budgeted — a different statement from "deviated
    #: by zero", and one a reader must not be able to confuse with it.
    budgeted_total: MoneyString | None = None
    deviation_fraction: float | None = None
    within_tolerance: bool
    invoice_ref: str | None = Field(default=None, max_length=128)
    actor_id: uuid.UUID | None = None
    actor_label: str = Field(min_length=1, max_length=256)


@register_event("milestone_evidence_uploaded", version=1, entity_type=EntityType.WORK_ORDER)
class MilestoneEvidenceUploadedV1(EventPayload):
    """Phase 14, §15.5. Evidence attached to a milestone stage.

    ``media_sha256`` is the **redacted** artefact's content address, never the
    quarantine one: the quarantine address is a working handle to an unblurred
    image, and §22.1's fail-closed rule means it must not travel through an API,
    let alone into a record that lives forever.
    """

    stage: str
    #: SHA-256 of the redacted artefact, lowercase hex. ``None`` when the
    #: evidence is a note — a supervisor recording that the site was
    #: inaccessible has evidence worth keeping and no photograph.
    media_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    note: str | None = None
    actor_id: uuid.UUID | None = None
    actor_label: str = Field(min_length=1, max_length=256)

    @field_validator("stage")
    @classmethod
    def _stage_is_known(cls, value: str) -> str:
        from nemesis.domain.lifecycle import MilestoneStage

        known = {member.value for member in MilestoneStage}
        if value not in known:
            raise ValueError(
                f"milestone stage {value!r} is not one of {', '.join(sorted(known))}. The "
                f"stage set should be tenant workflow data and is not yet (see "
                f"workflow.milestones); accepting an arbitrary string would make it look "
                f"as though it already were"
            )
        return value


@register_event("fund_release_simulated", version=1, entity_type=EntityType.WORK_ORDER)
class FundReleaseSimulatedV1(EventPayload):
    """Phase 14, §15.5 / §44. A release decision that **moves no money**.

    **The honesty label is the event type's name.** There is no
    ``funds_released`` in this registry and there is no code path that could
    write one. A boolean ``simulated: true`` on an event called
    ``funds_released`` would be one careless projector — or one careless
    dashboard query — away from a log that appears to say a city paid somebody.
    §44 requires the distinction to survive into the data model, the API and the
    UI, and the vocabulary is the one place it cannot be dropped.
    """

    #: What would have been released, from the actual cost if one is recorded
    #: and the budget otherwise. ``None`` when the job was never costed.
    amount: MoneyString | None = None
    justification: str = Field(min_length=1, max_length=2000)
    actor_id: uuid.UUID | None = None
    actor_label: str = Field(min_length=1, max_length=256)


@register_event("ssim_verification_completed", version=1, entity_type=EntityType.WORK_ORDER)
class SsimVerificationCompletedV1(EventPayload):
    """§21.2 before/after structural comparison.

    ``perceptual_hash_matched`` is the §15 guard against submitting the "before"
    photo as the "after". It is a separate field from the SSIM score because a
    resubmitted identical photo scores a *perfect* similarity — the check that
    catches fraud and the check that confirms repair would otherwise be the same
    number pointing in opposite directions.

    **Superseded by v2, and kept because the registry requires it.** Reads
    upcast through ``_ssim_v1_to_v2``; nothing writes this version any more.
    """

    ssim_score: float = Field(ge=-1.0, le=1.0)
    threshold: float
    passed: bool
    perceptual_hash_matched: bool = False


def _ssim_v1_to_v2(payload: Mapping[str, Any]) -> dict[str, Any]:
    """v1 → v2: the three measurements v1 asserted a conclusion without.

    **The three new fields are deliberately left absent rather than
    reconstructed.** The distance, the media addresses and the floor cannot be
    derived from a v1 payload: the hash distance was computed and thrown away,
    and the two photographs are identified only by the work order's
    ``before_photo_url`` at the time, which has since been overwritten by any
    later submission. Filling them with zeros or with today's policy floor would
    produce a v2 event that *looks* measured and is invented — and the first
    use of this field is Phase 17's fraud surface, which must never be built on
    a reconstruction it cannot tell apart from an observation.

    So a historic verification replays with ``perceptual_hash_distance = None``,
    and every reader has to handle that. The projector does; the API renders it
    as a null rather than a zero.
    """
    return dict(payload)


@register_event(
    "ssim_verification_completed",
    version=2,
    entity_type=EntityType.WORK_ORDER,
    upcaster_from_previous=_ssim_v1_to_v2,
)
class SsimVerificationCompletedV2(EventPayload):
    """§21.2's comparison, with the evidence behind the verdict — Phase 15.

    **Why a version bump and not three added optional fields.** v1 was
    registered in Phase 2 and its fingerprint is in ``schema_lock.json``; the
    lock exists precisely so that "it is only an optional field, nothing
    breaks" is not a decision one person makes in one commit. ADR-0072 argued
    this for ``work_order_assigned`` and the argument is unchanged.

    **What v1 could not answer.** It recorded ``perceptual_hash_matched`` as a
    boolean, which is a *conclusion* with no measurement beside it and no
    record of the floor it was judged against. Three questions a dispute asks
    were therefore unanswerable from the log: how close were the two
    photographs, which two photographs were they, and what did the policy
    require at the time. A closure that a contractor contests under §6.5 is
    exactly where a bare boolean fails, and Phase 17's appeal path is the reader.

    ``before_media_sha256`` and ``after_media_sha256`` are the **redacted**
    artefacts' content addresses, never the quarantine ones — the same rule
    ``milestone_evidence_uploaded`` states, for the same §22.1 reason: a
    quarantine address is a working handle to an unblurred photograph of a
    street, and this record outlives the retention clock that purges it.

    **``ssim_score`` means something narrower than its name suggests, in v1 as
    well as v2.** It is the *lowest-scoring region* of a 4x4 grid, not the
    frame's mean — because a patched pothole covers a few per cent of a street
    photograph and a frame mean dilutes it to within noise of an unrepaired
    road. ``closure.imaging`` has the measurement that forced that choice. v2
    carries ``ssim_frame_mean`` beside it so the pair of numbers distinguishes
    "one patch of road was repaired" from "this is a photograph of somewhere
    else", which the single number cannot.
    """

    #: The lowest-scoring region's mean SSIM. See the class docstring: not the
    #: frame mean, and the difference is the whole reason the check works.
    ssim_score: float = Field(ge=-1.0, le=1.0)
    threshold: float
    passed: bool
    perceptual_hash_matched: bool = False

    #: Mean SSIM across the frame's comparable windows, for context. ``None`` on
    #: an upcast v1 event, where it was never computed.
    ssim_frame_mean: float | None = Field(default=None, ge=-1.0, le=1.0)
    #: Regions that had enough non-flat windows to score, out of sixteen. A low
    #: count means most of the frame was featureless in both photographs, which
    #: is what a verdict on a pair of pictures of a blank wall looks like.
    comparison_regions: int | None = Field(default=None, ge=0, le=64)

    #: dHash Hamming distance between the pair, 0-64. ``None`` on an upcast v1
    #: event and on a pair where either image would not decode — which is a
    #: real outcome, not an error: ``closure.imaging`` returns no hash for an
    #: undecodable file and the resubmission guard then cannot be applied, so
    #: the verification is refused rather than passed without it.
    perceptual_hash_distance: int | None = Field(default=None, ge=0, le=64)
    #: The floor the distance was judged against, from the closure policy that
    #: was live. Recorded for the reason ``threshold`` is: a policy is
    #: effective-dated, and a verdict with no stated criterion silently changes
    #: meaning the next time somebody edits the document.
    perceptual_hash_floor: int | None = Field(default=None, ge=0, le=64)
    before_media_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    after_media_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


@register_event("citizen_confirmation_requested", version=1, entity_type=EntityType.WORK_ORDER)
class CitizenConfirmationRequestedV1(EventPayload):
    window_hours: int = Field(gt=0)
    channel: str


@register_event("citizen_confirmed", version=1, entity_type=EntityType.WORK_ORDER)
class CitizenConfirmedV1(EventPayload):
    """§21 closure.

    ``auto_confirmed`` is mandatory and never inferred from a null confirming
    user. §44 requires an auto-confirmed closure to stay distinguishable from a
    real one in the API, the UI, and the contractor's computed rating — a
    distinction that only survives if the log recorded it explicitly.
    """

    auto_confirmed: bool
    confirmed_by: uuid.UUID | None = None


@register_event("citizen_disputed", version=1, entity_type=EntityType.WORK_ORDER)
class CitizenDisputedV1(EventPayload):
    reason: str
    disputed_by: uuid.UUID | None = None
    evidence_url: str | None = None


# ---------------------------------------------------------------------------
# Tenant chain — the control plane's own history (Phase 5)
# ---------------------------------------------------------------------------
#
# **Why the control plane writes to the event log at all.** A tenant's taxonomy
# is not application state that can be re-derived; it is the definition against
# which every classification, route, and SLA was decided. "Why was this
# complaint categorised as `lab_spill` when that category no longer exists?" is a
# question a citizen or an auditor can legitimately ask years later, and the only
# thing that can answer it is a record of what the taxonomy was at the time.
#
# **Why they are not in §9.4.** The blueprint's catalog was written for a
# single-tenant deployment with a fixed domain model, so it has no vocabulary for
# a control plane. `check_event_catalog.py` requires every §9.4 type to be
# registered or explicitly deferred; it does not forbid types the blueprint never
# imagined, which is the correct asymmetry — the blueprint is a floor.
#
# **Why one chain per tenant rather than one per node.** These events are
# per-tenant configuration history, and their value is being readable *in order*:
# "the taxonomy changed, then the calendar changed, then everything scored
# differently". A chain per taxonomy node would make that ordering unrecoverable
# without a global sort across thousands of chains.


@register_event("tenant_provisioned", version=1, entity_type=EntityType.TENANT)
class TenantProvisionedV1(EventPayload):
    """A tenant was created, and from what.

    ``template`` is recorded because the seeded library is the thing that will
    change: a campus onboarded from template v1 and one onboarded from v3 have
    different defaults, and six months later that difference is the explanation
    for a support question nobody can otherwise answer.
    """

    slug: str
    name: str
    plan: str
    primary_locale: str
    locales: list[str]
    timezone: str
    data_residency: str
    #: ``None`` when a tenant is provisioned bare, which is a supported and
    #: distinct case from "provisioned from a template that happened to be empty".
    template: str | None = None
    template_version: str | None = None


@register_event("taxonomy_published", version=1, entity_type=EntityType.TENANT)
class TaxonomyPublishedV1(EventPayload):
    """The tenant's taxonomy reached a new revision.

    ``content_hash`` is the canonical hash of the whole taxonomy, not of the
    change. That makes the event answer the question actually asked at audit
    time — "what was the taxonomy when this complaint was classified" — with one
    comparison, instead of requiring a replay that folds every prior revision.

    The changed keys are carried alongside because a revision that touched one
    node and a revision that rewrote the tree are operationally different events,
    and a hash alone cannot distinguish them.
    """

    revision: int = Field(ge=1)
    node_count: int = Field(ge=0)
    content_hash: str = Field(min_length=64, max_length=64)
    changed_keys: list[str] = Field(default_factory=list)
    #: 'created' | 'updated' | 'deactivated' | 'imported' — free text for the
    #: same reason ``pipeline_stage_degraded.fallback_taken`` is: a closed set
    #: here makes a fifth kind of change a payload version bump plus an upcaster,
    #: for a change that invalidates nothing already written.
    change_kind: str


@register_event("organisation_changed", version=1, entity_type=EntityType.TENANT)
class OrganisationChangedV1(EventPayload):
    """A department, zone, shift, calendar, or certification was altered.

    One event type covering five tables, rather than five types. They share a
    shape, they share a chain, and they are read together — the question is
    always "what changed about this tenant's organisation", never "show me only
    the shift edits". Five near-identical schemas would be five things to keep in
    step and five upcasters to write the first time the shape moves.
    """

    #: Which table — 'department', 'zone', 'shift', 'calendar', 'certification'.
    subject: str
    #: The tenant-facing identifier (a code), not the UUID. An operator reading
    #: this during an incident knows the code; the UUID is in ``subject_id``.
    subject_key: str
    subject_id: uuid.UUID
    change_kind: str
    #: Field names only, never values. §22 applies to the audit trail too, and a
    #: department's contact details are personal data that must not be duplicated
    #: into an append-only log Phase 26 then has to erase from.
    changed_fields: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Policy chain — governed configuration history (Phase 6)
# ---------------------------------------------------------------------------
#
# On the *tenant* chain, alongside `taxonomy_published` and `organisation_changed`
# rather than on a chain of their own. The question these answer is never "show
# me the policy edits in isolation"; it is "the taxonomy changed, then the rubric
# changed, then everything scored differently" — and that ordering is only
# recoverable if the three share a chain.
#
# **Two event types, not one per verb.** `policy_drafted` records that a document
# now exists with a given content; `policy_transitioned` records every movement
# through the lifecycle, including activation and rollback. Splitting further —
# `policy_approved`, `policy_activated`, `policy_rejected` — would put the
# lifecycle's shape into the event catalog, where changing it means a payload
# version bump and an upcaster for a change that invalidates nothing already
# written. `organisation_changed` makes the same call for the same reason.


@register_event("policy_drafted", version=1, entity_type=EntityType.TENANT)
class PolicyDraftedV1(EventPayload):
    """A new revision of a governed structure was authored (Phase 6).

    ``content_hash`` is the canonical hash of the document body, so the chain
    can prove which bytes were drafted without carrying the body itself. The
    body deliberately does not go into the payload: a safety ruleset is a few
    kilobytes of terms, it changes often, and inlining it would grow an
    append-only log that must live for years by the full document on every edit
    — the same reasoning ``complaint_submitted`` applies to photographs.
    """

    kind: str
    revision: int = Field(ge=1)
    content_hash: str = Field(min_length=64, max_length=64)
    #: The revision this was derived from, or ``None`` when authored fresh.
    based_on_revision: int | None = Field(default=None, ge=1)
    #: Set when this draft exists to restore an earlier version. Recorded here
    #: rather than inferred from equal content hashes: two revisions can be
    #: byte-identical by coincidence, and a rollback is an operator decision
    #: that an incident review has to be able to find.
    rolled_back_from_revision: int | None = Field(default=None, ge=1)
    change_reason: str


@register_event("policy_transitioned", version=1, entity_type=EntityType.TENANT)
class PolicyTransitionedV1(EventPayload):
    """A policy document moved through its lifecycle (Phase 6).

    Phase 6's gate requires *every* transition to be an event in the same hash
    chain, which is what makes "an unapproved draft never influenced a decision"
    a provable claim rather than a policy: the chain contains the activation, so
    a decision stamped with a version whose activation is absent is detectable.

    ``effective_from`` is carried because activation may be future-dated, and
    "when was this approved" and "when did it start applying" are different
    questions that a single timestamp would conflate.
    """

    kind: str
    revision: int = Field(ge=1)
    from_status: str
    to_status: str
    #: Required on every transition. The same argument
    #: ``admin_action.justification`` makes: a lifecycle record that answers
    #: "what" and refuses to answer "why" is half an audit trail, and the half
    #: it keeps is the half nobody needs during an incident.
    reason: str
    effective_from: str | None = None
    #: The revision this one displaced, on an activation. Null on every other
    #: transition, and on the first activation of a kind.
    superseded_revision: int | None = Field(default=None, ge=1)


# ---------------------------------------------------------------------------
# Simulation & evaluation chain (Phase 7) — also on the tenant entity
# ---------------------------------------------------------------------------
#
# **Why these are events at all.** A backtest reads and decides nothing, so it
# is tempting to leave it as a row in `simulation_runs` and nothing more. But
# the three types below are not records of *computation* — they are records of
# **evidence being created, accepted, or set aside**, and each one changes what
# the system will allow. Publishing an evaluation set makes activations
# refusable; a passing certificate makes one possible; a waiver makes one
# possible without the certificate. An audit that can see the rubric change and
# not see the control that was supposed to stop it is an audit of the wrong half.
#
# `simulation_run_completed` is deliberately **not** here: a run that issues no
# certificate changes nothing, and putting every exploratory backtest on an
# append-only chain that must live for years would bury the three types that
# matter under thousands that do not. The run row carries it, queryable and
# prunable, which is the right home for telemetry.


@register_event("evaluation_set_published", version=1, entity_type=EntityType.TENANT)
class EvaluationSetPublishedV1(EventPayload):
    """A labelled evaluation set became the gate for a policy kind (Phase 7).

    Publication is what turns the guardrail on — there is no separate flag — so
    this event is the record of a control being *created*. ``labels_hash`` is
    carried rather than the labels themselves, for the reason ``policy_drafted``
    carries ``content_hash``: it proves which questions were on the exam without
    inlining a few hundred judgements into a log that lives for years.
    """

    code: str
    kind: str
    label_count: int = Field(ge=1)
    labels_hash: str = Field(min_length=64, max_length=64)
    #: The share of labels a candidate must satisfy. In the payload because a
    #: certificate's verdict cannot be re-derived from its counts without it.
    pass_ratio: float = Field(gt=0.0, le=1.0)
    #: The set this one replaced, if any. Publication retires the incumbent in
    #: the same transaction, and recording which one keeps the succession
    #: walkable.
    retired_code: str | None = None


@register_event("evaluation_set_retired", version=1, entity_type=EntityType.TENANT)
class EvaluationSetRetiredV1(EventPayload):
    """A guardrail was switched off for a policy kind (Phase 7).

    Its own event rather than a quiet status update. Removing the control that
    stops an unevaluated rubric reaching production is at least as consequential
    as changing the rubric, and a chain that recorded the second and not the
    first would let the interesting half of an incident happen off the record.
    """

    code: str
    kind: str


@register_event("policy_certified", version=1, entity_type=EntityType.TENANT)
class PolicyCertifiedV1(EventPayload):
    """A candidate document was marked against an evaluation set (Phase 7).

    Emitted on a failure as well as a pass. "We evaluated this and it failed" is
    the record that matters when the same candidate is activated a week later by
    somebody who did not know — a chain holding only passes would make a history
    of refusals indistinguishable from a history of nobody looking.

    ``labels_unresolvable`` is separate from a failure because the two are
    different findings: a complaint whose partition has been archived is a fact
    about retention, not about the candidate.
    """

    kind: str
    revision: int = Field(ge=1)
    content_hash: str = Field(min_length=64, max_length=64)
    evaluation_set_code: str
    labels_hash: str = Field(min_length=64, max_length=64)
    verdict: str = Field(description="'pass' | 'fail'")
    labels_evaluated: int = Field(ge=0)
    labels_passed: int = Field(ge=0)
    labels_unresolvable: int = Field(ge=0)


@register_event("policy_certification_waived", version=1, entity_type=EntityType.TENANT)
class PolicyCertificationWaivedV1(EventPayload):
    """An activation proceeded without a passing certificate (Phase 7).

    The only path that reaches this today is ``policy.service.rollback``, whose
    restored content was previously live and therefore previously certified.
    That justification is written into ``waiver`` rather than assumed, because
    the question this event exists to answer is *"which activations bypassed the
    evaluation set, and on what grounds"* — and an answer that requires knowing
    which code path emitted it is not an answer an auditor can reach.
    """

    kind: str
    revision: int = Field(ge=1)
    content_hash: str = Field(min_length=64, max_length=64)
    evaluation_set_code: str
    waiver: str


# ---------------------------------------------------------------------------
# Cross-cutting
# ---------------------------------------------------------------------------


@register_event("admin_action", version=1, entity_type=EntityType.ADMIN_ACTION)
class AdminActionV1(EventPayload):
    """§9.4: any super-admin action, logged, never a silent edit."""

    action: str
    target_entity_type: str | None = None
    target_entity_id: uuid.UUID | None = None
    #: Required, not optional. An audited action with no stated reason is an
    #: audit trail that answers "what" and refuses to answer "why".
    justification: str
    changes: dict[str, Any] = Field(default_factory=dict)


@register_event("system_degradation", version=1, entity_type=EntityType.SYSTEM)
class SystemDegradationV1(EventPayload):
    """The failure-policy event every external call must emit on fallback.

    In the log rather than only in metrics because a complaint processed during
    a degradation was processed *differently*, and six months later the only way
    to know that is for the log to say so next to the complaint's own events.
    """

    component: str
    failure_mode: str
    fallback_taken: str
    correlation_id: str | None = None


# ---------------------------------------------------------------------------
# Identity & support access (Phase 13)
# ---------------------------------------------------------------------------
#
# **Both are appended to the *impersonated* tenant's chain**, with the tenant as
# the entity. That is not a filing convenience: the Phase 13 gate clause is that
# every impersonation session is visible to the impersonated tenant, and an
# event on the operator's own chain would be visible to everybody except the
# party with the right to see it.
#
# Neither type is in §9.4 — the blueprint's §18 describes authorization as role
# claims checked in middleware and has no support-access story at all. They are
# registered rather than deferred because their shape is fully determined by
# what the gate requires, and `check_event_catalog.py` requires every §9.4 row
# to be covered without forbidding types the blueprint never imagined.


@register_event("impersonation_started", version=1, entity_type=EntityType.TENANT)
class ImpersonationStartedV1(EventPayload):
    """Support began acting as a user in this tenant."""

    operator_subject: str
    operator_tenant_id: uuid.UUID
    subject_user_id: uuid.UUID
    #: Required and length-floored in the database too
    #: (`impersonation_sessions.justification`). An audited action with no stated
    #: reason answers "what" and refuses to answer "why" — the same argument
    #: `admin_action` makes.
    justification: str = Field(min_length=30)
    ticket_ref: str | None = None
    #: Whether this session may write, not whether it did. What it did is the
    #: decision log, and the two are different questions a tenant asks in
    #: sequence.
    allows_writes: bool = False
    ends_at: datetime


@register_event("impersonation_ended", version=1, entity_type=EntityType.TENANT)
class ImpersonationEndedV1(EventPayload):
    """The session closed, with what it touched.

    The counters are in the payload rather than left to be derived from the
    decision log, because the decision log is subject to retention (ninety days,
    `identity.decisions.DECISION_RETENTION`) and this chain is not. A tenant
    asking in a year's time "what did support do to us" must still get a number,
    even when the row-by-row detail has rightly expired.
    """

    operator_subject: str
    subject_user_id: uuid.UUID
    #: `expired`, `ended_by_operator`, `ended_by_tenant`.
    reason: str
    decisions_allowed: int = Field(ge=0)
    decisions_denied: int = Field(ge=0)


# ---------------------------------------------------------------------------
# Investigation Agent (Phase 16, ADR-0087, ADR-0088)
# ---------------------------------------------------------------------------


@register_event("investigation_agent_invoked", version=1, entity_type=EntityType.COMPLAINT)
class InvestigationAgentInvokedV1(EventPayload):
    """The agent started on one review item, and everything it started from.

    ``case`` is the machine's whole input, so a replay needs nothing else.
    """

    review_item_id: uuid.UUID
    trigger_reason: str
    model_id: str
    prompt_version: str
    budget_seconds: float = Field(gt=0)
    case: dict[str, Any]


@register_event(
    "investigation_agent_evidence_gathered", version=1, entity_type=EntityType.COMPLAINT
)
class InvestigationAgentEvidenceGatheredV1(EventPayload):
    """One tool call: what was allowed, who chose, what came back.

    Never a resident's words. ``result`` is null exactly when the call failed,
    and ``failure_mode`` then names how.
    """

    review_item_id: uuid.UUID
    step: int = Field(ge=1)
    action: str
    tool: str
    options: tuple[str, ...]
    #: ``model``, or ``rule`` when only one action was allowed.
    chosen_by: str
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    failure_mode: str | None
    duration_ms: int = Field(ge=0)


@register_event("investigation_agent_concluded", version=1, entity_type=EntityType.COMPLAINT)
class InvestigationAgentConcludedV1(EventPayload):
    """The agent's recommendation, or why there is none. It changes nothing.

    No free-text justification and no confidence number, which §12.4 lists:
    the first could quote a resident into a permanent log, and the second would
    be a model's guess about itself. See ADR-0088.
    """

    review_item_id: uuid.UUID
    trigger_reason: str
    #: ``recommended`` or ``degraded``.
    outcome: str
    recommendation: str | None
    cluster_id: uuid.UUID | None
    reasons: tuple[str, ...]
    #: The model's own answer, before the checks that may overrule it.
    verdict: dict[str, Any] | None
    adjusted: bool
    options: tuple[str, ...]
    chosen_by: str | None
    failed_at: str | None
    failure_mode: str | None
    tool_calls_made: int = Field(ge=0)
    texts_compared: int = Field(ge=0)
    duration_ms: int = Field(ge=0)


# ---------------------------------------------------------------------------
# Not yet registered — with the phase that owns each shape.
# ---------------------------------------------------------------------------

#: §9.4 types whose payload is determined by work that has not been done. Each
#: is claimed by the phase that will build it; ``check_event_schemas.py``
#: requires every §9.4 row to be either registered above or listed here, so the
#: catalog can never drift silently away from the blueprint.
#: §9.4 names this catalog deliberately does not use, and what replaced each.
#: Declared rather than quietly absorbed: ``check_event_catalog.py`` compares
#: this catalog against the blueprint, and a rename that is not recorded is
#: indistinguishable from a missing event type.
RENAMED_EVENT_TYPES: Final[dict[str, str]] = {
    # See the module docstring. Versioning the rubric inside the event *type*
    # makes rubric v2 an unrelated event with no upcaster path from v1 — the
    # log would contain two names for one thing and no way to relate them.
    "severity_rubric_v1_scored": "severity_scored",
}

DEFERRED_EVENT_TYPES: Final[dict[str, str]] = {
    "anomaly_flagged": "Phase 17 — detector outputs define the evidence payload",
    "dispute_raised": "Phase 17 — contractor appeal workflow",
    "dispute_resolved": "Phase 17 — as above",
}
