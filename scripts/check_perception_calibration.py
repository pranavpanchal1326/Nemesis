"""The municipality template ships the text curves the published report measured.

``nem f1`` re-derives the fit with the real encoder and fails when the template
has drifted from it. CI has no model weights, so nothing there would notice a
curve edited by hand, a sentence added to the corpus, or a prompt rewritten: all
three leave ``docs/reports/perception-f1.md`` reading exactly as before, about a
calibration nobody fitted. This compares what is committed with what is
committed, and needs no model:

1. the template's text curves are the ones ``perception-calibration-proposed.json``
   says the last ``nem f1`` fitted;
2. the corpus and the text prompts are the ones that run measured, by fingerprint;
3. that run found no drift.

It cannot tell whether the encoder would still fit those numbers. Only ``nem f1``
can. Standard library only, so it runs with the stack down.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend" / "nemesis"
REPORTS = ROOT / "docs" / "reports"

#: The same two tolerances as ``harness.CURVE_TOLERANCE`` and
#: ``FLOOR_TOLERANCE``, so a report re-measured on another CPU is not a failure
#: here after ``nem f1`` has passed it.
CURVE_TOLERANCE = 1e-4
FLOOR_TOLERANCE = 1e-3

#: Everything in the document except ``provenance``, which carries the date of
#: the run and so differs between two runs that fitted the same numbers.
PROSE = "provenance"


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def corpus_fingerprint(corpus: dict[str, Any]) -> str:
    """``Corpus.fingerprint``, recomputed without importing it."""
    digest = hashlib.sha256()
    digest.update(f"{corpus['corpus_id']}\x00".encode())
    for example in sorted(corpus["examples"], key=lambda item: item["id"]):
        fields = ("id", "category", "locale", "provenance", "text", "image")
        digest.update("\x01".join(example.get(name) or "" for name in fields).encode())
        digest.update(b"\x02")
    return digest.hexdigest()


def prompts_fingerprint(template: dict[str, Any], encoder: str) -> str:
    """``harness.prompts_fingerprint``, recomputed without importing it."""
    digest = hashlib.sha256()
    chosen = [
        item
        for item in template["prompt_sets"]
        if item["encoder"] == encoder and item.get("is_active", True)
    ]
    for item in sorted(chosen, key=lambda item: (item["node_key"], item["locale"])):
        parts = (
            item["node_key"],
            item["locale"],
            "\x02".join(item["prompts"]),
            "\x02".join(item.get("negative_prompts", [])),
        )
        digest.update("\x01".join(parts).encode())
        digest.update(b"\x03")
    return digest.hexdigest()


def text_curves(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The text section as {category: numbers}, its own defaults included."""
    section = dict(body.get("text") or {})
    entries = section.pop("categories", [])
    curves = {
        entry["category"]: {
            key: value for key, value in entry.items() if key not in ("category", PROSE)
        }
        for entry in entries
    }
    curves["(default)"] = section
    return curves


def _same(ours: dict[str, Any] | None, theirs: dict[str, Any] | None) -> bool:
    if ours is None or theirs is None or set(ours) != set(theirs):
        return False
    return all(
        abs(value - theirs[key])
        <= (FLOOR_TOLERANCE if key.endswith("abstain_below") else CURVE_TOLERANCE)
        for key, value in ours.items()
    )


def findings() -> list[str]:
    report = _load(REPORTS / "perception-f1.json")
    proposed = _load(REPORTS / "perception-calibration-proposed.json")
    measured = report["corpus"]
    template = _load(BACKEND / "control_plane" / "templates" / f"{measured['template']}.json")
    corpus = _load(BACKEND / "perception" / "corpora" / f"{measured['id']}.json")

    shipped = next(
        (
            item["body"]
            for item in template.get("policies", [])
            if item["kind"] == "perception_calibration"
        ),
        None,
    )
    if shipped is None:
        return [f"the {measured['template']!r} template ships no perception_calibration document"]

    found: list[str] = []
    ours, theirs = text_curves(shipped), text_curves(proposed)
    for category in sorted(set(ours) | set(theirs)):
        if not _same(ours.get(category), theirs.get(category)):
            found.append(
                f"{category}: the template ships {ours.get(category)}, "
                f"the last nem f1 fitted {theirs.get(category)}"
            )
    if corpus_fingerprint(corpus) != measured["fingerprint"]:
        found.append(f"the {measured['id']} corpus has changed since the report was measured")
    if prompts_fingerprint(template, "text") != measured.get("prompts_fingerprint"):
        found.append("the template's text prompts have changed since the report was measured")
    if not report.get("fit", {}).get("template_matches_fit"):
        found.append("the committed report itself records a drift between template and fit")
    return found


def main() -> int:
    found = findings()
    if not found:
        print("[✓] perception calibration: the template ships the curves the report measured")
        return 0
    print(f"[✗] perception calibration: {len(found)} difference(s)\n")
    for item in found:
        print(f"  {item}")
    print(
        "\n  Run `nem f1`. If it reports FIT DRIFT, copy the text section of\n"
        "  docs/reports/perception-calibration-proposed.json into the template,\n"
        "  bump the template version, and run it again.\n"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
