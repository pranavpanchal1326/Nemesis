#!/usr/bin/env python3
"""A lock that has stopped matching pyproject.toml is worse than no lock.

The repository installs its dependencies from two hash-pinned lock files
(`backend/requirements.lock.txt`, `backend/requirements-dev.lock.txt`) in CI and
in the image, and declares them with version floors in
`backend/pyproject.toml`. That arrangement has one failure mode, and it is
silent: somebody adds a dependency, or raises a floor, and does not regenerate
the locks. CI keeps installing the old set, so the build stays green while the
thing it builds is not the thing the code asks for — and the first symptom is an
ImportError in production, or a floor that was raised for a security fix and
never actually applied.

This check is the arithmetic for that. It is standard-library only and offline
by design, for the same reason the other governance checks are (see the CI job's
comment): it has to be able to run on a bare interpreter, before anything is
installed, including in the pre-commit hook that runs before the dependency is
installed anywhere at all.

What it asserts, for each of the two locks:

1.  Every direct requirement in `pyproject.toml` appears in the lock. The base
    lock covers `[project] dependencies`; the dev lock covers those plus
    `[project.optional-dependencies] dev`.
2.  Every pin satisfies the specifier it was declared with — so a raised floor
    fails until the lock is regenerated.
3.  Every pin carries at least one hash. `--require-hashes` makes a hashless
    line a hard install failure, which would be found at build time rather than
    here; this says so earlier and with a better message.
4.  The dev lock agrees with the base lock on every package they share. Two
    locks that disagree mean the suite runs against one set and the API image
    against another, which is the drift this whole arrangement exists to end.

The `ml` extra is deliberately excluded: it is not locked, and `backend/
Dockerfile` states why (torch comes from the CPU wheel index, whose artefacts a
cross-platform hash-pinned lock cannot express).

Exit status is 0 when everything agrees, 1 on the first disagreement, with the
regeneration command in the message.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from typing import Final, NamedTuple

ROOT: Final = Path(__file__).resolve().parent.parent
PYPROJECT: Final = ROOT / "backend" / "pyproject.toml"
BASE_LOCK: Final = ROOT / "backend" / "requirements.lock.txt"
DEV_LOCK: Final = ROOT / "backend" / "requirements-dev.lock.txt"

REGENERATE: Final = (
    "    cd backend\n"
    "    uv pip compile pyproject.toml --python-version 3.12 "
    "--generate-hashes -o requirements.lock.txt\n"
    "    uv pip compile pyproject.toml --extra dev --python-version 3.12 "
    "--generate-hashes -o requirements-dev.lock.txt"
)

# A requirement as pyproject writes it: name, optional extras, specifiers.
# Environment markers are not used in this project's direct dependencies; a
# marker on a line would be carried into `specifier` and parsed as a specifier,
# so it is rejected explicitly rather than silently mis-read.
REQUIREMENT_RE: Final = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:\[(?P<extras>[^\]]*)\])?"
    r"(?P<specifier>.*)$"
)
PIN_RE: Final = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^\s;\\]+)")
HASH_RE: Final = re.compile(r"--hash=")


class Pin(NamedTuple):
    version: str
    hashed: bool


def canonical(name: str) -> str:
    """PEP 503 normalisation: `Pillow`, `pillow` and `types_redis` collide."""
    return re.sub(r"[-_.]+", "-", name).lower()


def release(version: str) -> tuple[int, ...]:
    """The numeric release segment of a PEP 440 version, as a comparable tuple.

    Deliberately shallow: it reads `1.2.3` out of `1.2.3`, `1.2.3b1`,
    `1.2.3.post1` and `0.50b0`, and ignores everything after the digits. That is
    enough for the comparison this check performs — floors declared in
    pyproject are release versions — and a pre-release pin below a floor it
    would otherwise satisfy (`2.0.0rc1` against `>=2.0.0`) reads as equal rather
    than as a violation. Full PEP 440 ordering needs `packaging`, which would
    mean this check could not run on a bare interpreter.
    """
    head = re.match(r"\d+(?:\.\d+)*", version)
    if head is None:
        return ()
    return tuple(int(part) for part in head.group(0).split("."))


def satisfies(version: str, specifier: str) -> bool:
    """Whether `version` satisfies every clause of a comma-separated specifier."""
    for clause in (part.strip() for part in specifier.split(",") if part.strip()):
        match = re.match(r"(==|!=|>=|<=|~=|>|<)\s*(.+)$", clause)
        if match is None:
            return False
        operator, bound_text = match.group(1), match.group(2).strip()
        pinned, bound = release(version), release(bound_text.rstrip("*").rstrip("."))
        if operator == "==":
            if bound_text.endswith("*"):
                if pinned[: len(bound)] != bound:
                    return False
            elif pinned != bound:
                return False
        elif operator == "!=":
            if pinned == bound:
                return False
        elif operator == ">=":
            if pinned < bound:
                return False
        elif operator == "<=":
            if pinned > bound:
                return False
        elif operator == ">":
            if pinned <= bound:
                return False
        elif operator == "<":
            if pinned >= bound:
                return False
        elif operator == "~=":
            # `~=1.4.2` means >=1.4.2, ==1.4.*
            if pinned < bound or pinned[: len(bound) - 1] != bound[: len(bound) - 1]:
                return False
    return True


def read_requirements(raw: list[str], *, source: str) -> dict[str, str]:
    """Map canonical name -> specifier for a pyproject dependency list."""
    requirements: dict[str, str] = {}
    for entry in raw:
        line = entry.split("#", 1)[0].strip()
        if not line:
            continue
        if ";" in line:
            fail(
                f"{source} declares `{line}` with an environment marker. This check does "
                "not parse markers, and a marker on a direct dependency changes what the "
                "lock has to contain — teach the check before adding one."
            )
        match = REQUIREMENT_RE.match(line)
        if match is None:
            fail(f"{source} declares `{line}`, which is not a requirement this check can read.")
        assert match is not None  # for mypy: fail() does not return
        requirements[canonical(match.group("name"))] = match.group("specifier").strip()
    return requirements


def read_lock(path: Path) -> dict[str, Pin]:
    """Map canonical name -> pin for a `uv pip compile --generate-hashes` file."""
    if not path.exists():
        fail(
            f"{path.relative_to(ROOT).as_posix()} does not exist. CI and the image install "
            f"from it, so its absence is a broken build, not a missing convenience:\n{REGENERATE}"
        )
    pins: dict[str, Pin] = {}
    current: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        match = PIN_RE.match(stripped)
        if match is not None and not stripped.startswith("#"):
            current = canonical(match.group("name"))
            pins[current] = Pin(match.group("version"), HASH_RE.search(stripped) is not None)
        elif current is not None and HASH_RE.search(stripped) and not pins[current].hashed:
            pins[current] = Pin(pins[current].version, True)
    return pins


def fail(message: str) -> None:
    print(f"dependency lock check: FAIL\n\n{message}", file=sys.stderr)
    raise SystemExit(1)


def check_lock(
    *,
    label: str,
    path: Path,
    requirements: dict[str, str],
    pins: dict[str, Pin],
) -> None:
    for name, specifier in sorted(requirements.items()):
        pin = pins.get(name)
        if pin is None:
            fail(
                f"{name} is declared in backend/pyproject.toml but is not pinned in "
                f"{path.relative_to(ROOT).as_posix()} ({label}). The lock was not "
                f"regenerated after the dependency was added:\n{REGENERATE}"
            )
        if specifier and not satisfies(pin.version, specifier):
            fail(
                f"{name} is declared as `{name}{specifier}` in backend/pyproject.toml and "
                f"pinned at {pin.version} in {path.relative_to(ROOT).as_posix()} ({label}). "
                "A floor raised without regenerating the lock is a floor that was never "
                f"applied — most of the time it was raised for a reason:\n{REGENERATE}"
            )
    hashless = sorted(name for name, pin in pins.items() if not pin.hashed)
    if hashless:
        fail(
            f"{path.relative_to(ROOT).as_posix()} pins {', '.join(hashless)} with no hash. "
            "Both installs pass --require-hashes, so this fails the build at a much less "
            f"obvious moment:\n{REGENERATE}"
        )


def main() -> int:
    manifest = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    project = manifest["project"]
    base = read_requirements(project["dependencies"], source="backend/pyproject.toml")
    dev_only = read_requirements(
        project["optional-dependencies"]["dev"],
        source="backend/pyproject.toml [dev]",
    )

    base_pins = read_lock(BASE_LOCK)
    dev_pins = read_lock(DEV_LOCK)

    check_lock(label="base", path=BASE_LOCK, requirements=base, pins=base_pins)
    check_lock(label="dev", path=DEV_LOCK, requirements=base | dev_only, pins=dev_pins)

    disagreements = sorted(
        f"{name} {base_pins[name].version} vs {dev_pins[name].version}"
        for name in set(base_pins) & set(dev_pins)
        if base_pins[name].version != dev_pins[name].version
    )
    if disagreements:
        fail(
            "the two locks disagree on a shared package: "
            + "; ".join(disagreements)
            + ".\nThe suite would run against one version set and the API image against "
            f"another, which is the drift the locks exist to end:\n{REGENERATE}"
        )

    print(
        f"dependency lock check: ok — {len(base)} direct + {len(base_pins) - len(base)} "
        f"transitive pinned, {len(dev_only)} dev requirement(s) on top "
        f"({len(dev_pins)} pins), every pin hashed and within its declared range"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
