"""Celery application, split across two queues by memory profile.

Rationale (hardware-driven, not stylistic): a Celery prefork pool imports the
task module *per worker process*. With torch in that module, four workers cost
roughly 6GB of RAM — untenable on a 16GB machine also running Ollama, WSL2, and
a browser. So inference tasks are routed to a dedicated ``ml`` queue served by a
single-concurrency worker that is the only process in the system holding model
weights, while I/O-bound work (notifications, projections, SLA sweeps) runs
concurrently on the ``io`` queue in an image that has never seen torch.

Task-level policy here is deliberately strict, because Blueprint §24.2 requires
that a failing stage degrade the complaint's status rather than lose it.
"""

from __future__ import annotations

from typing import Any

from celery import Celery
from celery.signals import worker_process_init, worker_process_shutdown, worker_ready

from nemesis.config import get_settings
from nemesis.observability.worker_metrics import (
    mark_child_dead,
    reset_multiprocess_dir,
    start_worker_metrics_server,
)

settings = get_settings()

QUEUE_IO = "io"
QUEUE_ML = "ml"
# Safety-flagged complaints bypass the scoring pipeline entirely (§11.2); they
# get their own queue so a backlog of routine classification work can never
# delay a danger signal.
QUEUE_SAFETY = "safety"

#: Task modules, listed explicitly rather than autodiscovered.
#:
#: `autodiscover_tasks(["nemesis.pipeline"])` looks for a module named
#: `tasks.py` inside each package and nothing else. `nemesis/pipeline/
#: integrity.py` therefore registered **zero** tasks and loaded **zero** beat
#: schedules, silently — `celery inspect registered` reported "empty" and no
#: error appeared anywhere. The integrity sweep would never have run, and
#: `NemesisEventIntegritySweepStalled` is the only thing that would eventually
#: have said so.
#:
#: An explicit list fails loudly at worker startup if a module is missing or
#: raises, which is the correct failure mode for the code that detects tampering.
TASK_MODULES = (
    "nemesis.pipeline.integrity",
    "nemesis.pipeline.tasks",
    "nemesis.integrations.tasks",
    # Phase 12. Listed here *and* scheduled below; the note above is about
    # exactly this pair coming apart — a beat entry naming a task whose module is
    # not imported registers nothing and says nothing.
    "nemesis.sla.tasks",
    "nemesis.severity.tasks",
    # B-12.4. Same pairing as the two above: listed here *and* scheduled below.
    "nemesis.enrichment.tasks",
    # Phase 15. Two tasks: the §21.2 auto-confirm sweep (scheduled below) and
    # the §21.1 notification chain, which is enqueued by the sweep rather than
    # scheduled — a request handler cannot enqueue a task for a row that has not
    # committed yet, so the sweep is what notices pending notifications.
    "nemesis.closure.tasks",
    # ADR-0083. A crew's photograph, redacted and attached to its job, and the
    # sweep (scheduled below) that sends a stuck one again.
    "nemesis.workflow.tasks",
    # Phase 16. Listed here *and* scheduled below, like the others.
    "nemesis.agent.tasks",
)

celery_app = Celery(
    "nemesis",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=TASK_MODULES,
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    # Redelivery on worker loss. Every task must therefore be idempotent —
    # enforced by the idempotency key carried in each task payload.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Prefetching starves the safety queue and inflates per-worker memory.
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=200,
    task_track_started=True,
    task_time_limit=300,
    task_soft_time_limit=270,
    broker_connection_retry_on_startup=True,
    # **Redis has no acknowledgement.** `task_acks_late` is implemented on this
    # transport by moving the message to an `unacked` structure and restoring it
    # once `visibility_timeout` elapses — there is no connection-drop signal that
    # returns it sooner. So a worker killed mid-task does not have its work
    # redelivered "on restart"; it has it redelivered after this many seconds.
    #
    # The default is **3600**, and it was never set. Phase 3's SIGKILL drill is
    # what surfaced that: a queued task survives a kill and runs the moment the
    # replacement worker connects, but an in-flight one sat for an hour with no
    # error anywhere, which is indistinguishable from lost until it suddenly
    # is not.
    #
    # 360 rather than something smaller: it must exceed `task_time_limit` (300),
    # or a task that is still legitimately running is redelivered and executed
    # concurrently with itself. That is survivable here — every stage is
    # idempotent by construction — but it would double the work and make the
    # logs unreadable at exactly the wrong moment.
    broker_transport_options={"visibility_timeout": 360},
    # **A pool child that loads models needs longer than four seconds to say it
    # is alive**, and the default is four.
    #
    # `worker-ml` was observed in an endless kill/respawn loop: each fork logged
    # `trust_stages_registered`, the parent logged *"Timed out waiting for UP
    # message"* about two seconds later, and the child was SIGKILLed — by
    # billiard, not by the kernel. The loop reads exactly like an OOM and was
    # diagnosed as one in ADR-0051, whose memory work stands on its own; the
    # measurement that separates the two is that `worker-ml` sits at ~820 MiB
    # against a 3 GiB limit with the VM at a quarter of its size while the loop
    # is running. Nothing is out of memory. The child is simply still importing
    # torch, CLIP and mediapipe when the parent gives up on it.
    #
    # It is intermittent for the reason that made it hard to see: on an idle
    # machine the import finishes inside four seconds and on a busy one it does
    # not, so the same commit passes alone and fails while a browser suite is
    # running beside it. And `--max-tasks-per-child` makes a fresh child routine
    # rather than rare, so the window is entered continuously.
    #
    # 120 seconds, matching this service's compose `start_period`. Long by the
    # standards of a healthy fork and deliberately so: the cost of waiting too
    # long is a slow start that is visible, and the cost of waiting too little
    # is a worker that never serves a task and says something untrue about why.
    worker_proc_alive_timeout=120.0,
    result_expires=3600,
    task_default_queue=QUEUE_IO,
    task_queues={
        QUEUE_IO: {"exchange": QUEUE_IO, "routing_key": QUEUE_IO},
        QUEUE_ML: {"exchange": QUEUE_ML, "routing_key": QUEUE_ML},
        QUEUE_SAFETY: {"exchange": QUEUE_SAFETY, "routing_key": QUEUE_SAFETY},
    },
)

# Beat schedules live here, keyed by task *name* rather than by import, so
# `beat` gets a complete schedule from this module alone. Defining them as an
# import side effect of the task module made the schedule depend on whether
# something had imported it first — which is how the schedule silently emptied.
celery_app.conf.beat_schedule = {
    "sweep-chain-integrity": {
        "task": "nemesis.integrity.sweep_chains",
        # Hourly: frequent enough that a tamper is found the same day,
        # infrequent enough that the read load is invisible next to the writes.
        "schedule": 3600.0,
        "options": {"queue": QUEUE_IO},
    },
    "maintain-event-partitions": {
        "task": "nemesis.integrity.maintain_partitions",
        # Daily, against a three-month window. Twelve weeks of missed runs would
        # have to accumulate before the DEFAULT partition ever takes a row.
        "schedule": 86400.0,
        "options": {"queue": QUEUE_IO},
    },
    # --- Phase 12 SLA (§27.2) ---------------------------------------------
    "sweep-sla-escalations": {
        "task": "nemesis.sla.sweep_escalations",
        # Every minute. The gate clause is "escalation fires within one sweep
        # interval of the deadline", so the interval *is* the promise: a slower
        # schedule would widen the window in which a breached job is unalerted,
        # and the sweep is one indexed scan over a partial index built for this
        # predicate, so a minute costs almost nothing.
        "schedule": 60.0,
        "options": {"queue": QUEUE_IO},
    },
    "sweep-density-rescores": {
        "task": "nemesis.severity.sweep_density_rescores",
        # Every five minutes, not every minute like the SLA sweep. A breach is
        # time-critical and has a gate clause about sweep intervals; a density
        # re-score raises a severity that was already recorded, the rule is off
        # by default, and three minutes of latency costs nothing. The interval
        # keeps the per-tenant policy resolution proportionate.
        "schedule": 300.0,
        "options": {"queue": QUEUE_IO},
    },
    "reconcile-incident-severity": {
        "task": "nemesis.severity.reconcile_incidents",
        # Every five minutes. The scoring stage writes both chains in one
        # transaction, so this normally finds nothing. It exists for incidents
        # scored before ADR-0093, and for a worker still on the older release
        # during a rolling deploy.
        "schedule": 300.0,
        "options": {"queue": QUEUE_IO},
    },
    # --- Phase 15 closure loop (§21.2) -------------------------------------
    "sweep-closure-confirmations": {
        "task": "nemesis.closure.sweep_confirmations",
        # Every five minutes, not every minute like the SLA sweep. The window
        # this serves is measured in days — 48 hours by default — so a five
        # minute granularity is three orders of magnitude finer than the
        # promise, and the tick also resolves one policy document per tenant
        # that has an expired window. The SLA sweep is a minute because its
        # gate clause is about the sweep interval; this one's is not.
        #
        # It is also what picks up notifications the request path enqueued, so
        # the interval is the worst-case delivery latency for a confirmation
        # request. Immaterial against a 48-hour window, and the in-app row is
        # readable the moment the closure commits regardless.
        "schedule": 300.0,
        "options": {"queue": QUEUE_IO},
    },
    # --- Crew evidence (ADR-0083) ------------------------------------------
    "sweep-pending-evidence": {
        "task": "nemesis.workflow.sweep_evidence",
        # Every minute. A crew waits on this answer while still at the site, and
        # the scan is a partial index that is normally empty.
        "schedule": 60.0,
        "options": {"queue": QUEUE_IO},
    },
    # --- Phase 16 Investigation Agent ---------------------------------------
    "sweep-agent-investigations": {
        "task": "nemesis.agent.sweep",
        # Dedup enqueues each investigation itself. This finds the ones that
        # were lost with a worker, so a minute is latency on the rare path.
        "schedule": 60.0,
        "options": {"queue": QUEUE_IO},
    },
    # --- Phase 12 OSM enrichment (B-12.4) ----------------------------------
    "warm-osm-cache": {
        "task": "nemesis.enrichment.warm_osm_cache",
        # Every five minutes, and it fetches one square per tick by default.
        # Both numbers are about Overpass rather than about us: it is run by
        # volunteers under a published fair-use policy, and this is a rate this
        # system can defend. The cost of the slow fill is that a *new* area is
        # unmeasured for up to one tick, which is the cold-start fallback
        # B-12.4 specifies and which every score says out loud. A deployment
        # that wants its city warm faster points `NEMESIS_OSM__OVERPASS_URL` at
        # its own instance and raises `warm_batch_size`.
        "schedule": 300.0,
        "options": {"queue": QUEUE_IO},
    },
    "purge-dispatched-outbox": {
        "task": "nemesis.integrity.purge_outbox",
        # Hourly. Dispatched outbox rows exist only to catch a reconnecting
        # client up across a disconnect; past that window they are dead weight
        # on the index the relay reads. Deleting one destroys no history — the
        # event it pointed at is untouched — which is why this one is allowed to
        # run unattended while §22.4 retention on `events` is not.
        "schedule": 3600.0,
        "options": {"queue": QUEUE_IO},
    },
    # --- Phase 4 webhooks -------------------------------------------------
    # The dedicated dispatcher process is the primary path; these are the
    # safety net for a deployment that has not started it, plus the work that
    # genuinely belongs on a schedule. Both take the same locked rows, so
    # running alongside the process is concurrent rather than duplicative —
    # see `nemesis.integrations.tasks`.
    "webhook-fan-out": {
        "task": "nemesis.integrations.fan_out",
        # Thirty seconds. A webhook is not a realtime animation; a subscriber
        # integrating against a queue tolerates this, and polling the outbox
        # twice a second from beat as well as from the dispatcher would be
        # load with no consumer.
        "schedule": 30.0,
        "options": {"queue": QUEUE_IO},
    },
    "webhook-dispatch": {
        "task": "nemesis.integrations.dispatch",
        "schedule": 30.0,
        "options": {"queue": QUEUE_IO},
    },
    "webhook-sweep": {
        "task": "nemesis.integrations.sweep",
        # Hourly. Retention on delivered rows plus the two gauges that are the
        # only signal distinguishing a stalled dispatcher from a quiet one.
        "schedule": 3600.0,
        "options": {"queue": QUEUE_IO},
    },
}


# --------------------------------------------------------------------------
# Metrics export (Phase 3, carried forward from Phase 1a).
#
# `worker_ready` rather than `worker_init`: init fires before the pool exists,
# and on the prefork pool the parent has not yet decided whether it is even
# going to fork. Binding the port at ready means exactly one process per
# container binds it, and it binds after the stale mmap files are cleared.
# --------------------------------------------------------------------------


@worker_ready.connect
def _start_metrics_export(**_: Any) -> None:
    from nemesis.observability.logging import get_logger

    removed = reset_multiprocess_dir()
    if removed:
        # Logged, because the alternative failure is quiet: files inherited from
        # a previous run report a pipeline that processed thousands of
        # complaints the instant the worker came up.
        get_logger(__name__).info("worker_metrics_reset", stale_files_removed=removed)
    start_worker_metrics_server()


@worker_process_init.connect
def _install_stage_providers(**_: Any) -> None:
    """Bind Phase 8's stage providers in *this* child process.

    ``worker_process_init``, not ``worker_ready``. On the prefork pool the
    parent forks its children and only then emits ``worker_ready``, so anything
    registered in the parent at that point is registered in a process that never
    executes a task. The provider registry is module-global, tasks run in the
    children, and a registration the children do not have is a stage that
    reports ``provider_unavailable`` and degrades every complaint — while the
    parent's logs cheerfully say it was installed.

    Imported inside the function rather than at module scope: this module is
    imported by the API and by ``beat``, neither of which executes a stage, and
    importing the trust package there would pull Pillow into two processes that
    have no use for it.
    """
    from nemesis.dedup.providers import register_dedup_stages
    from nemesis.observability.logging import get_logger
    from nemesis.perception.providers import install_perception_workers
    from nemesis.routing.providers import register_routing_stages
    from nemesis.severity.providers import register_severity_stages
    from nemesis.trust.providers import install_trust_workers

    try:
        install_trust_workers()
        # Phase 9, in the same try for the same reason: a worker that comes up
        # with the trust stage bound and the classification stage missing accepts
        # ml-queue work it can only half do, and the half it cannot do degrades
        # every complaint routed to it.
        install_perception_workers()
        # Phase 10. Registered on every worker, not only the io-queue one: the
        # queue routing in `stages.py` decides which process actually receives
        # the work, and a registry that varied by container would make that
        # routing table a thing you have to cross-reference with a Dockerfile to
        # read.
        register_dedup_stages()
        # Phase 12, for the same reason as Phase 10 above. It also closes the
        # gap that made every scored complaint impossible until now: the stage
        # was declared in `stages.py` with `HALTED_FOR_REVIEW` as its
        # degradation path, so a build with no provider halted every report
        # before routing — correct behaviour, and not a pipeline anybody can
        # run end to end.
        register_severity_stages()
        # Phase 12's second half. `ROUTING` is the last stage in the graph and
        # its degradation is `HALTED_FOR_REVIEW`, so a build without this
        # provider halts every scored complaint before it reaches a department.
        register_routing_stages()
    except Exception as exc:  # pragma: no cover — a broken import, not a data error
        # Logged and re-raised. A worker that comes up without its providers
        # accepts work it cannot do and degrades every complaint routed to it,
        # which looks like a data problem for as long as it takes somebody to
        # read the startup logs. Failing here fails the container instead.
        get_logger(__name__).error(
            "stage_provider_registration_failed",
            error_type=type(exc).__name__,
            consequence="this worker would degrade every complaint it accepted",
        )
        raise


@worker_process_shutdown.connect
def _close_child_loop(**_: Any) -> None:
    """Dispose the engine and close this child's loop before it exits.

    Without it the pool's sockets are finalised by the garbage collector at
    interpreter shutdown, which under `filterwarnings = ["error"]` is the
    intermittent `ResourceWarning` failure Phase 1a spent a day attributing to
    the wrong test.
    """
    from nemesis.worker.loop import close_loop

    close_loop()


@worker_process_shutdown.connect
def _release_child_metrics(pid: int | None = None, **_: Any) -> None:
    """Drop a recycled child's gauge files.

    `worker_max_tasks_per_child=200` makes child replacement routine, so
    without this every `livesum` gauge accumulates the contribution of every
    child that ever existed and never comes back down.
    """
    if pid is not None:
        mark_child_dead(pid)
