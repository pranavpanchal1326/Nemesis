"""Measure §14 dedup against the labelled corpus and publish the report.

One command, per the Phase 10 gate. Runs inside ``worker-ml`` because that is
the image carrying the text encoder, and against a real Postgres because Stage 1
is PostGIS and Stage 2 is pgvector — a number measured against fakes would be a
number about the fakes.

The scratch tenant is created and torn
down afterwards, so a re-run measures the corpus rather than the residue of the
previous run, and so the corpus can never be scored against a tenant somebody
had hand-edited.

**The published number is the held-out one.** The corpus splits into a
calibration half and a held-out half by group, the per-category Stage 1 radii in
``policy.baselines`` were fitted on the calibration half, and the headline
precision, recall and false-merge count come from the half the fit never saw.
Both halves are measured and both are printed, because a held-out number read
without its calibration number beside it hides the case where a fit helped one
half and hurt the other.

**And the fit is re-derived here, not trusted.** ``dedup.calibration`` runs again
over the calibration half on every invocation and the result is compared against
the radii the baseline actually ships. If somebody edits the corpus and not the
baseline, or the baseline and not the corpus, this report says so and the gate
fails — otherwise the provenance sentence in the report ("fitted on the
calibration half") would quietly become false while the number kept reproducing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from nemesis.config import get_settings
from nemesis.control_plane.provisioning import provision
from nemesis.control_plane.schemas import ProvisioningRequest, TenantSpec
from nemesis.control_plane.templates import load as load_template
from nemesis.control_plane.templates import policy_documents as template_policy_documents
from nemesis.dedup import calibration as calibration_module
from nemesis.dedup import corpus as corpus_module
from nemesis.dedup.decide import DedupOutcome
from nemesis.dedup.harness import Measurement, measure
from nemesis.policy.baselines import baseline_body
from nemesis.policy.documents import DedupThresholds, PolicyKind
from nemesis.tenancy.context import tenant_scope

BUDGET_MS = 10_000.0
"""§27.1: dedup match decision < 10 seconds."""

TEMPLATE = "municipality"
"""The tenant template the corpus is labelled for, and whose policy documents
the measurement is therefore governed by. `municipality-dedup-v2` declares the
same name in its own `template` field; they must agree, or the report would be
measuring one tenant shape against another's thresholds."""


def _install_encoders() -> None:
    from nemesis.perception.backends import install_perception_encoders

    if not install_perception_encoders():
        raise SystemExit(
            "the text encoder could not be installed; this script must run in an image "
            "carrying the ml extra (worker-ml), because a similarity measured against a "
            "deterministic fake measures the fake"
        )


async def _provision(session: Any, slug: str) -> uuid.UUID:
    """A real municipality tenant, through ``control_plane.provision``.

    **This was a bare ``INSERT INTO tenants`` on purpose, and the purpose
    expired.** The old reasoning was that a tenant with no documents resolves
    ``policy.baselines``, which is the path a brand-new customer is on, and that
    a tenant which had retuned its thresholds would be measuring its own tuning.
    Both halves stopped holding when Phase 10's fitted radii moved out of the
    baseline into the municipality *template* (ADR-0069): a brand-new
    municipality customer is now one provisioned from that template, and a bare
    tenant would resolve the category-less 50 m default — publishing a number
    about a configuration no municipality is ever given.

    So this provisions the real thing: the same function the HTTP endpoint calls,
    writing the same taxonomy and seeding the same template-supplied dedup
    document through the same four-step approval lifecycle. The tenant is still
    never hand-edited, which is what the old comment was actually protecting.

    It runs inside the caller's transaction and is rolled back with the
    measurement, so there is nothing to tear down and nothing can leak into a
    database somebody else is using.
    """
    result = await provision(
        session,
        request=ProvisioningRequest(
            tenant=TenantSpec(
                slug=slug,
                name="Dedup evaluation (scratch)",
                locales=["en", "hi", "mr"],
                primary_locale="en",
            ),
            template=TEMPLATE,
        ),
    )
    return result.tenant_id


def _dedup_document() -> DedupThresholds:
    """The dedup thresholds the measured tenant is governed by.

    Read from the template, because that is where the fitted radii live and the
    baseline no longer carries any. Falls back to the baseline when the template
    ships no document of this kind, so this keeps working for a template nobody
    has tuned.
    """
    documents = template_policy_documents(load_template(TEMPLATE))
    body = documents.get(PolicyKind.DEDUP_THRESHOLDS) or baseline_body(PolicyKind.DEDUP_THRESHOLDS)
    assert isinstance(body, DedupThresholds)
    return body


def _shipped_radii() -> dict[str, float]:
    """The per-category radii the municipality template actually ships."""
    return {
        band.category: band.geo_radius_meters
        for band in _dedup_document().bands
        if band.category is not None
    }


def _default_radius() -> float:
    return next(band.geo_radius_meters for band in _dedup_document().bands if band.category is None)


def _default_window_hours() -> int:
    return next(band.time_window_hours for band in _dedup_document().bands if band.category is None)


async def _measure_half(
    sessions: Any, *, half: corpus_module.Corpus, digest: str, settings: Any, slug: str
) -> Measurement:
    """One half, in its own freshly provisioned tenant.

    A tenant per half rather than one tenant cleared in between, because the two
    halves must not be able to see each other's clusters under any circumstance
    — and a shared tenant makes that a property of `_clear` running correctly
    rather than a property of the schema.

    Provisioning and measuring share **one transaction**, which is then rolled
    back. The tenant id is now produced by `provision` rather than chosen here,
    so `tenant_scope` is entered after it and not before; and because nothing is
    ever committed there is no teardown to get wrong — the previous version
    committed a tenant and deleted it afterwards in a third session, which left
    rows behind on any failure between the two.
    """
    async with sessions() as session:
        tenant_id = await _provision(session, slug)
        with tenant_scope(tenant_id):
            measurement = await measure(
                session,
                tenant_id=tenant_id,
                corpus=half,
                corpus_hash=digest,
                settings=settings,
            )
        await session.rollback()
    return measurement


async def run(name: str, out: Path) -> int:
    _install_encoders()
    settings = get_settings()
    loaded = corpus_module.load(name)
    digest = corpus_module.content_hash(name)
    calibration_half, holdout_half = loaded.halves()

    # Re-derived on every run and compared against what ships. See the module
    # docstring: an unchecked provenance sentence is the thing most likely to
    # become false without any number moving.
    fits = calibration_module.fit_radii(
        calibration_half,
        time_window_hours=_default_window_hours(),
        default_radius_meters=_default_radius(),
    )
    fitted = dict(calibration_module.radii(fits))
    shipped = _shipped_radii()

    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    try:
        calibration_measurement = await _measure_half(
            sessions,
            half=calibration_half,
            digest=digest,
            settings=settings.dedup,
            slug="dedup-eval-calibration",
        )
        holdout_measurement = await _measure_half(
            sessions,
            half=holdout_half,
            digest=digest,
            settings=settings.dedup,
            slug="dedup-eval-holdout",
        )
    finally:
        await engine.dispose()

    out.mkdir(parents=True, exist_ok=True)
    payload = _as_json(
        holdout_measurement,
        loaded,
        holdout=holdout_half,
        calibration=calibration_half,
        calibration_measurement=calibration_measurement,
        fits=fits,
        fitted=fitted,
        shipped=shipped,
    )
    (out / "dedup-precision-recall.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / "dedup-precision-recall.md").write_text(
        _as_markdown(
            holdout_measurement,
            loaded,
            holdout=holdout_half,
            calibration=calibration_half,
            calibration_measurement=calibration_measurement,
            fits=fits,
            fitted=fitted,
            shipped=shipped,
        ),
        encoding="utf-8",
    )

    print(
        f"held-out: precision {holdout_measurement.precision:.3f} · "
        f"recall {holdout_measurement.recall:.3f} · F1 {holdout_measurement.f1:.3f} · "
        f"false merges {len(holdout_measurement.false_merges)}"
    )
    print(
        f"calibration: precision {calibration_measurement.precision:.3f} · "
        f"recall {calibration_measurement.recall:.3f} · "
        f"false merges {len(calibration_measurement.false_merges)}"
    )
    if fitted != shipped:
        print(
            f"FIT DRIFT: the calibration half fits {fitted} but the baseline ships "
            f"{shipped}; the report's provenance claim is no longer true",
            file=sys.stderr,
        )
        return 1
    # Both halves, not just the published one: a false merge in the calibration
    # half is still a false merge, and letting it pass because it sits in the
    # fitted half would be the gate grading its own homework.
    merges = len(holdout_measurement.false_merges) + len(calibration_measurement.false_merges)
    return 0 if merges == 0 else 1


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _percentile_95(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]


def _latency(*measurements: Measurement) -> dict[str, Any]:
    pooled = [value for item in measurements for value in item.latencies_ms]
    return {"p95": _percentile_95(pooled), "budget": BUDGET_MS, "n": len(pooled)}


def _half_json(measurement: Measurement, half: corpus_module.Corpus) -> dict[str, Any]:
    return {
        "groups": [group.id for group in half.groups],
        "incidents": len(half.incidents),
        "reports": len(half.reports),
        "precision": round(measurement.precision, 4),
        "recall": round(measurement.recall, 4),
        "f1": round(measurement.f1, 4),
        "false_merges": [
            {"report": judgement.report_id, "merged_with": list(judgement.false_merge_with)}
            for judgement in measurement.false_merges
        ],
        "counts": {
            "true_positives": measurement.true_positives,
            "false_positives": measurement.false_positives,
            "false_negatives": measurement.false_negatives,
            "true_negatives": measurement.true_negatives,
            "investigated": measurement.investigated,
        },
    }


def _as_json(
    measurement: Measurement,
    loaded: corpus_module.Corpus,
    *,
    holdout: corpus_module.Corpus,
    calibration: corpus_module.Corpus,
    calibration_measurement: Measurement,
    fits: Sequence[calibration_module.CategoryFit],
    fitted: dict[str, float],
    shipped: dict[str, float],
) -> dict[str, Any]:
    return {
        "generated_at": datetime.now(tz=UTC).isoformat(),
        "phase": 10,
        # Every top-level metric below is the HELD-OUT half. Named here as well
        # as in the prose because this file is what the gate reads.
        "measured_on": corpus_module.Split.HOLDOUT.value,
        "corpus": {
            "id": measurement.corpus_id,
            "hash": measurement.corpus_hash,
            "incidents": len(holdout.incidents),
            "reports": len(holdout.reports),
            "whole_incidents": len(loaded.incidents),
            "whole_reports": len(loaded.reports),
            "groups": len(loaded.groups),
        },
        "split": {
            "unit": "group",
            "calibration_fraction": corpus_module.DEFAULT_CALIBRATION_FRACTION,
            "strata": {
                f"{hardness}/{category}": count
                for (hardness, category), count in sorted(loaded.counts().items())
            },
            "calibration": _half_json(calibration_measurement, calibration),
            "holdout": _half_json(measurement, holdout),
        },
        "fit": {
            "fitted_on": corpus_module.Split.CALIBRATION.value,
            "radii_fitted": fitted,
            "radii_shipped": shipped,
            "baseline_matches_fit": fitted == shipped,
            "categories": [
                {
                    "category": item.category,
                    "within_meters": item.within_meters,
                    "between_meters": item.between_meters,
                    "radius_meters": item.radius_meters,
                    "incidents": item.incidents,
                    "reports": item.reports,
                    "reason": item.reason,
                }
                for item in fits
            ],
        },
        "encoder": measurement.encoder_id,
        "policy_version": measurement.policy_version,
        "counts": {
            "true_positives": measurement.true_positives,
            "false_positives": measurement.false_positives,
            "false_negatives": measurement.false_negatives,
            "true_negatives": measurement.true_negatives,
            "investigated": measurement.investigated,
        },
        "precision": round(measurement.precision, 4),
        "recall": round(measurement.recall, 4),
        "f1": round(measurement.f1, 4),
        "false_merges": [
            {"report": judgement.report_id, "merged_with": list(judgement.false_merge_with)}
            for judgement in measurement.false_merges
        ],
        # Both halves. Latency is a property of the engine rather than of the
        # split, and a p95 over 63 decisions is worth more than two over half
        # that each.
        "latency_ms": _latency(measurement, calibration_measurement),
        "judgements": [
            {
                "report": judgement.report_id,
                "incident": judgement.incident_id,
                "outcome": judgement.outcome.value,
                "confidence": round(judgement.combined_confidence, 4),
                "candidates": judgement.candidates,
                "correct": judgement.correct,
            }
            for judgement in measurement.judgements
        ],
    }


def _root_and_cascade(measurement: Measurement) -> str:
    """Separate the merges that contaminated a cluster from those that inherited it.

    Generated rather than written by hand, because the distinction is the whole
    argument of §14.3 and a hand-written paragraph goes stale the first time the
    corpus changes. A root error is one whose cluster held a single foreign
    incident at the time; a cascade is a later report finding a cluster that was
    already mixed.
    """
    roots = [
        judgement
        for judgement in measurement.false_merges
        if len({judgement.incident_id, *judgement.false_merge_with}) <= 2
        and len(judgement.false_merge_with) <= 2
    ]
    cascades = len(measurement.false_merges) - len(roots)
    if cascades <= 0:
        return ""
    return (
        f"**Roughly {len(roots)} root error and {cascades} cascades.** Once a cluster holds "
        "two incidents, every later report of either finds a cluster that already contains "
        "both and merges into it correctly by its own lights. This is the mechanism §14.3 "
        "is about: a false merge is not one wrong decision, it is a permanently contaminated "
        "cluster that makes every subsequent decision wrong for free. Cascades are counted "
        "separately on purpose — the citizen whose fourth report vanished into the wrong "
        "incident is no less suppressed for the error having been made earlier.\n"
    )


def _separability(measurement: Measurement) -> str:
    """Whether any merge threshold could have passed the gate.

    The single most useful line in this report when it fails, because it decides
    what kind of problem this is. If the classes separate, the thresholds are
    mistuned and a calibration pass fixes it. If they interleave, the modality
    cannot tell them apart and no amount of tuning will.
    """
    wrong = {judgement.report_id for judgement in measurement.false_merges}
    true_scores = sorted(
        judgement.combined_confidence
        for judgement in measurement.judgements
        if judgement.outcome is DedupOutcome.MERGE and judgement.report_id not in wrong
    )
    false_scores = sorted(judgement.combined_confidence for judgement in measurement.false_merges)
    if not true_scores or not false_scores:
        return ""

    lines = ["### Could any threshold have separated them?\n"]
    lines.append("| | Combined confidence |")
    lines.append("|---|---|")
    lines.append(f"| True-duplicate merges | {', '.join(f'{v:.4f}' for v in true_scores)} |")
    lines.append(f"| False merges | {', '.join(f'{v:.4f}' for v in false_scores)} |")
    lines.append("")
    if min(false_scores) > max(true_scores):
        lines.append(
            f"The classes **separate**: every false merge scored above every true one, so a "
            f"`merge_threshold` between {max(true_scores):.4f} and {min(false_scores):.4f} "
            f"would have passed this gate. That makes this a tuning problem rather than a "
            f"capability one — and it must be tuned on a calibration split, not on this "
            f"measurement.\n"
        )
    else:
        lines.append(
            f"The classes **interleave**: the highest true duplicate ({max(true_scores):.4f}) "
            f"sits above the lowest false merge ({min(false_scores):.4f}). **No value of "
            f"`merge_threshold` separates them.** Raising it to exclude the false merges "
            f"excludes most of the true ones, and the gate would then be met by a system "
            f"that deduplicates nothing.\n"
        )
        lines.append(
            "That is a statement about the modality, not about the thresholds. Two citizens "
            "describing two different potholes on one street write nearly the same sentence, "
            "because the sentence is nearly the same. The text encoder compresses same-domain "
            "civic complaints into a narrow similarity band, and inside that band the distance "
            "between *the same defect* and *another defect of the same kind nearby* is smaller "
            "than the noise.\n"
        )
        lines.append(
            "**The remedy for that is geometric, and it is already applied** — the "
            "per-category radii fitted on the calibration half and listed above. Merges "
            "still interleaving by confidence after it means the radius is not separating "
            "these two incidents either, and the next lever is the image modality: two "
            "photographs of two different potholes are not nearly the same image. Phase 9 "
            "shipped it unmeasured while naming Phase 10 as where the photo corpus had to "
            "arrive, and it is still absent (B-10.1).\n"
        )
    return "\n".join(lines)


def _split_section(
    loaded: corpus_module.Corpus,
    calibration: corpus_module.Corpus,
    holdout: corpus_module.Corpus,
    calibration_measurement: Measurement,
    holdout_measurement: Measurement,
) -> list[str]:
    lines = ["## The split, and which half this number comes from\n"]
    lines.append(
        "The first Phase 10 pass could adopt neither remedy its own diagnosis named, "
        "because the corpus had no held-out split and tuning against the only measurement "
        "available publishes a number about the tuning. It has one now, and **the headline "
        "numbers above are the held-out half** — the half no radius was fitted against.\n"
    )
    lines.append(
        "The unit is the **group**: a set of incidents close enough to be candidates for "
        "one another. Splitting by report would tear an incident in half and destroy the "
        "ground truth; splitting by incident would tear a near-pair in half, leaving the "
        "hard case on neither side, because each half would then hold one lonely incident "
        "with nothing nearby to be confused with. Groups are stratified by (hardness, "
        "category) and ordered inside a stratum by a hash of the corpus id and the group "
        "id, so the assignment is reproducible from the corpus file alone with no seed.\n"
    )
    lines.append("| | Calibration | Held out |")
    lines.append("|---|---:|---:|")
    lines.append(f"| Groups | {len(calibration.groups)} | {len(holdout.groups)} |")
    lines.append(f"| Incidents | {len(calibration.incidents)} | {len(holdout.incidents)} |")
    lines.append(f"| Reports | {len(calibration.reports)} | {len(holdout.reports)} |")
    lines.append(
        f"| Precision | {calibration_measurement.precision:.3f} | "
        f"**{holdout_measurement.precision:.3f}** |"
    )
    lines.append(
        f"| Recall | {calibration_measurement.recall:.3f} | **{holdout_measurement.recall:.3f}** |"
    )
    lines.append(
        f"| False merges | {len(calibration_measurement.false_merges)} | "
        f"**{len(holdout_measurement.false_merges)}** |"
    )
    lines.append("")
    lines.append(
        "Both halves are printed because a held-out number read without its calibration "
        "number beside it hides the case where a fit helped one half and hurt the other.\n"
    )
    lines.append("### Strata\n")
    lines.append("| Hardness / category | Groups |")
    lines.append("|---|---:|")
    for (hardness, category), count in sorted(loaded.counts().items()):
        lines.append(f"| `{hardness}` / `{category}` | {count} |")
    lines.append("")
    lines.append(
        "Hardness says which Stage 1 predicate a group is the hard case for, and the kinds "
        "are kept in separate strata because they are separated by *different* predicates: "
        "a same-category near-pair by the radius, two categories at one spot by the "
        "category predicate, a repaired-and-reopened defect by the time window. Mixing them "
        "would let the split hand all the radius evidence to one side.\n"
    )
    lines.append("**Calibration groups:** " + ", ".join(f"`{g.id}`" for g in calibration.groups))
    lines.append("")
    lines.append("**Held-out groups:** " + ", ".join(f"`{g.id}`" for g in holdout.groups))
    lines.append("")
    return lines


def _fit_section(
    fits: Sequence[calibration_module.CategoryFit],
    fitted: dict[str, float],
    shipped: dict[str, float],
) -> list[str]:
    lines = ["## The fitted radii\n"]
    lines.append(
        "Fitted on the calibration half only, by `nemesis.dedup.calibration`, and "
        "re-derived on every run of this report and compared against what "
        '`policy.baselines` actually ships — otherwise the sentence "fitted on the '
        'calibration half" could quietly become false without any number moving.\n'
    )
    lines.append(
        "`within` is the furthest a report sat from the first report of its own incident, "
        "which is the distance Stage 1 actually compares: a cluster's centroid is seeded "
        "from its first report. `between` is the nearest report of a *different* incident "
        "of the same category, counting only pairs inside the time window — a pair outside "
        "it is already held apart by the time predicate, and a repaired-and-reopened defect "
        "sits at its predecessor's coordinates by definition. The radius is the midpoint.\n"
    )
    lines.append("| Category | `within` | `between` | Radius | Basis |")
    lines.append("|---|---:|---:|---:|---|")
    for item in fits:
        # `:g` rather than `:.0f`: a fitted 19.5 printed as "20" is a different
        # number from the one the baseline ships, and this table is the evidence
        # for that baseline.
        between = "—" if item.between_meters is None else f"{item.between_meters:g} m"
        radius = "default (50 m)" if item.radius_meters is None else f"**{item.radius_meters:g} m**"
        lines.append(
            f"| `{item.category}` | {item.within_meters:g} m | {between} | {radius} | "
            f"{_plural(item.incidents, 'incident')}, {_plural(item.reports, 'report')} |"
        )
    lines.append("")
    for item in fits:
        if item.radius_meters is None:
            lines.append(f"- `{item.category}` keeps the default: {item.reason}.")
    lines.append("")
    lines.append(
        "**No threshold moved.** Every per-category band differs from the default in its "
        "radius and in nothing else. That is the whole point: the first pass showed the "
        "confidence distributions interleave, so a threshold could not have been the fix, "
        "and changing one here would have been the tuning this method exists to avoid.\n"
    )
    if fitted == shipped:
        lines.append(
            f"The baseline ships exactly what the calibration half fits: "
            f"`{json.dumps(shipped, sort_keys=True)}`.\n"
        )
    else:
        lines.append(
            f"⚠️ **The baseline and the fit disagree.** The calibration half fits "
            f"`{json.dumps(fitted, sort_keys=True)}` and the baseline ships "
            f"`{json.dumps(shipped, sort_keys=True)}`. The provenance claim on this page is "
            f"not true until one of the two is corrected, and the gate fails on it.\n"
        )
    return lines


def _as_markdown(
    measurement: Measurement,
    loaded: corpus_module.Corpus,
    *,
    holdout: corpus_module.Corpus,
    calibration: corpus_module.Corpus,
    calibration_measurement: Measurement,
    fits: Sequence[calibration_module.CategoryFit],
    fitted: dict[str, float],
    shipped: dict[str, float],
) -> str:
    lines: list[str] = []
    add = lines.append
    add("# Deduplication — precision, recall and the false-merge count\n")
    add(
        f"**Generated:** {datetime.now(tz=UTC).isoformat()} · **Phase:** 10 · **Owner:** DATA  \n"
        "**Reproduce:** `nem dedup-eval`  \n"
        "**Raw data:** [`dedup-precision-recall.json`](dedup-precision-recall.json)\n"
    )
    add(
        "Phase 10's gate asks for measured precision and recall against a labelled fixture "
        "set of true-duplicate and true-distinct pairs, and for **zero false-positive "
        "merges**. This is that measurement. It is produced by `nemesis.dedup.harness`, "
        "which calls `engine.evaluate` — the same function the pipeline stage calls, "
        "against a real PostGIS and a real pgvector — so the table below describes shipped "
        "behaviour rather than a re-implementation of it.\n"
    )
    add(
        "**Every headline number on this page is the held-out half of the corpus**, "
        "measured against per-category radii fitted on the other half. The split, the fit "
        "and the calibration half's own numbers are below.\n"
    )
    add("---\n")
    add("## What was measured\n")
    add("| | |")
    add("|---|---|")
    add(f"| Corpus | `{measurement.corpus_id}` ({measurement.corpus_hash}) |")
    add("| Measured on | **held-out half** |")
    add(f"| Incidents | {len(holdout.incidents)} of {len(loaded.incidents)} |")
    add(f"| Reports | {len(holdout.reports)} of {len(loaded.reports)} |")
    add("| Modality | `text` |")
    add(f"| Encoder | `{measurement.encoder_id}` |")
    add(f"| Policy | `{measurement.policy_version}` |")
    add("")
    add(loaded.description + "\n")

    add("## Result\n")
    add("| Metric | Value |")
    add("|---|---:|")
    add(f"| **Precision** | **{measurement.precision:.3f}** |")
    add(f"| **Recall** | **{measurement.recall:.3f}** |")
    add(f"| F1 | {measurement.f1:.3f} |")
    add(f"| **False-positive merges** | **{len(measurement.false_merges)}** |")
    add(f"| True positives | {measurement.true_positives} |")
    add(f"| False negatives | {measurement.false_negatives} |")
    add(f"| True negatives | {measurement.true_negatives} |")
    add(f"| Sent to the ambiguous band | {measurement.investigated} |")
    add("")
    add(
        "**Precision is the gate's number and recall is its cost.** §14.3 makes the two "
        "errors incomparable: a false merge tells a citizen their problem is already being "
        "handled when it is not, while a missed merge costs an operator the time to "
        "reconcile two work orders. The engine is tuned so the error it makes is the "
        "second one, and a recall below precision is that tuning working rather than a "
        "defect.\n"
    )

    if measurement.false_merges:
        add("### False merges — the gate has failed\n")
        add("| Report | Merged with reports of |")
        add("|---|---|")
        for judgement in measurement.false_merges:
            add(f"| `{judgement.report_id}` | {', '.join(judgement.false_merge_with)} |")
        add("")
        add(_root_and_cascade(measurement))
        add(_separability(measurement))
    else:
        near_pairs = [
            group.id
            for group in holdout.groups
            if group.hardness is corpus_module.Hardness.NEAR_PAIR
        ]
        add(
            "No report was merged into a cluster containing a report of a different "
            "incident. That is the gate's absolute, and it holds on the half of the corpus "
            "nothing was fitted against.\n"
        )
        if near_pairs:
            # Named from the split rather than written out, so this paragraph
            # cannot survive a change that moves the hard cases to the other half.
            add(
                f"That half carries {len(near_pairs)} same-category near-pair group(s) — "
                + ", ".join(f"`{item}`" for item in near_pairs)
                + " — so the claim is made against the hard cases and not around them.\n"
            )

    lines.extend(_split_section(loaded, calibration, holdout, calibration_measurement, measurement))
    lines.extend(_fit_section(fits, fitted, shipped))

    missed = [
        judgement
        for judgement in measurement.judgements
        if not judgement.correct and not judgement.false_merge_with
    ]
    if missed:
        add("### Missed merges\n")
        add("Reports whose incident was already known and which did not join it.\n")
        add("| Report | Incident | Outcome | Confidence | Candidates |")
        add("|---|---|---|---:|---:|")
        for judgement in missed:
            add(
                f"| `{judgement.report_id}` | `{judgement.incident_id}` | "
                f"{judgement.outcome.value} | {judgement.combined_confidence:.3f} | "
                f"{judgement.candidates} |"
            )
        add("")

    # Pooled over both halves, matching the JSON the gate reads. Latency is a
    # property of the engine rather than of the split, and a p95 over every
    # decision made is worth more than one over half of them.
    latency = _latency(measurement, calibration_measurement)
    p95 = latency["p95"]
    add("## Latency (§27.1)\n")
    add("| Operation | n | p95 | Budget |")
    add("|---|---:|---:|---:|")
    add(
        f"| `evaluate` | {latency['n']} | "
        f"{'n/a' if p95 is None else f'{p95:.1f} ms'} | {BUDGET_MS:.0f} ms |"
    )
    add(
        "\nStage 1 and Stage 2 end to end over both halves, against a database holding "
        "the corpus. It excludes the encoder, which §27.1 budgets under classification "
        "and Phase 9 measures there.\n"
    )

    add("## What this does not establish\n")
    add(
        "- **The image modality is not measured.** Phase 9's F1 report carried this "
        "forward and named Phase 10 as where the photo corpus had to arrive; it has not. "
        "There is still no licence-clean set of photographed civic defects in this "
        "repository, and rendering synthetic street scenes would measure the renderer. "
        "So `image_weight` ships unmeasured, every number here is the text side alone, "
        "and the carried-forward gap is now carried forward again — stated here rather "
        "than quietly dropped, and it is the most significant limitation on this page."
    )
    add(
        "- **The corpus is authored, not field data.** The reports are written in citizen "
        "voice and deliberately not paraphrased from each other, but they were still "
        "written by people who knew which incident each belonged to. A real intake queue "
        "carries misspellings, code-switching, and reports that name two defects at once."
    )
    add(
        "- **The geography is authored too, and the fitted radii inherit that.** The "
        "within-incident jitter was chosen at the scale of handset GPS error in a street "
        "with buildings on both sides, and the between-incident separations at the scale "
        "of real spacing between consecutive sewer chambers, lamp posts and bins — but "
        "neither was surveyed. So what the held-out number establishes is that "
        "per-category geometry is applied correctly and that the text modality's "
        "interleaving no longer decides these cases. It does **not** establish that 20 m "
        "is the right radius for a real city. Only field data settles that, and until it "
        "arrives these radii are a defensible starting point that a tenant may override "
        "and Phase 7's auto-tuner is meant to replace from real merge decisions."
    )
    add(
        "- **The split is small, and so is each half.** Eight groups a side, one per "
        "stratum. That is enough for a fit to be measured somewhere it was not made — "
        "the property the first pass lacked entirely — and not enough for the held-out "
        "number to be stable under resampling, because there is no second draw to check "
        "it against. At this size one report moving changes recall by a visible fraction, "
        "so read precision and the false-merge count as the gate and recall as an "
        "indication."
    )
    add(
        "- **One label encodes a policy decision rather than a physical fact.** The "
        "repaired-and-reopened pothole is counted as two incidents because a fixed defect "
        "that reopens is a new work order, not an addition to a closed one. That is a "
        "defensible rule and it is a rule, not an observation."
    )
    add(
        "- **Zero false merges on this corpus is not zero false merges in production.** "
        "It is the strongest claim a fixture set can support, and the measurement that "
        "matters next is `nemesis_dedup_merge_reversions_total` — operators undoing "
        "merges is the real false-positive rate."
    )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", default=corpus_module.DEFAULT_CORPUS)
    parser.add_argument("--out", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    return asyncio.run(run(args.corpus, args.out))


if __name__ == "__main__":
    sys.exit(main())
