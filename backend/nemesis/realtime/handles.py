"""The name a report goes by on a surface anybody can listen to (ADR-0089).

A complaint's UUID opens the complaint: ADR-0043 makes it the capability that
``GET /complaints/{id}`` checks. So it cannot also be the name the report is
broadcast under. The stream and the webhooks carry a *handle* instead, and the
handle opens nothing.

**One way, and derived rather than stored.** The handle is a hash of the id, so
a projection rebuilt from the log gets the same one, with no column and no
backfill. Whoever holds the id is told the handle by the read path, which is how
a tracking page recognises its own report. Whoever holds only the handle cannot
run the function backwards.

**No key, because one would protect nothing.** What stops a search for the id
behind a handle is that the id is 122 random bits. If ids were guessable, a
guess could be sent straight to the read path and the handle would not matter.

**Not UUID-shaped, on purpose.** A handle sent to the read path by mistake is a
422 that says so, not a 404 that looks like a missing report.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Final

PREFIX: Final = "rpt_"

#: 128 bits, the width of the UUID it stands in for.
_HEX_LENGTH: Final = 32


def report_handle(complaint_id: uuid.UUID) -> str:
    """The public name of one report. It never changes."""
    digest = hashlib.sha256(b"nemesis.report-handle.v1:" + complaint_id.bytes).hexdigest()
    return f"{PREFIX}{digest[:_HEX_LENGTH]}"


__all__ = ["PREFIX", "report_handle"]
