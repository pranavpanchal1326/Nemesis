"""Binding the routing stage to the pipeline graph.

Kept out of ``nemesis.routing.__init__`` for the reason every other
``providers`` module in this codebase states: importing the package must not
register a pipeline provider, because registration is a claim that *this process
will execute the stage* and a claim that depends on import order is not
single-valued.

No warm-up counterpart. This stage loads no weights — it needs Postgres, which
every worker already has, so "registered" and "ready" are the same state.
"""

from __future__ import annotations

from nemesis.observability.logging import get_logger
from nemesis.observability.metrics import PipelineStage
from nemesis.pipeline.stages import register_provider, registered_stages
from nemesis.routing.stage import routing_stage

log = get_logger(__name__)


def register_routing_stages() -> None:
    """Bind the routing provider, once per process.

    Idempotent at the level that matters, exactly as the Phase 8-12
    registrations are: Celery's process-init signal can fire more than once in a
    child that reconnects, and a hard failure there would take a worker down for
    a reason unrelated to any complaint.
    """
    if PipelineStage.ROUTING.value not in registered_stages():
        register_provider(PipelineStage.ROUTING, routing_stage)
        log.info("routing_stage_registered", queue="io", note="this worker can route")


__all__ = ["register_routing_stages"]
