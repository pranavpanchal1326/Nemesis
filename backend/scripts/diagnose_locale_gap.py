"""Say why one language scores worse than another (gap G4).

``nem f1`` publishes the gap. This separates its causes, which that report
cannot: the held-out split is drawn per language, so the languages are scored on
different complaints.

Complaints 01 to 04 of every category say the same thing in English, Hindi and
Marathi. Scoring each language's sentences against each language's prompts
therefore changes one thing at a time.

    docker compose exec -T worker-ml sh -c \\
        "PYTHONPATH=/app python scripts/diagnose_locale_gap.py"

**This is a diagnosis and never a tuning loop.** It reads the held-out
sentences, so nothing it prints may be used to choose a prompt or a curve. The
findings are in ``docs/reports/marathi-accuracy-gap.md``.
"""

from __future__ import annotations

import argparse
import random
import statistics
from collections.abc import Sequence
from typing import Final

from nemesis.control_plane import templates
from nemesis.perception import corpus as corpus_module
from nemesis.perception import harness
from nemesis.perception.backends import install_perception_encoders
from nemesis.perception.calibration import image_curves, text_curves
from nemesis.perception.encoders import QUERY_PREFIX, TextEncoder, active_text_encoder, cosine
from nemesis.perception.scoring import CategoryVectors, Curves, decide, score_against
from nemesis.policy.documents import PerceptionCalibration

LOCALES: Final = ("en", "hi", "mr")
PAIRED: Final = 4
#: The one English sentence whose translation carries another number.
ENGLISH_NUMBER: Final = {("footpath_damage", 4): 5}

type Vector = tuple[float, ...]
type Item = tuple[str, int]
#: (truth, claimed category or None, forced category)
type Outcome = tuple[str, str | None, str]


class Cached:
    """The text encoder, answering for corpus sentences from one batched pass."""

    def __init__(self, encoder: TextEncoder, vectors: dict[str, Vector]) -> None:
        self.model_id = encoder.model_id
        self.dimensions = encoder.dimensions
        self.footprint_bytes = encoder.footprint_bytes
        self._vectors = vectors

    def encode(self, texts: Sequence[str], *, prefix: str) -> tuple[Vector, ...]:
        del prefix
        return tuple(self._vectors[text] for text in texts)


def example_id(item: Item, locale: str) -> str:
    category, number = item
    if locale == "en":
        number = ENGLISH_NUMBER.get(item, number)
    return f"{category}-{locale}-{number:02d}"


def macro_f1(pairs: Sequence[tuple[str, str | None]], categories: Sequence[str]) -> float:
    scores: list[float] = []
    for category in categories:
        hits = sum(truth == category == called for truth, called in pairs)
        wrong = sum((truth == category) != (called == category) for truth, called in pairs)
        scores.append(0.0 if hits == 0 else 2 * hits / (2 * hits + wrong))
    return statistics.mean(scores)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=10, help="cross-validation repeats")
    args = parser.parse_args()

    if not install_perception_encoders():
        raise SystemExit("no text encoder here; run this inside worker-ml")
    encoder = active_text_encoder()

    template = templates.load("municipality")
    document = PerceptionCalibration.model_validate(
        next(p.body for p in template.policies if p.kind == "perception_calibration")
    )
    shipped = text_curves(document)
    labelled = corpus_module.load("municipality-v1")
    categories = labelled.categories
    texts = {example.id: example.text or "" for example in labelled.examples}
    encoded = encoder.encode(list(texts.values()), prefix=QUERY_PREFIX)
    vectors = dict(zip(texts, encoded, strict=True))
    cached = Cached(encoder, dict(zip(texts.values(), encoded, strict=True)))
    prompts = {
        locale: harness.embed_specs(
            harness.prompt_specs_from_template("municipality", locale=locale, encoder="text"),
            encoder=encoder,
        )
        for locale in LOCALES
    }
    items: list[Item] = [(c, n) for c in categories for n in range(1, PAIRED + 1)]

    def outcome(item: Item, report: str, against: str, curves: Curves) -> Outcome:
        scored = score_against(
            vectors[example_id(item, report)],
            prompts[against],
            calibration=curves.per_category,
            default=curves.default,
        )
        decision = decide(
            None,
            scored,
            image_curves=image_curves(document),
            text_curves=curves,
            image_weight=document.image_weight,
        )
        return item[0], decision.category, decision.category or scored.top_category or ""

    def claimed(rows: Sequence[Outcome]) -> float:
        return macro_f1([(truth, called) for truth, called, _ in rows], categories)

    def forced(rows: Sequence[Outcome]) -> float:
        return macro_f1([(truth, top) for truth, _, top in rows], categories)

    print(f"model {encoder.model_id}, corpus {labelled.fingerprint()[:12]}")

    print("\n1. The published held-out split, own prompts, shipped curves")
    _, holdout = labelled.split()
    held: dict[str, set[Item]] = {}
    for locale in LOCALES:
        # English numbers run past the paired four, so ids are used directly.
        rows = []
        for example in (e for e in holdout if e.locale == locale):
            scored = score_against(
                vectors[example.id],
                prompts[locale],
                calibration=shipped.per_category,
                default=shipped.default,
            )
            rows.append((example.category, scored.category, scored.top_category or ""))
            held.setdefault(locale, set()).add((example.category, int(example.id[-2:])))
        print(f"   {locale}  n={len(rows)}  F1 {claimed(rows):.3f}")
    print(f"   Hindi and Marathi share {len(held['hi'] & held['mr'])} of {len(held['mr'])}")

    print("\n2. The same 36 complaints: report language by prompt language")
    grid = {
        (report, against): [outcome(item, report, against, shipped) for item in items]
        for report in LOCALES
        for against in LOCALES
    }
    for (report, against), rows in grid.items():
        right = sum(truth == top for truth, _, top in rows)
        print(
            f"   report {report}  prompts {against}  F1 {claimed(rows):.3f}  "
            f"forced {forced(rows):.3f}  top choice right {right}/{len(rows)}"
        )

    print("\n3. Paired bootstrap over complaints, own prompts, 95% interval")
    rng = random.Random(0)
    for better, worse in (("en", "mr"), ("en", "hi"), ("hi", "mr")):
        gaps = []
        for _ in range(2000):
            rows_at = [
                PAIRED * index + rng.randrange(PAIRED)
                for index in range(len(categories))
                for _ in range(PAIRED)
            ]
            gaps.append(
                claimed([grid[better, better][i] for i in rows_at])
                - claimed([grid[worse, worse][i] for i in rows_at])
            )
        gaps.sort()
        print(
            f"   {better} minus {worse}  {statistics.mean(gaps):+.3f}  "
            f"[{gaps[49]:+.3f}, {gaps[1949]:+.3f}]"
        )

    print("\n   What 18 held-out complaints can score by luck alone, 5% to 95%")
    for locale in LOCALES:
        draws = sorted(
            claimed(
                [
                    grid[locale, locale][PAIRED * index + offset]
                    for index in range(len(categories))
                    for offset in rng.sample(range(PAIRED), PAIRED // 2)
                ]
            )
            for _ in range(2000)
        )
        print(f"   {locale}  {draws[99]:.3f} to {draws[1899]:.3f}")

    print("\n4. What the encoder does with each language, own prompts")
    for locale in LOCALES:
        inside: list[float] = []
        outside: list[float] = []
        for item in items:
            for entry in prompts[locale]:
                best = max(
                    cosine(vectors[example_id(item, locale)], vector) for vector in entry.positives
                )
                (inside if entry.category == item[0] else outside).append(best)
        near, far = statistics.mean(inside), statistics.mean(outside)
        print(f"   {locale}  right {near:.4f}  wrong {far:.4f}  apart {near - far:.4f}")
    for left, right_locale in (("mr", "hi"), ("mr", "en"), ("hi", "en")):
        found = sum(
            max(
                items,
                key=lambda other, item=item: cosine(  # type: ignore[misc]
                    vectors[example_id(item, left)], vectors[example_id(other, right_locale)]
                ),
            )
            == item
            for item in items
        )
        print(f"   {left} finds its {right_locale} translation {found}/{len(items)}")

    print(f"\n5. Would curves fitted per language help? {args.repeats}x2 cross-validation")
    everything = tuple(
        CategoryVectors(
            category=category,
            positives=tuple(
                v
                for lc in LOCALES
                for p in prompts[lc]
                if p.category == category
                for v in p.positives
            ),
            negatives=tuple(
                v
                for lc in LOCALES
                for p in prompts[lc]
                if p.category == category
                for v in p.negatives
            ),
        )
        for category in categories
    )
    by_id = {example.id: example for example in labelled.examples}

    def fitted(ids: Sequence[str], against: Sequence[CategoryVectors]) -> Curves:
        return harness.curves_from(
            harness.fit(
                [by_id[i] for i in ids],
                categories=against,
                encoder=cached,
                provenance="diagnose_locale_gap, not for shipping",
            )
        )

    scores: dict[tuple[str, str], list[float]] = {}
    for _ in range(args.repeats):
        first: list[Item] = []
        for category in categories:
            first += [(category, n) for n in rng.sample(range(1, PAIRED + 1), PAIRED // 2)]
        second = [item for item in items if item not in first]
        for train, test in ((first, second), (second, first)):
            pooled = fitted([example_id(i, lc) for i in train for lc in LOCALES], everything)
            for locale in LOCALES:
                own = fitted([example_id(i, locale) for i in train], prompts[locale])
                for name, curves in (("pooled", pooled), ("own", own)):
                    rows = [outcome(item, locale, locale, curves) for item in test]
                    scores.setdefault((locale, name), []).append(claimed(rows))
    summary = {
        locale: {n: round(statistics.mean(scores[locale, n]), 3) for n in ("pooled", "own")}
        for locale in LOCALES
    }
    for locale, row in summary.items():
        print(f"   {locale}  one curve for all {row['pooled']:.3f}  its own {row['own']:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
