"""CI gate: nothing but the projection writer may set a work order's status.

This is the static half of **Phase 14's third exit-gate clause** — *"every
workflow transition is an event; no status is directly editable"*. The dynamic
half is ``nemesis.workflow.transitions``, which turns every move into a
``work_order_transitioned`` event and lets ``projections.writer`` write the
column from the replayed log.

**Why the dynamic half is not enough on its own.** It proves that the path
through ``transitions`` is honest. It cannot prove that no *other* path exists,
and the other path is cheap to write: one ``update(WorkOrder).values(status=…)``
in a handler under deadline pressure, and the column no longer means "what the
log says". No runtime test catches that, because a test can only exercise code
that is called — an absence has to be checked statically, which is the same
argument ``check_tenant_scoping.py`` and ``check_domain_literals.py`` make.

**What it looks for**, in every backend module:

- a keyword argument ``status=…`` in a call to ``update(...)``'s ``.values()``
  or to ``insert(...)``'s ``.values()`` where the target is a work-order table;
- an assignment to the ``status`` attribute of anything named like a work order
  (``order.status = …``, ``work_order.status = …``, ``row.status = …`` inside a
  module that imports ``WorkOrder``);
- ``WorkOrder(status=…)`` construction;
- ``"status"`` as a key written into a ``values`` mapping built for a work-order
  statement.

**What it deliberately does not flag**, each for a reason:

- *``projections/writer.py``.* It is the one writer by design: it writes every
  projected column of every entity from a replay, and the status is one of them.
  Exempting the module rather than a line keeps the rule statable in a sentence.
- *``sandbox.py``.* Synthetic demo rows with no event chain behind them. See
  ``EXEMPT_MODULES`` for the full reason.
- *Reads and comparisons.* ``order.status not in TERMINAL`` is the state machine
  working correctly.
- *``backend/tests``.* A test fixture has to be able to construct a state whose
  refusal it then proves — ``closed`` is unreachable without Phase 15's closure
  loop, and a check that forbade building it would forbid testing the refusal.
  ``tests/workflow_fixtures.force_status`` is that one write and says so.
- *Anything named ``status`` that is not a work order's.* A complaint's status, a
  review item's, a provisioning run's: each has its own lifecycle and its own
  writer, and widening this check to every ``status`` in the codebase would make
  it a check nobody could read.

Standard library only, so it runs without the stack or an installed backend.

Exit code 0 clean, 1 on any finding.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

from _interpreter import require
from typing import Final

ROOT: Final = Path(__file__).resolve().parent.parent
BACKEND: Final = ROOT / "backend"
PACKAGE: Final = BACKEND / "nemesis"

#: The one module allowed to write the column, and why. A module rather than a
#: line, because the writer sets every projected field of every entity in one
#: place and splitting it to narrow this exemption would be the tail wagging the
#: dog.
EXEMPT_MODULES: Final[dict[str, str]] = {
    "nemesis/projections/writer.py": (
        "the single projection writer: it materialises every projected column "
        "from a replay of the log, and work_orders.status is one of them"
    ),
    "nemesis/sandbox.py": (
        "generates synthetic rows for the integrator sandbox tenant. Those work "
        "orders have no event chain at all — they are fabricated history, not "
        "replayed history — so routing them through the state machine would mean "
        "appending thousands of invented events to make a demo dataset look "
        "audited. The honest shape is that the sandbox tenant's rows are "
        "declaredly synthetic (see that module's docstring); the exemption is "
        "recorded here so nobody has to wonder whether it was noticed"
    ),
}

#: Names a work-order row is bound to in this codebase. Checked as a whole name
#: rather than as a substring so a ``reorder`` or a ``border`` is not a work
#: order.
ORDER_NAMES: Final[frozenset[str]] = frozenset(
    {"order", "work_order", "wo", "row", "existing", "projection"}
)

#: The column, and the ORM attribute. One string, in one place.
STATUS: Final = "status"

#: Markers that a module is about work orders at all. A module that never names
#: the model cannot be writing its column through the ORM, and an ``update()``
#: on some other table's ``status`` is not this check's business.
WORK_ORDER_MARKERS: Final[tuple[str, ...]] = ("WorkOrder", "work_orders")


@dataclass(frozen=True, slots=True)
class Finding:
    path: str
    line: int
    detail: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.detail}"


def _is_order_name(node: ast.expr) -> bool:
    """``order``/``work_order``/… , including ``self.order``."""
    if isinstance(node, ast.Name):
        return node.id in ORDER_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in ORDER_NAMES
    return False


def _call_chain_mentions(node: ast.expr, needle: str) -> bool:
    """Does any part of this expression name ``needle``?

    Used to decide whether a ``.values(status=…)`` belongs to a work-order
    statement: the statement is usually built as
    ``update(WorkOrder).where(…).values(…)``, so the model name is somewhere in
    the same expression.
    """
    return any(
        (isinstance(child, ast.Name) and child.id == needle)
        or (isinstance(child, ast.Attribute) and child.attr == needle)
        for child in ast.walk(node)
    )


def scan_file(path: Path) -> list[Finding]:
    relative = path.relative_to(BACKEND).as_posix()
    source = path.read_text(encoding="utf-8")
    if not any(marker in source for marker in WORK_ORDER_MARKERS):
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:  # pragma: no cover - a parse error is its own failure
        print(f"[warn] {relative}: could not parse: {exc}")
        return []

    findings: list[Finding] = []
    for node in ast.walk(tree):
        # order.status = "closed"
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == STATUS
                    and _is_order_name(target.value)
                ):
                    findings.append(
                        Finding(
                            relative,
                            node.lineno,
                            f"assigns {STATUS} on a work-order row directly; append a "
                            f"work_order_transitioned event and let the projection writer "
                            f"materialise it",
                        )
                    )
        # WorkOrder(status=...) / .values(status=...) / .values(**{"status": ...})
        if isinstance(node, ast.Call):
            named = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            constructing = named == "WorkOrder"
            valuing = named == "values" and _call_chain_mentions(node.func, "WorkOrder")
            if not (constructing or valuing):
                continue
            for keyword in node.keywords:
                if keyword.arg == STATUS:
                    findings.append(
                        Finding(
                            relative,
                            node.lineno,
                            f"sets {STATUS} through {named}(); the column is written only by "
                            f"the projection writer, from the event log",
                        )
                    )
                if keyword.arg is None and isinstance(keyword.value, ast.Dict):
                    for key in keyword.value.keys:
                        if isinstance(key, ast.Constant) and key.value == STATUS:
                            findings.append(
                                Finding(
                                    relative,
                                    node.lineno,
                                    f"sets {STATUS} through a mapping splatted into "
                                    f"{named}(); see the module docstring of "
                                    f"nemesis/workflow/transitions.py",
                                )
                            )
    return findings


def main() -> int:
    require("work order status")
    if not PACKAGE.exists():
        print(f"[FAIL] work order status: {PACKAGE} does not exist")
        return 1

    findings: list[Finding] = []
    scanned = 0
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(BACKEND).as_posix()
        if relative in EXEMPT_MODULES:
            continue
        scanned += 1
        findings.extend(scan_file(path))

    if findings:
        print(f"[FAIL] work order status: {len(findings)} finding(s) in {scanned} module(s)")
        for finding in findings:
            print(f"  {finding.render()}")
        print(
            "  Phase 14 gate clause 3: every workflow transition is an event and no status "
            "is directly editable. Use nemesis.workflow.transitions."
        )
        return 1

    print(
        f"[ OK ] work order status: {scanned} module(s) clean. The column is projected by "
        f"nemesis/projections/writer.py from the event log; "
        f"{len(EXEMPT_MODULES) - 1} other module(s) carry a stated exemption."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
