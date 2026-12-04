"""The interpreter a host-side AST check needs, asserted rather than assumed.

Every `check_*.py` in this directory is stdlib-only and parses the backend's
source with `ast`, so that it runs in CI, in pre-commit, and on a laptop with
no container up. That design has one requirement nobody stated until it bit:
**`ast` can only parse syntax the running interpreter understands.**

`backend/pyproject.toml` pins `requires-python = ">=3.12,<3.13"`, and the
backend uses PEP 695 — `type JSONValue = ...` in `events/canonical.py`,
`class Resolved[BodyT: PolicyBody]` in `policy/resolver.py`. On Python 3.11
those files raise `SyntaxError`, and each script then does whatever it decided
to do with a file it could not read:

- `check_tenant_scoping.py` and `check_media_redaction.py` report a finding,
  which is correct behaviour (failing to check is not the same as checking and
  finding nothing) and reads as a code defect that does not exist.
- `check_env_parity.py` treats an unparseable file as a *hit*, so it reports
  that four modules contain a hard-coded `NEMESIS_JWT_SECRET` default. They do
  not. A secret scanner must fail closed, so that is the right rule and the
  wrong conclusion.
- `check_domain_literals.py` warns and continues, which means it silently
  checks less of the codebase than its own summary line claims.

Three different wrong answers to one environment problem. So the environment
problem is detected once, here, before any of them starts: a clear message
naming the interpreter and the version the repository requires beats four
plausible-looking findings that send somebody reading code that is fine.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Final

#: The floor, and the reason. Raise it only alongside `requires-python` in
#: `backend/pyproject.toml` — the point of the constant is that the two agree.
REQUIRED: Final[tuple[int, int]] = (3, 12)

#: Why, named concretely, because "upgrade Python" is advice and this is a
#: diagnosis. Both are PEP 695, which 3.12 introduced.
_REASON: Final = (
    "the backend uses PEP 695 syntax — `type JSONValue = ...` in "
    "nemesis/events/canonical.py and `class Resolved[BodyT: PolicyBody]` in "
    "nemesis/policy/resolver.py — which this interpreter cannot parse"
)


def require(check_name: str) -> None:
    """Exit non-zero with a diagnosis if this interpreter is too old.

    Called at the top of `main()` rather than at import time, so importing a
    check module (which the tests do) never kills the process.
    """
    if sys.version_info >= REQUIRED:
        return
    running = ".".join(str(part) for part in sys.version_info[:3])
    needed = ".".join(str(part) for part in REQUIRED)
    print(
        f"[FAIL] {check_name}: needs Python {needed} or newer and is running {running}.\n"
        f"  This is not a finding about the code: {_REASON}.\n"
        f"  Every module using it would be reported as unreadable, and this check "
        f"fails closed on a module it cannot read — so the output would be a list of "
        f"defects that do not exist.\n"
        f"  Run it with a {needed} interpreter — CI uses {needed} and "
        f"backend/pyproject.toml pins it. The api container is not an alternative: "
        f"it mounts ./backend, so these scripts are not in it.\n"
        f"    py -{needed} scripts/{Path(sys.argv[0]).name}"
    )
    raise SystemExit(1)


__all__ = ["REQUIRED", "require"]
