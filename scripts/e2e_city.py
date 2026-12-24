#!/usr/bin/env python3
"""Provision the city the browser tests run in, and the person who signs in to it.

The specs in ``frontend/tests/`` file reports, open tickets and change
publication settings. They used to do that in the demo city, which ended up
holding more "Golden baseline" reports than anything a visitor would recognise.
This is the city they do it in instead: ``seed_demo.py --bare``, so the same
wards, categories and languages, and no reports but the tests' own.

Kept between runs, unlike the journey's, because the specs only ask that a city
is there; run it again and it says the one you have still answers.

Which city, and the e2e user's password, go to a gitignored file that
``playwright.config.ts`` reads. The password is never printed.

Usage::

    nem e2e-city                 # once per database
    cd frontend && npm run test:e2e
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Final

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed_demo  # noqa: E402
from journey_city import ROOT, account  # noqa: E402

OUTPUT: Final = ROOT / "frontend" / "playwright" / ".auth" / "city.json"
SLUG: Final = "pune-tests"
#: What the console specs need to see every screen they assert on.
ROLES: Final = "tenant_admin,reviewer"


def _recorded() -> dict[str, Any] | None:
    """The city on file, if this database still has it."""
    if not OUTPUT.exists():
        return None
    city = json.loads(OUTPUT.read_text(encoding="utf-8"))
    status, _ = seed_demo._request("GET", f"{seed_demo.BASE}/api/v1/public/{city['slug']}/zones")
    return city if status == 200 else None


def _provision(slug: str) -> str | None:
    """The new city's id, or ``None`` when somebody already has the slug."""
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        status = seed_demo.main(["--slug", slug, "--name", "Pune (browser tests)", "--bare"])
    found = re.search(r"provisioned\.\s+tenant id: ([0-9a-f-]{36})", said.getvalue())
    if found is not None and status == 0:
        return found.group(1)
    if "already exists" in said.getvalue():
        return None
    raise SystemExit(f"{seed_demo.FAIL} '{slug}' was not provisioned\n{said.getvalue()}")


def main() -> int:
    city = _recorded()
    if city is not None:
        sys.stdout.write(f"{seed_demo.OK} '{city['slug']}' is already there for the tests.\n")
        return 0

    slug = SLUG
    tenant = _provision(slug)
    if tenant is None:
        # Taken, by a checkout whose record this one does not have.
        slug = f"{SLUG}-{uuid.uuid4().hex[:8]}"
        tenant = _provision(slug)
    if tenant is None:
        raise SystemExit(f"{seed_demo.FAIL} no city could be provisioned for the tests")

    email = "e2e@example.org"
    record = {
        "slug": slug,
        "tenant": tenant,
        "identifier": email,
        "password": account(tenant, email, ROLES),
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(record, indent=2), encoding="utf-8")
    sys.stdout.write(
        f"{seed_demo.OK} '{slug}' is ready for the browser tests.\n"
        f"     record: {OUTPUT.relative_to(ROOT).as_posix()} (gitignored)\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
