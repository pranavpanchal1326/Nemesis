"""One uploaded part into quarantine, with storage errors as problem details.

Shared by the two routes that accept a photograph: a citizen's report and a
crew's evidence (ADR-0083). The size cap, the sniffed type and the status code
a phone acts on are therefore the same for both.
"""

from __future__ import annotations

from fastapi import UploadFile

from nemesis.api.errors import (
    HTTP_413_CONTENT_TOO_LARGE,
    HTTP_415_UNSUPPORTED_MEDIA_TYPE,
    HTTP_422_UNPROCESSABLE,
    PROBLEM_BASE,
    ProblemDetailError,
)
from nemesis.config import Settings
from nemesis.ingest.media import (
    MediaStore,
    StoredMedia,
    UnsupportedMediaError,
    UploadError,
    UploadTooLargeError,
)
from nemesis.observability import metrics


async def store_upload(
    store: MediaStore,
    upload: UploadFile,
    *,
    allowed: tuple[str, ...],
    settings: Settings,
    field: str,
) -> StoredMedia:
    try:
        stored = await store.store(
            upload,
            allowed_types=allowed,
            max_bytes=settings.ingest.max_upload_bytes,
            chunk_bytes=settings.ingest.stream_chunk_bytes,
        )
    except UploadTooLargeError as exc:
        raise ProblemDetailError(
            status_code=HTTP_413_CONTENT_TOO_LARGE,
            title="Upload too large",
            detail=str(exc),
            problem_type=f"{PROBLEM_BASE}/upload-too-large",
            extra={"field": field, "max_bytes": settings.ingest.max_upload_bytes},
        ) from exc
    except UnsupportedMediaError as exc:
        raise ProblemDetailError(
            status_code=HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            title="Unsupported media type",
            detail=str(exc),
            problem_type=f"{PROBLEM_BASE}/unsupported-media",
            extra={"field": field},
        ) from exc
    except UploadError as exc:
        raise ProblemDetailError(
            status_code=HTTP_422_UNPROCESSABLE,
            title="Upload rejected",
            detail=str(exc),
            problem_type=f"{PROBLEM_BASE}/validation-error",
            extra={"field": field},
        ) from exc

    metrics.ingest_upload_bytes.observe(stored.size_bytes)
    return stored


__all__ = ["store_upload"]
