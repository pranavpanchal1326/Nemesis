"""Binding the severity-scoring stage to the pipeline graph.

Kept out of ``nemesis.severity.__init__`` for the reason ``dedup.providers``,
``trust.providers`` and ``perception.providers`` all state: importing the package
— which the tests do, and which a future report endpoint will do to re-read a
breakdown — must not register a pipeline provider. Registration is a claim that
*this process will execute the stage*, and a claim that depends on which module
was imported first is not single-valued.

No warm-up counterpart, same as dedup: this stage loads no weights. It needs
Postgres to read a cluster's report count, which every worker already has, so
"registered" and "ready" are the same state and a second function would only
imply otherwise.
"""

from __future__ import annotations

from nemesis.observability.logging import get_logger
from nemesis.observability.metrics import PipelineStage
from nemesis.pipeline.stages import register_provider, registered_stages
from nemesis.severity.stage import severity_scoring_stage

log = get_logger(__name__)


def register_severity_stages() -> None:
    """Bind the severity provider, once per process.

    Idempotent at the level that matters, exactly as the Phase 8, 9 and 10
    registrations are: a stage already registered is skipped rather than
    re-registered, because Celery's process-init signal can fire more than once
    in a child that reconnects, and a hard failure there would take a worker
    down for a reason unrelated to any complaint.
    """
    if PipelineStage.SEVERITY_SCORING.value not in registered_stages():
        register_provider(PipelineStage.SEVERITY_SCORING, severity_scoring_stage)
        log.info(
            "severity_stage_registered",
            queue="io",
            note="this worker can score severity",
        )


__all__ = ["register_severity_stages"]
