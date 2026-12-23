#!/usr/bin/env python3
"""Link a photograph already in the city to a work order, as the crew member.

**This stands in for a screen that does not exist.** A crew can photograph a
finished repair at `/field` and it reaches the city, blurred like any other
photograph. Nothing then says which job it is evidence for: `POST /work-orders/
{id}/milestones` is the call that does, and no screen makes it, because the field
app cannot list anybody's jobs yet. So the D1 journey cannot do this one step
through the UI, and `frontend/tests/journey.spec.ts` says so where it calls this.

The milestone is recorded over HTTP with the crew member's own token, so the
permission check is the real one. The one thing read behind the API is the
redacted copy's address, which no response publishes outside the review queue.

Usage::

    python scripts/field_evidence.py --work-order ID --stage start --complaint ID
    python scripts/field_evidence.py --work-order ID --stage complete --complaint ID
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import journey_city  # noqa: E402
import seed_demo  # noqa: E402

#: Redaction is one stage on a CPU worker; this is several times what it takes.
REDACTION_SECONDS = 60


def _redacted_address(complaint: str) -> str:
    """The blurred copy's sha256, once the redaction stage has written it."""
    statement = (
        "select redacted_sha256 from submission_media "
        f"where complaint_id = '{uuid.UUID(complaint)}' and redacted_sha256 is not null"
    )
    deadline = time.monotonic() + REDACTION_SECONDS
    while time.monotonic() < deadline:
        result = subprocess.run(  # noqa: S603 - fixed argv; the id is a parsed UUID
            [
                *("docker", "compose", "exec", "-T", "postgres"),
                *("psql", "-U", "nemesis", "-d", "nemesis", "-tA", "-c", statement),
            ],
            cwd=journey_city.ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        if result.stdout.strip():
            return result.stdout.split()[0]
        time.sleep(1)
    raise SystemExit(f"no redacted photograph for {complaint} after {REDACTION_SECONDS}s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--work-order", required=True, type=uuid.UUID)
    parser.add_argument("--stage", required=True, choices=("start", "complete"))
    parser.add_argument("--complaint", required=True, help="the report the photograph came with")
    args = parser.parse_args(argv)

    city = json.loads(journey_city.OUTPUT.read_text(encoding="utf-8"))
    tenant, crew = city["tenant"], city["people"]["crew"]
    address = _redacted_address(args.complaint)

    status, session = seed_demo._request(
        "POST",
        f"{seed_demo.BASE}/api/v1/auth/token",
        headers={seed_demo.TENANT_HEADER: tenant},
        body={"identifier": crew["identifier"], "password": crew["password"]},
    )
    if status != 200 or not isinstance(session, dict):
        raise SystemExit(f"the crew member could not sign in - {status}")

    status, answer = seed_demo._request(
        "POST",
        f"{seed_demo.BASE}/api/v1/work-orders/{args.work_order}/milestones",
        headers={"Authorization": f"Bearer {session['access_token']}"},
        body={"stage": args.stage, "media_sha256": address},
    )
    if status != 201:
        raise SystemExit(f"the evidence was refused - {status}: {answer}")
    sys.stdout.write(f"{seed_demo.OK} {args.stage} evidence recorded: sha256 {address[:12]}…\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
