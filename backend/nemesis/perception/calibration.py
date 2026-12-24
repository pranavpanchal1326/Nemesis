"""The governed calibration document, flattened into what the scorer reads.

Twenty lines of translation, kept in their own module for one reason: it is the
seam between *policy* and *arithmetic*, and both sides need to be usable without
the other. ``scoring`` must be importable by the validation harness, which runs
outside any tenant and has no policy document; ``documents`` must stay free of
anything that knows what a softmax is. This file is the only place that knows
both.

**Calibration does not inherit down the taxonomy, deliberately.** Severity
overrides walk the tree — an override on ``electrical`` covers every child a
tenant adds later — and the temptation to do the same here is strong and wrong.
A severity override is a *judgement* ("live cables are dangerous"), which
genuinely generalises to children. A calibration entry is a *measurement* of how
one category's prompts sit in one model's similarity space, fitted on that
category's own examples. A child category's prompts are different text and land
somewhere else, so inheriting the parent's temperature would apply a number
measured on evidence that has nothing to do with it — and it would do so
invisibly, because the resulting confidences look entirely plausible.

So an unlisted category gets the tenant's declared defaults, which are honest
about being defaults, and ``sample_size`` on the entries that exist tells an
approver which numbers are actually backed by anything.

**Each modality has its own curves (ADR-0084).** ``image_curves`` and
``text_curves`` are the only two ways in, so a caller cannot ask for "the
calibration" and hand a text fit to a photograph.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from nemesis.perception.scoring import Calibration, Curves
from nemesis.policy.documents import (
    CategoryCalibration,
    ModalityCalibration,
    PerceptionCalibration,
)


def image_curves(document: PerceptionCalibration) -> Curves:
    """What a photograph is scored on."""
    return _curves(document, document.image)


def text_curves(document: PerceptionCalibration) -> Curves:
    """What a description or a transcript is scored on."""
    return _curves(document, document.text)


def _curves(document: PerceptionCalibration, section: ModalityCalibration | None) -> Curves:
    """The modality's own section, or the shared fields when it has none.

    One or the other, never a merge. The shared fields carry no bias, because
    they are the uncentred scale every document had before the sections existed.
    """
    if section is None:
        return Curves(
            default=Calibration(
                temperature=document.default_temperature,
                bias=0.0,
                abstain_below=document.default_abstain_below,
                min_margin=document.default_min_margin,
            ),
            per_category=_per_category(document.categories),
        )
    return Curves(
        default=Calibration(
            temperature=section.default_temperature,
            bias=section.default_bias,
            abstain_below=section.default_abstain_below,
            min_margin=section.default_min_margin,
        ),
        per_category=_per_category(section.categories),
    )


def _per_category(entries: Sequence[CategoryCalibration]) -> Mapping[str, Calibration]:
    """Category key → measured curve, for the categories that have one.

    Returns only what the document states. Filling in the rest would require
    knowing the taxonomy, and this module deliberately does not.
    """
    return {
        entry.category: Calibration(
            temperature=entry.temperature,
            bias=entry.bias,
            abstain_below=entry.abstain_below,
            min_margin=entry.min_margin,
        )
        for entry in entries
    }


def measured_categories(document: PerceptionCalibration) -> tuple[str, ...]:
    """Categories with a curve, in any modality, fitted on a labelled example.

    Used by the review surface and by the harness report to distinguish "this
    tenant has calibrated three of its nine categories" from "this tenant has
    nine entries, six of which were typed in by hand". An entry with
    ``sample_size == 0`` is a manual override, which is legitimate — somebody may
    know a category is noisy before there is data — but it is not a measurement
    and the two must not be counted together.
    """
    entries = [*document.categories]
    for section in (document.image, document.text):
        if section is not None:
            entries.extend(section.categories)
    return tuple(sorted({entry.category for entry in entries if entry.sample_size > 0}))


__all__ = ["image_curves", "measured_categories", "text_curves"]
