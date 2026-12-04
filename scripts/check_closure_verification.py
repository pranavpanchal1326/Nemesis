"""CI gate: the §21.2 closure verdict has one author, and no back door.

This is the static half of **Phase 15's exit gate**. The dynamic half is
``nemesis.closure.verification``, which measures a before/after pair, decides
the verdict itself, and appends ``ssim_verification_completed``; and
``nemesis.workflow.transitions``, which refuses ``close`` unless the projected
verdict passes. Both are exercised by tests, and both tests prove only that the
*honest* path is honest.

**The three ways a verified closure stops meaning anything**, none of which a
runtime test can rule out, because a test can only run code that is called:

1. *A second appender.* Somewhere else appends
   ``ssim_verification_completed`` with ``passed: true`` — a backfill script, a
   sandbox seeder, an "admin override" endpoint. The event log is then
   self-consistent and says a repair was verified that nobody compared. Clause 1
   of the gate ("a closure cannot reach ``resolved`` without a passing SSIM
   delta, enforced in the state machine, not the UI") is satisfied to the
   letter and worthless.
2. *A second writer of the verdict columns.* ``ssim_passed`` and
   ``perceptual_hash_matched`` are read by ``transitions`` through
   ``domain.lifecycle.closure_verification_passed``. One
   ``update(WorkOrder).values(ssim_passed=True)`` and the state machine's gate
   opens without an event behind it — the same hole
   ``check_work_order_status.py`` closes for ``status``, which is why this check
   is shaped like that one.
3. *A priority coupling on the streak.* §21.3's resolution streak ships as a
   number a citizen can see and deliberately **not** as a queue lever
   (``nemesis/closure/streaks.py`` makes that argument: the streak is keyed on a
   self-asserted, resettable device fingerprint, so a streak that moved a report
   up the queue would be the §11.3 fraud surface with a leaderboard attached).
   That refusal is one import away from being undone by somebody who reads it
   as an oversight rather than a decision, so it is asserted here instead of
   trusted.

**Why the event rule is written against ``event_type=``** rather than against
the bare string. ``events/catalog.py`` registers each type by name,
``projections/handlers.py`` subscribes to it by name, ``realtime/envelope.py``
maps it to a socket frame, and ``api/v1/work_orders.py`` happens to return
``"citizen_confirmed"`` as an API enum value. All four are correct and none of
them appends anything. Matching the keyword that ``EventStore.append`` actually
takes distinguishes the one shape that matters from the four that do not, with
no exemption list to keep honest. A ``**payload`` splat is matched too, through
the dict-literal case; a caller that built the keyword dynamically would evade
this, and that is stated rather than papered over — the check raises the cost of
the back door, it does not make it impossible.

Standard library only, so it runs without the stack or an installed backend.

Exit code 0 clean, 1 on any finding.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from _interpreter import require

ROOT: Final = Path(__file__).resolve().parent.parent
BACKEND: Final = ROOT / "backend"
PACKAGE: Final = BACKEND / "nemesis"

#: Closure event type → the one module allowed to append it. One owner each,
#: and the split between them is not arbitrary: ``reports.py`` owns the
#: complaint-side event because ``workflow.transitions`` must also record a
#: department's own ``close``, and an appender living in ``verification`` (which
#: imports ``transitions``) would be an import cycle. See that module's
#: docstring.
EVENT_OWNERS: Final[dict[str, str]] = {
    "ssim_verification_completed": "nemesis/closure/verification.py",
    "citizen_confirmation_requested": "nemesis/closure/confirmation.py",
    "citizen_confirmed": "nemesis/closure/confirmation.py",
    "citizen_disputed": "nemesis/closure/confirmation.py",
    "complaint_closure_recorded": "nemesis/closure/reports.py",
}

#: The projected columns the state machine's gate reads, and the one module
#: allowed to write them. A module rather than a line, for the reason
#: ``check_work_order_status.py`` gives: the writer materialises every projected
#: column of every entity in one place from a replay of the log.
VERDICT_COLUMNS: Final[frozenset[str]] = frozenset(
    {"ssim_passed", "perceptual_hash_matched", "perceptual_distance", "auto_confirmed"}
)
COLUMN_WRITER: Final = "nemesis/projections/writer.py"

#: The one module allowed to put those keys into a projection's state dict: the
#: projector that replays the events which carry them.
STATE_WRITER: Final = "nemesis/projections/handlers.py"

#: Modules that decide what gets worked on first. None of them may read the
#: §21.3 streak. Listed by prefix so a new file under ``severity/`` or ``sla/``
#: is covered the day it is added rather than the day somebody remembers this
#: check exists.
PRIORITY_PREFIXES: Final[tuple[str, ...]] = (
    "nemesis/severity/",
    "nemesis/sla/",
    "nemesis/routing/",
    "nemesis/workflow/queue.py",
    "nemesis/workflow/assignment.py",
    "nemesis/workflow/distribution.py",
)
STREAK_MODULE: Final = "nemesis.closure.streaks"

#: Call names whose keywords are column writes. ``values`` covers both
#: ``update(...).values(...)`` and ``insert(...).values(...)``; ``WorkOrder``
#: covers ORM construction.
COLUMN_WRITING_CALLS: Final[frozenset[str]] = frozenset({"values", "WorkOrder"})


@dataclass(frozen=True, slots=True)
class Finding:
    path: str
    line: int
    detail: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.detail}"


def _literal(node: ast.expr | None) -> str | None:
    """The string this expression is, or ``None`` if it is not a string literal."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _called_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


#: The name a projector binds its state dict to, throughout ``handlers.py``.
#: Checked by name because the alternative — flagging every subscript whose key
#: happens to be a verdict column — flags ``payload["auto_confirmed"] = …`` in
#: ``closure/reports.py``, which is building the *event* that carries the fact
#: and is the correct way to record it. An event payload and a projection state
#: dict share the key on purpose; only one of them is a cache.
STATE_NAMES: Final[frozenset[str]] = frozenset({"state", "projected", "values"})


def _state_key(node: ast.expr) -> str | None:
    """``state["ssim_passed"]`` → ``"ssim_passed"``; anything else → ``None``."""
    if not isinstance(node, ast.Subscript):
        return None
    base = node.value
    name = (
        base.id
        if isinstance(base, ast.Name)
        else base.attr
        if isinstance(base, ast.Attribute)
        else ""
    )
    if name not in STATE_NAMES:
        return None
    return _literal(node.slice)


def _check_events(relative: str, tree: ast.AST) -> list[Finding]:
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "event_type":
                    name = _literal(keyword.value)
                    owner = EVENT_OWNERS.get(name or "")
                    if owner is not None and owner != relative:
                        findings.append(
                            Finding(
                                relative,
                                node.lineno,
                                f"appends {name!r}; that event is appended only by "
                                f"{owner}. A second appender makes a verified closure "
                                f"a claim rather than a measurement",
                            )
                        )
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if _literal(key) != "event_type":
                    continue
                name = _literal(value)
                owner = EVENT_OWNERS.get(name or "")
                if owner is not None and owner != relative:
                    findings.append(
                        Finding(
                            relative,
                            node.lineno,
                            f"builds an append payload for {name!r}; that event is "
                            f"appended only by {owner}",
                        )
                    )
    return findings


def _check_columns(relative: str, tree: ast.AST) -> list[Finding]:
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr in VERDICT_COLUMNS:
                    if relative != COLUMN_WRITER:
                        findings.append(
                            Finding(
                                relative,
                                node.lineno,
                                f"assigns {target.attr} on a row directly; the column is "
                                f"written only by {COLUMN_WRITER}, from a replay of the "
                                f"event log. This is Phase 15 gate clause 1's back door",
                            )
                        )
                key = _state_key(target)
                if key in VERDICT_COLUMNS and relative != STATE_WRITER:
                    findings.append(
                        Finding(
                            relative,
                            node.lineno,
                            f"writes the {key!r} projection key; it is set only by the "
                            f"projector in {STATE_WRITER}, from the event that carries it",
                        )
                    )
        if isinstance(node, ast.Call) and _called_name(node) in COLUMN_WRITING_CALLS:
            if relative == COLUMN_WRITER:
                continue
            for keyword in node.keywords:
                if keyword.arg in VERDICT_COLUMNS:
                    findings.append(
                        Finding(
                            relative,
                            node.lineno,
                            f"sets {keyword.arg} through {_called_name(node)}(); the "
                            f"column is written only by {COLUMN_WRITER}",
                        )
                    )
                if keyword.arg is None and isinstance(keyword.value, ast.Dict):
                    for key in keyword.value.keys:
                        name = _literal(key)
                        if name in VERDICT_COLUMNS:
                            findings.append(
                                Finding(
                                    relative,
                                    node.lineno,
                                    f"sets {name} through a mapping splatted into "
                                    f"{_called_name(node)}(); see {COLUMN_WRITER}",
                                )
                            )
    return findings


def _check_streak(relative: str, tree: ast.AST) -> list[Finding]:
    if not relative.startswith(PRIORITY_PREFIXES):
        return []
    findings: list[Finding] = []
    for node in ast.walk(tree):
        imported: str | None = None
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == STREAK_MODULE:
                    imported = alias.name
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == STREAK_MODULE:
                imported = module
            elif module == "nemesis.closure" and any(a.name == "streaks" for a in node.names):
                imported = STREAK_MODULE
        if imported is not None:
            findings.append(
                Finding(
                    relative,
                    node.lineno,
                    f"imports {STREAK_MODULE} into a module that decides what gets "
                    f"worked on first. §21.3's streak is a number the citizen sees and "
                    f"deliberately not a queue lever — it is keyed on a resettable, "
                    f"self-asserted device fingerprint, so a streak that moved a report "
                    f"up the queue would be §11.3's fraud surface with a leaderboard "
                    f"attached. See nemesis/closure/streaks.py",
                )
            )
    return findings


def scan_file(path: Path) -> list[Finding]:
    relative = path.relative_to(BACKEND).as_posix()
    source = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:  # pragma: no cover - a parse error is its own failure
        return [Finding(relative, exc.lineno or 0, f"could not be parsed: {exc.msg}")]
    return [
        *_check_events(relative, tree),
        *_check_columns(relative, tree),
        *_check_streak(relative, tree),
    ]


def main() -> int:
    require("closure verification")
    if not PACKAGE.exists():
        print(f"[FAIL] closure verification: {PACKAGE} does not exist")
        return 1

    findings: list[Finding] = []
    scanned = 0
    for path in sorted(PACKAGE.rglob("*.py")):
        scanned += 1
        findings.extend(scan_file(path))

    if findings:
        print(f"[FAIL] closure verification: {len(findings)} finding(s) in {scanned} module(s)")
        for finding in findings:
            print(f"  {finding.render()}")
        print(
            "  Phase 15 gate: a closure cannot reach resolved without a passing SSIM "
            "delta, enforced in the state machine. Use nemesis.closure.verification."
        )
        return 1

    print(
        f"[ OK ] closure verification: {scanned} module(s) clean. "
        f"{len(EVENT_OWNERS)} closure event type(s) have one appender each, "
        f"{len(VERDICT_COLUMNS)} verdict column(s) are written only by {COLUMN_WRITER}, "
        f"and no module under {len(PRIORITY_PREFIXES)} prioritising path(s) reads "
        f"{STREAK_MODULE}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
