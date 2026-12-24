"""Which curves score which modality, and what a new city is given (ADR-0084).

A text fit applied to a photograph raises nothing. It produces a confidence, the
confidence is wrong, and a report goes to the wrong queue or to none. So the
separation is asserted from the document inwards: a document written before the
sections existed reads as it did, a text section leaves photographs alone, and
the municipality template ships one and not the other.
"""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from nemesis.control_plane import templates
from nemesis.perception.calibration import image_curves, measured_categories, text_curves
from nemesis.perception.scoring import Calibration, CategoryVectors, Curves, decide, score_against
from nemesis.policy.documents import PerceptionCalibration, PolicyKind
from nemesis.policy.errors import PolicyValidationError
from nemesis.policy.service import _referenced_categories

DEFAULTS = PerceptionCalibration()

#: A document as it was stored before ADR-0084: every field of the old model,
#: and neither of the new ones.
STORED = {
    "default_temperature": 0.05,
    "default_abstain_below": 0.15,
    "default_min_margin": 0.05,
    "image_weight": 0.45,
    "visual_safety_threshold": 0.28,
    "min_language_confidence": 0.5,
    "categories": [
        {
            "category": "pothole",
            "temperature": 0.02,
            "bias": -0.3,
            "abstain_below": 0.4,
            "min_margin": 0.1,
            "sample_size": 12,
            "provenance": "by hand",
        }
    ],
}


def _shipped() -> PerceptionCalibration:
    body = templates.policy_documents(templates.load("municipality"))[
        PolicyKind.PERCEPTION_CALIBRATION
    ]
    assert isinstance(body, PerceptionCalibration)
    return body


# ---------------------------------------------------------------------------
# Documents already stored
# ---------------------------------------------------------------------------


def test_a_document_stored_before_the_sections_still_scores_both_modalities() -> None:
    document = PerceptionCalibration.model_validate(STORED)

    expected = Curves(
        default=Calibration(temperature=0.05, bias=0.0, abstain_below=0.15, min_margin=0.05),
        per_category={
            "pothole": Calibration(temperature=0.02, bias=-0.3, abstain_below=0.4, min_margin=0.1)
        },
    )
    assert image_curves(document) == expected
    assert text_curves(document) == expected


def test_an_old_documents_unmeasured_category_is_still_not_refused() -> None:
    """The reference check covers the sections. Extending it to the shared list
    would refuse to re-activate a document somebody already approved."""
    assert _referenced_categories(PerceptionCalibration.model_validate(STORED)) == set()


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def test_a_text_section_replaces_the_shared_curves_and_does_not_merge() -> None:
    document = PerceptionCalibration.model_validate(
        {
            **STORED,
            "text": {
                "default_temperature": 0.007,
                "default_bias": -0.82,
                "default_abstain_below": 0.1,
                "categories": [{"category": "garbage_pile", "sample_size": 3}],
            },
        }
    )

    assert image_curves(document) == image_curves(PerceptionCalibration.model_validate(STORED))
    assert set(text_curves(document).per_category) == {"garbage_pile"}
    assert text_curves(document).of("pothole") == Calibration(
        temperature=0.007, bias=-0.82, abstain_below=0.1, min_margin=0.05
    )
    assert measured_categories(document) == ("garbage_pile", "pothole")
    assert _referenced_categories(document) == {"garbage_pile"}


@pytest.mark.parametrize("field", ["default_temperature", "default_bias", "default_abstain_below"])
def test_a_section_must_state_the_scale_of_its_unlisted_categories(field: str) -> None:
    section = {"default_temperature": 0.007, "default_bias": -0.82, "default_abstain_below": 0.1}
    del section[field]
    with pytest.raises(ValidationError, match=field):
        PerceptionCalibration.model_validate({"text": section})


def test_a_section_refuses_two_curves_for_one_category() -> None:
    section = {
        "default_temperature": 0.007,
        "default_bias": -0.82,
        "default_abstain_below": 0.1,
        "categories": [{"category": "pothole"}, {"category": "pothole"}],
    }
    with pytest.raises(ValidationError, match="more than one calibration entry"):
        PerceptionCalibration.model_validate({"image": section})


# ---------------------------------------------------------------------------
# What the municipality template ships
# ---------------------------------------------------------------------------


def test_the_template_fits_text_and_leaves_photographs_on_the_defaults() -> None:
    shipped = _shipped()

    assert shipped.image is None
    assert image_curves(shipped) == image_curves(DEFAULTS)
    assert shipped.image_weight == DEFAULTS.image_weight
    assert shipped.visual_safety_threshold == DEFAULTS.visual_safety_threshold
    assert text_curves(shipped) != text_curves(DEFAULTS)


def test_the_template_has_a_curve_for_every_category_it_writes_text_prompts_for() -> None:
    prompted = {
        spec.node_key
        for spec in templates.load("municipality").prompt_sets
        if spec.encoder == "text"
    }
    assert set(text_curves(_shipped()).per_category) == prompted


def _at(cosines: dict[str, float]) -> tuple[tuple[float, ...], tuple[CategoryVectors, ...]]:
    """An embedding and prompts with exactly these cosines between them."""
    names = sorted(cosines)
    # The query is the first axis. Each prompt leans toward it by its cosine and
    # spends the rest of its length on an axis of its own.
    query = (1.0, *(0.0 for _ in names))
    categories = tuple(
        CategoryVectors(
            category=name,
            positives=(
                (
                    cosines[name],
                    *(
                        math.sqrt(1 - cosines[name] ** 2) if other == name else 0.0
                        for other in names
                    ),
                ),
            ),
        )
        for name in names
    )
    return query, categories


def test_a_photograph_scores_the_same_under_the_shipped_document_as_under_none() -> None:
    """Photo-only, at CLIP's cosines, through the scorer and the decision both."""
    shipped = _shipped()
    names = sorted(text_curves(shipped).per_category)
    for winner in names:
        query, categories = _at({name: 0.33 if name == winner else 0.19 for name in names})
        verdicts = []
        for document in (DEFAULTS, shipped):
            curves = image_curves(document)
            scored = score_against(
                query, categories, calibration=curves.per_category, default=curves.default
            )
            verdicts.append(
                decide(
                    scored,
                    None,
                    image_curves=curves,
                    text_curves=text_curves(document),
                    image_weight=document.image_weight,
                )
            )
        assert verdicts[0] == verdicts[1]
        assert verdicts[0].category == winner


def test_a_category_added_with_prompts_alone_does_not_win_every_report() -> None:
    """The trap in shipping nine curves and no default to go with them.

    e5's cosines sit near 0.8. On the document's uncentred default an added
    category lands about twelve logits above the fitted ones, whatever the
    report says. The pothole report below is nearer the pothole prompts, and
    ``fallen_tree`` has no curve.
    """
    shipped = text_curves(_shipped())
    query, categories = _at({"pothole": 0.86, "garbage_pile": 0.82, "fallen_tree": 0.82})

    result = score_against(
        query, categories, calibration=shipped.per_category, default=shipped.default
    )
    assert result.category == "pothole"

    uncentred = score_against(
        query,
        categories,
        calibration=shipped.per_category,
        default=text_curves(DEFAULTS).default,
    )
    assert uncentred.category == "fallen_tree"

    # And it is still reachable: its own reports go to it.
    query, categories = _at({"pothole": 0.81, "garbage_pile": 0.82, "fallen_tree": 0.86})
    result = score_against(
        query, categories, calibration=shipped.per_category, default=shipped.default
    )
    assert result.category == "fallen_tree"


def test_a_template_calibration_naming_no_known_field_is_refused_at_load() -> None:
    """`extra="forbid"` is what turns a misspelt section into an error rather
    than photographs quietly staying where they were."""
    from nemesis.policy.documents import validate_body

    with pytest.raises((ValidationError, PolicyValidationError)):
        validate_body(PolicyKind.PERCEPTION_CALIBRATION, {"texts": {}})
