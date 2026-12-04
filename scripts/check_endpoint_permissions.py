#!/usr/bin/env python3
"""CI gate: every endpoint declares a permission, or declares that it is public.

This is the Phase 13 exit-gate clause *"adding an endpoint without a declared
permission fails CI"*, executed. It is the same shape as
``check_tenant_scoping.py`` and for the same reason: standard library only, AST
only, no stack, no installed backend. A check that needs a database to tell you
the code is wrong gets skipped on the day it matters.

**The three rules.**

1. **Every route declares.** A route decorator must carry
   ``dependencies=[...]`` containing exactly one of ``requires("perm")``,
   ``requires_or_control_plane_token("perm")``, or ``public()``. The absence of
   a declaration is indistinguishable from forgetting one, which is why
   ``public()`` exists as a marker with no behaviour: being open becomes a
   decision somebody wrote down.

2. **The permission is real.** The string is checked against the registry in
   ``nemesis/identity/permissions.py``, read from *its* AST. A typo would
   otherwise be a role that silently permits nothing, discovered by an officer
   who cannot do their job.

3. **A scopable permission is narrowed in the handler.** ``requires`` only
   proves the caller holds the permission *somewhere* — ``api.identity_deps``
   explains the two-stage design. So a route whose declared permission has a
   resource kind must call ``authorize`` or ``visible`` in its body. Without
   this rule the gate clause about department A and department B would be
   unenforced: a handler could declare ``review:read`` and then return any row
   the caller named.

   **Rule 3 follows one level of indirection, and verifies it rather than
   trusting it.** A router with eight routes that each load a row, describe it
   and decide would be eight copies of the same six lines, and the copy somebody
   writes in a hurry is the one that loads the row and forgets the decision — so
   ``api.v1.work_orders`` has a ``_load_authorized`` helper. This check
   therefore counts a call to a helper *defined in the same module* that itself
   calls ``authorize`` or ``visible``. One level only, and the helper's own body
   is read: a name that sounds like it authorises but does not is still a
   finding, which is the property that makes the indirection safe to allow.

   **Rule 3 has an exemption table, with a reason per route.** Exactly one route
   in this repository declares a scopable permission and deliberately answers
   tenant-wide — the §15.3 assignment-distribution report, whose whole purpose is
   a pattern that is invisible if you already have to know which ward to look
   in. It is listed in ``TENANT_WIDE_READS`` below with its argument, so "this
   one is broader than its permission suggests" is a reviewed line rather than a
   quietly missing call.

   Rule 3 does not apply to ``requires_or_control_plane_token``: that path can
   arrive with no principal at all (the deprecated Phase 5 shared secret), so
   there is nothing to narrow against. The dual path is itself the finding —
   ADR-0066 removes it — and it is counted and reported as a deprecation so the
   number cannot quietly grow.

Exit code 0 clean, 1 on any finding.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

from _interpreter import require

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
API = BACKEND / "nemesis" / "api"
PERMISSIONS_MODULE = BACKEND / "nemesis" / "identity" / "permissions.py"

#: The HTTP verbs a router decorator can name. ``websocket`` is included: the
#: §26.3 socket is an endpoint that streams pipeline events, and an endpoint
#: that is exempt from this check by virtue of its transport is the gap
#: somebody would eventually move a read into.
ROUTE_DECORATORS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "websocket"}
)

#: The five ways a route may declare its posture. Each is a factory in
#: ``api.identity_deps`` and each means something different:
#: ``requires`` (a permission), ``requires_or_control_plane_token`` (the same,
#: plus the deprecated Phase 5 shared secret), ``authenticated`` (a session,
#: where the subject is the caller themself), ``machine`` (an API key with a
#: scope), ``public`` (deliberately open).
DECLARATION_CALLS = frozenset(
    {
        "requires",
        "requires_or_control_plane_token",
        "authenticated",
        "machine",
        "public",
    }
)

#: Declarations that carry no permission string, so rules 2 and 3 do not apply.
PERMISSIONLESS_CALLS = frozenset({"public", "authenticated", "machine"})

#: Calls in a handler body that count as narrowing. ``authorize`` answers "may
#: I touch this row"; ``visible`` answers "which rows exist for me". Both are
#: ``identity.decisions``; a handler that calls neither has not narrowed.
NARROWING_CALLS = frozenset({"authorize", "visible", "apply_complaint_visibility"})

#: Routes that declare a scopable permission and answer tenant-wide on purpose,
#: with the reason. Keyed ``module::function`` so the entry cannot drift onto a
#: different route by being renamed, and read in review — the same discipline
#: ``check_surface_traceability.UNSURFACED`` uses.
#:
#: A new line here needs the argument for why a narrower answer would be the
#: wrong product, not why narrowing was inconvenient.
TENANT_WIDE_READS: dict[str, str] = {
    "v1/work_orders.py::assignment_distribution": (
        "the §15.3/§17 favouritism surface. The report is read from the event log, "
        "where an assignment carries the assignee and the rank and not the department "
        "— and a concentration pattern you can only see if you already know which ward "
        "to look in is not an audit. It exposes contractor names and assignment counts "
        "tenant-wide and no citizen data; docs/PHASES.md carries it as Phase 14's open "
        "clause, with Phase 23's warehouse as the place a per-department cut belongs"
    ),
}


@dataclass(frozen=True, slots=True)
class Finding:
    path: Path
    lineno: int
    message: str

    def render(self) -> str:
        return f"{self.path.relative_to(ROOT).as_posix()}:{self.lineno}: {self.message}"


def declared_permissions() -> dict[str, str | None]:
    """``{name: resource_kind}`` read from the registry's AST.

    Parsed rather than imported, for the reason the module docstring gives. The
    registry is a call to ``_declare`` with ``Permission(...)`` arguments, which
    is a shape an AST walk can read exactly — and that shape is load-bearing, so
    ``identity.permissions`` says so in its own docstring.
    """
    tree = ast.parse(PERMISSIONS_MODULE.read_text(encoding="utf-8-sig"))
    constants: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                constants[node.target.id] = node.value.value

    found: dict[str, str | None] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _callee(node) == "Permission"):
            continue
        name: str | None = None
        kind: str | None = None
        for keyword in node.keywords:
            if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                name = str(keyword.value.value)
            if keyword.arg == "resource_kind":
                kind = _resolve_kind(keyword.value, constants)
        if name is not None:
            found[name] = kind
    return found


def _resolve_kind(node: ast.expr, constants: dict[str, str]) -> str | None:
    """``KIND_COMPLAINT`` -> ``"complaint"``; ``None`` -> ``None``."""
    if isinstance(node, ast.Constant):
        return None if node.value is None else str(node.value)
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _callee(node: ast.Call) -> str:
    """The function name a call names, ignoring the module path."""
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _is_route_decorator(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ROUTE_DECORATORS
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id.endswith("router")
    )


def _declarations(decorator: ast.Call) -> list[tuple[str, str | None]]:
    """``[(call_name, permission_or_None)]`` from ``dependencies=[...]``."""
    found: list[tuple[str, str | None]] = []
    for keyword in decorator.keywords:
        if keyword.arg != "dependencies" or not isinstance(keyword.value, ast.List):
            continue
        for element in keyword.value.elts:
            # `Depends(requires("x"))` — unwrap one layer.
            inner = element
            if isinstance(inner, ast.Call) and _callee(inner) == "Depends" and inner.args:
                inner = inner.args[0]
            if not isinstance(inner, ast.Call):
                continue
            name = _callee(inner)
            if name not in DECLARATION_CALLS:
                continue
            permission: str | None = None
            if inner.args and isinstance(inner.args[0], ast.Constant):
                permission = str(inner.args[0].value)
            found.append((name, permission))
    return found


def _calls(handler: ast.AsyncFunctionDef | ast.FunctionDef) -> set[str]:
    """Every callee name in a function body, however it was spelled."""
    return {_callee(node) for node in ast.walk(handler) if isinstance(node, ast.Call)}


def _module_functions(tree: ast.Module) -> dict[str, ast.AsyncFunctionDef | ast.FunctionDef]:
    """Top-level functions of one module, by name.

    Top-level only. A nested closure cannot be the shared helper this is for,
    and walking into one would let a function defined *inside a handler* vouch
    for that handler — which is circular.
    """
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
    }


def _handler_narrows(
    handler: ast.AsyncFunctionDef | ast.FunctionDef,
    *,
    helpers: dict[str, ast.AsyncFunctionDef | ast.FunctionDef],
) -> bool:
    """Whether the handler narrows, directly or through one verified helper.

    See rule 3 in the module docstring. The helper's own body is read, so the
    chain is proved rather than assumed from a name — and the recursion is one
    level deep deliberately: a helper that calls a helper that calls a helper is
    an authorization path nobody can follow in review, which is the thing this
    check exists to prevent.
    """
    called = _calls(handler)
    if called & NARROWING_CALLS:
        return True
    return any(
        name in helpers and (_calls(helpers[name]) & NARROWING_CALLS)
        for name in called
    )


def scan_file(path: Path, *, registry: dict[str, str | None]) -> tuple[list[Finding], int, int]:
    """``(findings, routes_seen, deprecated_dual_paths)``."""
    source = path.read_text(encoding="utf-8-sig")
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:  # pragma: no cover — lint fails first
        return [Finding(path, exc.lineno or 1, f"could not parse: {exc.msg}")], 0, 0

    findings: list[Finding] = []
    routes = 0
    deprecated = 0
    helpers = _module_functions(tree)

    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            continue
        route_decorators = [
            decorator for decorator in node.decorator_list if _is_route_decorator(decorator)
        ]
        if not route_decorators:
            continue
        routes += len(route_decorators)

        for decorator in route_decorators:
            assert isinstance(decorator, ast.Call)
            declarations = _declarations(decorator)
            if not declarations:
                findings.append(
                    Finding(
                        path,
                        decorator.lineno,
                        f"route '{node.name}' declares no permission. Add "
                        f"dependencies=[Depends(requires('<permission>'))], or "
                        f"dependencies=[Depends(public())] if it is deliberately open",
                    )
                )
                continue
            if len(declarations) > 1:
                findings.append(
                    Finding(
                        path,
                        decorator.lineno,
                        f"route '{node.name}' declares {len(declarations)} permissions; "
                        f"one route, one declaration — two means a reader cannot tell "
                        f"which one is enforced",
                    )
                )
                continue

            call_name, permission = declarations[0]
            if call_name in PERMISSIONLESS_CALLS:
                continue
            if permission is None:
                findings.append(
                    Finding(
                        path,
                        decorator.lineno,
                        f"route '{node.name}' declares {call_name}() with no literal "
                        f"permission; this check reads the source, so a computed "
                        f"permission is one nobody can verify",
                    )
                )
                continue
            if permission not in registry:
                findings.append(
                    Finding(
                        path,
                        decorator.lineno,
                        f"route '{node.name}' declares unknown permission "
                        f"'{permission}'. Declared permissions live in "
                        f"nemesis/identity/permissions.py",
                    )
                )
                continue
            if call_name == "requires_or_control_plane_token":
                deprecated += 1
                continue
            exemption_key = f"{path.relative_to(API).as_posix()}::{node.name}"
            if exemption_key in TENANT_WIDE_READS:
                continue
            if registry[permission] is not None and not _handler_narrows(node, helpers=helpers):
                findings.append(
                    Finding(
                        path,
                        node.lineno,
                        f"route '{node.name}' declares the scopable permission "
                        f"'{permission}' and never narrows it. requires() only proves "
                        f"the caller holds it *somewhere*; call decisions.authorize() "
                        f"with the loaded resource, or decisions.visible() for a list",
                    )
                )

    return findings, routes, deprecated


def main() -> int:
    require("endpoint permissions")
    registry = declared_permissions()
    if not registry:
        print(
            "[FAIL] endpoint permissions: read zero permissions from "
            f"{PERMISSIONS_MODULE.relative_to(ROOT).as_posix()} — the check would "
            "pass everything"
        )
        return 1

    findings: list[Finding] = []
    routes = 0
    deprecated = 0
    modules = 0
    for path in sorted(API.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        file_findings, file_routes, file_deprecated = scan_file(path, registry=registry)
        if file_routes:
            modules += 1
        findings.extend(file_findings)
        routes += file_routes
        deprecated += file_deprecated

    if not routes:
        print("[FAIL] endpoint permissions: found no routes at all — the scan is broken")
        return 1

    if findings:
        print(f"[FAIL] endpoint permissions: {len(findings)} finding(s) across {routes} route(s)")
        for finding in findings:
            print(f"  {finding.render()}")
        return 1

    note = (
        f", {deprecated} still accepting the deprecated control-plane token (ADR-0066)"
        if deprecated
        else ""
    )
    print(
        f"[ OK ] endpoint permissions: {routes} route(s) in {modules} module(s) declared "
        f"against {len(registry)} permission(s){note}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
