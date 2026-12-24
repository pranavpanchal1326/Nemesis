#!/usr/bin/env python3
"""Provision a city the D1 journey can run in, and the three people who work it.

`frontend/tests/journey.spec.ts` walks one report from a resident's phone to the
public record. The demo city cannot host that walk: it has no routing rules, so
no report there ever becomes a work order. That is the correct answer for a city
that wrote none (`RoutingRules` has no fallback destination, on purpose), and it
makes the demo the wrong place to ask the question.

So this provisions a **new** city per run, over HTTP, through the same control
plane every tenant comes from. New rather than reused because the journey asserts
on *the* work order, and because a second run filing the same photograph into the
same city is, correctly, flagged as a duplicate.

What it writes is a city's own configuration (wards, categories, a contractor,
routing rules) and three accounts with one role each. It creates no report, no
work order and no verdict: those are what the journey is there to watch happen.

The credentials go to a gitignored file and are never printed.

Usage::

    nem journey                               # a fresh city, then the browser test
    python scripts/journey_city.py            # only the city
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Final

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed_demo  # noqa: E402

ROOT: Final = Path(__file__).resolve().parent.parent
#: `frontend/playwright/` is gitignored: it already holds live session cookies.
OUTPUT: Final = ROOT / "frontend" / "playwright" / ".auth" / "journey.json"

#: One role each, from the shipped library. Three people rather than one with
#: three roles, because the gate is that the loop crosses *hands*: whoever
#: assigns the job is not who does it, and neither is who accepts it.
PEOPLE: Final[dict[str, str]] = {
    "head": "department_head",
    "crew": "field_staff",
    "officer": "zone_officer",
}

#: `playwright.config.ts` starts the front end here.
TEST_PORT: Final = 3210

ROUTING: Final[dict[str, Any]] = {
    "rules": [
        {
            "rule_id": "roads",
            "display_name": "Potholes and footpaths go to Roads",
            "condition": "category in ('roads.pothole', 'roads.footpath')",
            "department_code": "PWD-ROADS",
        }
    ]
}


def _activate_routing(headers: dict[str, str]) -> None:
    """Draft, review, approve, activate: the lifecycle every policy takes."""
    base = f"{seed_demo.CONTROL_PLANE}/policies/routing_rules"
    reason = "The D1 journey needs its reports to reach a department."
    status, body = seed_demo._request(
        "POST", base, headers=headers, body={"body": ROUTING, "change_reason": reason}
    )
    if status != 201 or not isinstance(body, dict):
        raise SystemExit(f"{seed_demo.FAIL} routing rules refused - {status}: {body}")
    for verb in ("submit", "approve", "activate"):
        status, answer = seed_demo._request(
            "POST", f"{base}/{body['revision']}/{verb}", headers=headers, body={"reason": reason}
        )
        if status != 200:
            raise SystemExit(f"{seed_demo.FAIL} routing rules {verb} - {status}: {answer}")


#: Whoever the journey assigns the job to is a firm on the register, and the
#: field app lists a person the jobs of the firm they belong to (ADR-0083).
OF_THE_FIRM: Final = {"crew"}


def _account(tenant: str, email: str, role: str, firm: str = "") -> str:
    """A console user, by the one path that makes them. Returns the password."""
    result = subprocess.run(  # noqa: S603 - fixed argv into this repo's own script
        [
            sys.executable,
            str(ROOT / "scripts" / "console_operator.py"),
            *("--tenant", tenant, "--email", email, "--roles", role, "--contractor", firm),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    for line in result.stdout.splitlines():
        if line.strip().startswith("password:"):
            return line.split(":", 1)[1].strip()
    raise SystemExit(f"{seed_demo.FAIL} no account for {role}: {result.stderr.strip()}")


def _port_is_free(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _walk(tenant: str, extra: list[str]) -> int:
    """Run the browser test against a front end that serves this city."""
    npx = shutil.which("npx")
    if npx is None:
        sys.stderr.write(f"{seed_demo.FAIL} npx is not on PATH; install Node first\n")
        return 1
    # Playwright would reuse whatever is already there, and a front end serving
    # another city refuses all three sign-ins with nothing to say why.
    if not _port_is_free(TEST_PORT):
        sys.stderr.write(
            f"{seed_demo.FAIL} something is already serving port {TEST_PORT}. Stop it, so the "
            f"test can start a front end that serves this city.\n"
        )
        return 1
    environment = {
        **os.environ,
        "NEMESIS_API_URL": seed_demo.BASE,
        "NEMESIS_TENANT_ID": tenant,
        "NEMESIS_CONSOLE_SECRET": secrets.token_hex(32),
        "NEMESIS_JOURNEY": "1",
    }
    return subprocess.run(  # noqa: S603 - fixed argv into this repo's own test
        [npx, "playwright", "test", "tests/journey.spec.ts", *extra],
        cwd=ROOT / "frontend",
        env=environment,
        check=False,
    ).returncode


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--run", action="store_true", help="then run the browser test")
    args, extra = parser.parse_known_args(argv)

    slug = f"journey-{uuid.uuid4().hex[:8]}"
    # Read from the seeder's own words. No endpoint turns a slug into a tenant id,
    # deliberately (`seed_demo._tenant_id`), and the seeder is told it once.
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        status = seed_demo.main(["--slug", slug, "--name", "Journey City"])
    found = re.search(r"tenant id: ([0-9a-f-]{36})", said.getvalue())
    if status != 0 or found is None:
        sys.stderr.write(f"{seed_demo.FAIL} '{slug}' was not provisioned\n{said.getvalue()}\n")
        return 1
    tenant = found.group(1)

    token = os.environ.get("NEMESIS_CONTROL_PLANE_TOKEN", seed_demo.DEFAULT_TOKEN)
    _activate_routing({seed_demo.TOKEN_HEADER: token, seed_demo.TENANT_HEADER: tenant})

    people = {}
    for name, role in PEOPLE.items():
        email = f"{name}@{slug}.example.org"
        people[name] = {
            "identifier": email,
            "password": _account(
                tenant,
                email,
                role,
                seed_demo.DEMO_CONTRACTOR["registration_id"] if name in OF_THE_FIRM else "",
            ),
            "role": role,
        }

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(
        json.dumps({"slug": slug, "tenant": tenant, "people": people}, indent=2), encoding="utf-8"
    )
    sys.stdout.write(
        f"{seed_demo.OK} '{slug}' has routing rules and three accounts "
        f"({', '.join(PEOPLE.values())}).\n"
        f"     tenant id: {tenant}\n"
        f"     credentials: {OUTPUT.relative_to(ROOT).as_posix()} (gitignored)\n"
    )
    sys.stdout.flush()
    return _walk(tenant, extra) if args.run else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
