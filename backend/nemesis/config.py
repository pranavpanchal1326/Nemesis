"""Typed application configuration.

Every tunable in NEMESIS is declared here. No module reads ``os.environ``
directly and no behavioural constant is inlined at a call site — a value that
changes system behaviour must be visible, typed, and overridable from one place.

Environment variables use the ``NEMESIS_`` prefix, with ``__`` as the nesting
delimiter (e.g. ``NEMESIS_DEDUP__MERGE_THRESHOLD=0.88``).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from nemesis import __version__

AppEnv = Literal["local", "ci", "pilot"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class DedupSettings(BaseModel):
    """Two-stage deduplication tunables (Blueprint §14).

    These are *stated defaults*, not tuned constants. Section 14.3 requires the
    threshold be documented as provisional and biased conservative: a
    false-positive merge suppresses a genuine citizen report, which is worse
    than leaving a duplicate unmerged.
    """

    geo_radius_meters: float = Field(default=50.0, gt=0)
    time_window_hours: int = Field(default=72, gt=0)
    merge_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    investigate_threshold: float = Field(default=0.65, ge=0.0, le=1.0)

    #: Phase 10 mechanics. These three are *platform* knobs rather than policy,
    #: and the distinction is worth stating because everything else on this
    #: model has a tenant-overridable twin in `DedupBand`. A radius is a claim
    #: about a customer's geography; these are claims about the decision
    #: procedure itself, and a tenant who wanted them different would be asking
    #: for a different algorithm rather than a different configuration. If one
    #: ever does need to vary per category, it moves to `DedupBand` — that is
    #: the escalation path, recorded so it does not have to be rediscovered.
    #:
    #: Stage 1 survivors to score. Bounds the work Stage 2 can be handed; when
    #: it binds, the stage reports truncation rather than absorbing it.
    max_candidates: int = Field(default=50, gt=0, le=1000)
    #: Members of any one cluster compared, most recent first. Stops a single
    #: very large cluster from dominating the §27.1 budget.
    max_members_per_cluster: int = Field(default=25, gt=0, le=500)
    #: How close the second-best candidate may come to the best before a merge
    #: is downgraded to the ambiguous band. Zero would disable the rule and let
    #: an exact tie merge on sort order, which §14.3 forbids in spirit and this
    #: floor forbids in fact.
    ambiguous_margin: float = Field(default=0.02, gt=0.0, le=0.5)

    @model_validator(mode="after")
    def _bands_must_be_ordered(self) -> DedupSettings:
        if self.investigate_threshold >= self.merge_threshold:
            raise ValueError(
                "investigate_threshold must be strictly below merge_threshold; "
                "otherwise the ambiguous band that routes to the Investigation "
                "Agent collapses to empty and §14.1 silently degrades to a "
                "binary merge/no-merge decision."
            )
        return self


class SeveritySettings(BaseModel):
    """Severity rubric weights (Blueprint §13.5 / Appendix B.3).

    The rubric is versioned: any weight change must bump ``rubric_version`` so
    scored complaints remain attributable to the rubric that scored them.
    """

    rubric_version: str = "severity_rubric_v1"
    weight_visual_damage: float = Field(default=0.40, ge=0.0, le=1.0)
    weight_road_class: float = Field(default=0.25, ge=0.0, le=1.0)
    weight_poi_proximity: float = Field(default=0.20, ge=0.0, le=1.0)
    weight_cluster_count: float = Field(default=0.15, ge=0.0, le=1.0)
    poi_zero_score_radius_m: float = Field(default=200.0, gt=0)
    cluster_report_count_cap: int = Field(default=10, gt=0)

    @model_validator(mode="after")
    def _weights_must_sum_to_one(self) -> SeveritySettings:
        total = (
            self.weight_visual_damage
            + self.weight_road_class
            + self.weight_poi_proximity
            + self.weight_cluster_count
        )
        if abs(total - 1.0) > 1e-6:
            raise ValueError(
                f"severity rubric weights must sum to 1.0, got {total:.6f}; "
                "an unnormalised rubric makes the logged severity_breakdown "
                "non-reproducible, breaking the §13.1 explainability guarantee."
            )
        return self


def _sequence_from_env(value: Any) -> Any:
    """Accept a comma-separated string for a sequence-typed setting.

    **Why this exists: the committed ``.env.example`` could not start the app.**
    ``pydantic-settings`` treats a complex annotation — ``tuple[str, ...]`` here
    — as *JSON* when it reads the environment. So the documented
    ``NEMESIS_CORS_ALLOW_ORIGINS=http://localhost:3000`` raised
    ``SettingsError: error parsing value for field "cors_allow_origins"`` and
    every service refused to boot, while
    ``NEMESIS_CORS_ALLOW_ORIGINS=["http://..."]`` would have worked. An operator
    following ``GETTING-STARTED.md`` hit a startup crash whose message named a
    field they had set exactly as the example told them to.

    **And a ``mode="before"`` validator is not enough on its own**, which is
    worth recording because it is the obvious fix and it does not work: the JSON
    decode happens in ``EnvSettingsSource`` while the environment is being read,
    *before* field validation runs, so the validator never sees the value. The
    fields therefore carry ``Annotated[..., NoDecode]`` to turn that decode off,
    and this function is what then interprets the raw string.

    Requiring JSON in an env file was the alternative and it is the wrong one: no
    other variable in this file is JSON, nothing in the documentation says it
    should be, and a list of origins is the most ordinary thing an operator
    edits. So a bare or comma-separated value is accepted here and normalised
    before validation.

    A JSON list is still accepted, and is parsed **here** rather than passed
    through: ``NoDecode`` turns the source's own decode off, so handing pydantic
    the raw ``'["https://a"]'`` would fail as "string is not a valid tuple". An
    existing deployment that worked the original problem out and set JSON must
    keep working — the fix must not become a second migration for the people who
    hit the first one.
    """
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        # An explicitly empty variable means an empty list, not a list
        # containing one empty string — which for an origin allowlist would be
        # an entry that matches nothing and reads like a misconfiguration.
        return ()
    if text.startswith("["):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # Malformed JSON falls through to the comma split rather than
            # raising here. The field's own validation then produces the error,
            # which names the field and the expected type — a better message
            # than a JSONDecodeError about a column offset.
            pass
    return tuple(part.strip() for part in text.split(",") if part.strip())


class IdentitySettings(BaseModel):
    """Sessions, tokens and sign-in policy (Phase 13).

    **Why the access token's life is fifteen minutes and not an hour.**
    ``identity.sessions.resolve`` checks the session row on every request
    (ADR-0066), so revocation does not depend on the token expiring — which
    removes the usual reason to keep the TTL short. What is left is the window
    in which a token captured from a log file or a browser extension is useful,
    and fifteen minutes is short enough to matter while being long enough that a
    console does not spend its life refreshing.

    **``refresh_ttl_seconds`` is a fortnight, and that is the field-app number
    rather than the console number.** §E21 has staff working in basements and
    dead zones; a seven-day refresh window means somebody back from leave has to
    re-authenticate before they can sync yesterday's evidence, which is exactly
    when the queue matters most. The console's exposure is bounded by the
    session row, not by this number.

    **``oidc_redirect_uris`` is an exact allow-list.** Not a pattern, not a
    prefix: a prefix-matched redirect URI is how an open redirect becomes a
    stolen session, and the list is one entry per deployment.
    """

    access_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    refresh_ttl_seconds: int = Field(default=1_209_600, ge=3600)

    #: Validated against ``tokens.DEFAULT_ISSUER``/``DEFAULT_AUDIENCE`` defaults.
    #: Both are checked on every token: without an audience check, a token minted
    #: by one NEMESIS deployment is valid against another that shares the secret,
    #: which is the situation a staging environment restored from production
    #: creates by accident.
    token_issuer: str = "nemesis"
    token_audience: str = "nemesis-api"

    #: Exact URIs this deployment will send a browser back to after a provider
    #: sign-in. Empty by default: a deployment that has not configured OIDC
    #: cannot start a flow, which is the correct default-deny rather than a
    #: localhost entry that follows the stack into production.
    oidc_redirect_uris: Annotated[tuple[str, ...], NoDecode] = ()

    #: Write ``last_seen_at`` at most this often per session. A write per request
    #: on the hottest path in the system buys millisecond precision on a column
    #: nobody reads to the second.
    session_touch_interval_seconds: int = Field(default=60, ge=1)

    #: Refuse to mint a session for a user with no grants. Off by default: a
    #: just-provisioned user signing in and seeing an empty console is a better
    #: first experience than a 403 with no explanation, and the decision log
    #: makes the cause visible either way.
    refuse_signin_without_grants: bool = False

    @field_validator("oidc_redirect_uris", mode="before")
    @classmethod
    def _accept_csv(cls, value: Any) -> Any:
        """A comma-separated env value, not JSON. See ``_sequence_from_env``."""
        return _sequence_from_env(value)


class OtelSettings(BaseModel):
    """OpenTelemetry. Disabled by default; enabling without an endpoint keeps
    spans in-process, which is useful for tests that assert instrumentation
    without standing up a collector."""

    enabled: bool = False
    endpoint: str | None = None
    sample_ratio: float = Field(default=0.1, ge=0.0, le=1.0)


class ModelSettings(BaseModel):
    """Local inference models. All CPU-bound by design — see pyproject `ml` extra.

    ``text_embedding_model`` deliberately departs from Blueprint §8.4's
    ``all-MiniLM-L6-v2``: that model is English-only, but §8.4 also requires
    Hindi/Marathi voice complaints, whose transcripts would embed to noise and
    silently break dedup Stage 2 (§14.1) for exactly the users the system is
    meant to reach. ``multilingual-e5-small`` is multilingual at the same 384
    dimensions, so the schema is unchanged.
    """

    clip_model: str = "ViT-B-32"
    clip_pretrained: str = "laion2b_s34b_b79k"
    clip_embedding_dim: int = 512

    text_embedding_model: str = "intfloat/multilingual-e5-small"
    text_embedding_dim: int = 384
    # e5 models require asymmetric prefixes; omitting them measurably degrades
    # retrieval quality.
    text_embedding_prefix: str = "query: "

    whisper_model: str = "small"
    whisper_compute_type: str = "int8"

    whisper_prefetch_languages: Annotated[tuple[str, ...], NoDecode] = (
        "hi",
        "mr",
        "en",
    )
    """Which languages the offline model cache is *warmed* for — not which
    languages the system supports.

    Renamed from ``whisper_languages`` in Phase 5, because the old name asserted
    something this field never controlled and critique-log defect #1 explicitly
    names ("languages pinned to hi/mr/en"). The supported set is
    ``tenants.locales``, which is tenant data; this is a hint to
    ``scripts/fetch_models.py`` about which weights to pull into the air-gapped
    cache, and its only consumer is that script. A tenant declaring Tamil does
    not need this changed — faster-whisper's multilingual model already handles
    it — it changes only what is verified at fetch time.

    ``scripts/`` is outside the domain packages ``check_domain_literals.py``
    scans, deliberately: what weights to download is a packaging decision, not a
    statement about what a complaint can be written in."""

    # MediaPipe 1.x removed the legacy `mp.solutions` API; the Tasks API loads an
    # explicit .tflite bundle, so the artefact is a real dependency to fetch and
    # pin rather than something the library carries internally.
    face_detector_model_file: str = "blaze_face_short_range.tflite"
    face_detector_model_url: str = (
        "https://storage.googleapis.com/mediapipe-models/face_detector/"
        "blaze_face_short_range/float16/1/blaze_face_short_range.tflite"
    )
    face_detector_min_confidence: float = Field(default=0.4, ge=0.0, le=1.0)
    """Deliberately below the usual 0.5. Under §22.1 a missed face is a privacy
    breach while a false positive only blurs some pavement, so the threshold is
    biased toward over-blurring."""

    face_detector_min_face_pixels: int = Field(default=20, ge=16)
    """The narrowest face we promise to blur, in pixels of the copy we keep.

    Twenty, because EN 62676-4 puts recognising somebody you know at 125 pixels
    per metre and a face is about 16 cm wide. It is also where the model runs
    out: at 20 every face is found, and at 16 one in three."""

    torch_num_threads: int = Field(default=4, ge=1)
    """Capped below core count so ML inference cannot starve Postgres/Redis."""

    @field_validator("whisper_prefetch_languages", mode="before")
    @classmethod
    def _accept_csv(cls, value: Any) -> Any:
        """A comma-separated env value, not JSON. See ``_sequence_from_env``."""
        return _sequence_from_env(value)


class FeatureFlagSettings(BaseModel):
    """Feature flags (Phase 1a).

    ``reload_interval_seconds`` is the honest latency of a kill switch: a change
    written to the store takes effect within this window, not instantly. Five
    seconds trades a negligible amount of Redis traffic for a switch that acts
    faster than a human can navigate to the dashboard to confirm it.
    """

    enabled: bool = True
    reload_interval_seconds: float = Field(default=5.0, gt=0, le=60)
    redis_key: str = "nemesis:feature_flags"


class IngestSettings(BaseModel):
    """Submission limits (§26.1), enforced while the request body streams.

    ``max_upload_bytes`` is a *streaming* cap, not a post-hoc check. A cap
    applied after reading the body has already spent the disk and the memory it
    was supposed to protect, which means the limit is enforced precisely up to
    the point where enforcing it would have mattered.

    Content types are allow-lists and are matched against **sniffed magic
    bytes**, never against the ``Content-Type`` the client sent. A declared
    content type is a claim by an untrusted party; §25.1 lists upload handling
    as a threat surface, and "it said it was a JPEG" is not a control.
    """

    max_upload_bytes: int = Field(default=15 * 1024 * 1024, gt=0)
    #: §26.1 states 1000 characters. Enforced at the boundary so an oversized
    #: description is a 422 rather than a row that will not fit a later column.
    max_description_chars: int = Field(default=1000, gt=0)

    #: Read size while streaming to disk. 64 KiB is large enough that the syscall
    #: overhead is irrelevant and small enough that a hundred concurrent uploads
    #: do not add up to a memory problem on a 16 GB laptop.
    stream_chunk_bytes: int = Field(default=64 * 1024, gt=0)

    allowed_image_types: Annotated[tuple[str, ...], NoDecode] = (
        "image/jpeg",
        "image/png",
        "image/webp",
    )
    allowed_audio_types: Annotated[tuple[str, ...], NoDecode] = (
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
        "audio/webm",
        "audio/mp4",
    )

    #: §27.1 budgets submission acknowledgment at under two seconds and the full
    #: non-ambiguous pipeline at under thirty. This is what the 202 reports back
    #: to the client, so the number a citizen sees is the number the SLA table
    #: states rather than an independently invented estimate.
    estimated_processing_seconds: int = Field(default=8, gt=0)

    @field_validator("allowed_image_types", "allowed_audio_types", mode="before")
    @classmethod
    def _accept_csv(cls, value: Any) -> Any:
        """A comma-separated env value, not JSON. See ``_sequence_from_env``."""
        return _sequence_from_env(value)


class RateLimitTier(BaseModel):
    """One token bucket's shape."""

    #: Sustained rate: tokens refilled per window.
    requests: int = Field(gt=0)
    window_seconds: int = Field(gt=0)
    #: Bucket capacity. Above ``requests`` so a citizen photographing three
    #: potholes on one street is not rejected for it — the limit exists to stop
    #: automated flooding, not to pace an engaged reporter.
    burst: int = Field(gt=0)

    @model_validator(mode="after")
    def _burst_must_not_undercut_rate(self) -> RateLimitTier:
        if self.burst < 1:
            raise ValueError("burst must allow at least one request")
        return self


class RateLimitSettings(BaseModel):
    """Tiered limits (§26.4), resolved per tenant plan.

    **Provisional by design.** Phase 6 makes every behavioural knob governed,
    effective-dated policy data, and these limits are on that list. Until then
    they are typed configuration and the plan-to-tier mapping is a dict, which
    is honest about what it is: a solutions engineer can change a customer's
    tier without a deploy only once Phase 6 lands.

    ``fail_open`` is the decision worth arguing about. When Redis is unavailable
    the limiter cannot know whether a request is over budget, and it must choose.
    It allows the request, because the thing being rate-limited is a citizen
    reporting a hazard: dropping real reports during a Redis outage is a worse
    outcome than briefly permitting abuse, and the abuse paths have their own
    controls in §11.3. The choice is counted (``failed_open``) so it is visible
    rather than assumed.
    """

    enabled: bool = True
    fail_open: bool = True

    anonymous: RateLimitTier = RateLimitTier(requests=20, window_seconds=3600, burst=5)
    authenticated: RateLimitTier = RateLimitTier(requests=120, window_seconds=3600, burst=20)
    partner: RateLimitTier = RateLimitTier(requests=3600, window_seconds=3600, burst=120)

    #: Tenant plan -> tier name. An unlisted plan resolves to ``anonymous``,
    #: which is the restrictive direction: a plan nobody has configured must not
    #: silently receive the highest allowance.
    plan_tiers: dict[str, str] = Field(
        default_factory=lambda: {
            "trial": "anonymous",
            "pilot": "authenticated",
            "partner": "partner",
        }
    )


class PublicApiSettings(BaseModel):
    """The §16.3 / §26.4 unauthenticated public surface (Phase 4).

    ``min_aggregate_floor`` is a *deployment* floor beneath which no tenant may
    configure itself. ``tenants.public_api_min_aggregate`` is the per-customer
    setting, because the right suppression threshold depends on population — but
    a tenant that sets it to 1 has turned an aggregate endpoint into a
    per-complaint feed, and §26.4 forbids that regardless of who asked. The
    tenant column is clamped up to this value rather than rejected, so a
    misconfiguration degrades to *more* privacy rather than to an error page.
    """

    enabled: bool = True

    min_aggregate_floor: int = Field(default=5, ge=2)

    #: §26.4 states 60 requests per minute per IP for the unauthenticated
    #: surface. Expressed as a tier so it goes through the same token bucket as
    #: everything else rather than acquiring a second limiter with its own bugs.
    anonymous_tier: RateLimitTier = RateLimitTier(requests=60, window_seconds=60, burst=20)

    #: Public aggregates change when the pipeline processes a complaint, which
    #: is minutes, not seconds. A shared cache directive is safe here precisely
    #: because the response carries no per-caller data — that is a property of
    #: the scrub, so it is stated where the scrub can be pointed at.
    cache_seconds: int = Field(default=300, ge=0)

    #: A bulk export is a full scan; §26.4's consumers are RTI applicants and
    #: researchers, not a paging UI. The cap exists so one request cannot hold a
    #: connection open streaming a decade of history while everything else
    #: queues behind it.
    max_export_rows: int = Field(default=100_000, gt=0)


class WebhookSettings(BaseModel):
    """Outbound delivery (Phase 4).

    ``backoff_schedule_seconds`` is the phase gate written as data. The gate
    requires delivery to survive an endpoint being down for an hour and then
    drain, so the schedule has to *span* more than an hour with attempts left
    over — nine attempts reaching ten hours, rather than five reaching four
    minutes and calling it exponential.

    ``allow_private_network_targets`` is the SSRF control, and it defaults to
    false. A webhook URL is attacker-supplied by construction: any tenant with
    control-plane access can point one at ``http://169.254.169.254/`` or at a
    database on the deployment's own private network, and the server will
    happily fetch it and record the status code in a log the tenant can read.
    The local stack sets it true because every test target is a loopback
    address; a pilot that sets it true is opting into being a proxy.
    """

    enabled: bool = True

    #: Delay before attempt N+1, indexed by attempts already made. Nine entries
    #: spanning ~10 hours. The first retry is fast because most failures are a
    #: momentary blip; the tail is slow because an endpoint still refusing after
    #: two hours is not going to be fixed by asking again in thirty seconds.
    backoff_schedule_seconds: Annotated[tuple[int, ...], NoDecode] = (
        10,
        30,
        120,
        300,
        900,
        1800,
        3600,
        10800,
        21600,
    )

    #: Full jitter as a fraction of the scheduled delay. Without it, a thousand
    #: deliveries queued during one outage all retry in the same instant and
    #: recreate the outage on the recovering endpoint.
    backoff_jitter_ratio: float = Field(default=0.2, ge=0.0, le=1.0)

    request_timeout_seconds: float = Field(default=10.0, gt=0)

    #: Rows per dispatcher pass. Bounded for the reason the outbox relay's batch
    #: is: a large backlog should drain in steady increments rather than in one
    #: transaction holding a connection while every new delivery queues behind.
    batch_size: int = Field(default=50, gt=0)

    #: Outbox rows read per fan-out pass.
    fanout_batch_size: int = Field(default=500, gt=0)

    #: An endpoint that has failed this many deliveries in a row is disabled and
    #: told so. Continuing to hammer a URL that has been dead for a week is a
    #: cost paid by this system for no possible benefit, and the tenant needs a
    #: signal louder than a growing failure count nobody is reading.
    disable_after_consecutive_failures: int = Field(default=50, gt=0)

    allow_private_network_targets: bool = False

    #: Delivered rows older than this are swept. The delivery log is for
    #: inspection and dispute, not for permanent retention — the *event* is in
    #: the log forever, and this table records only whether it reached an HTTP
    #: endpoint.
    retention_days: int = Field(default=30, gt=0)

    @field_validator("backoff_schedule_seconds", mode="before")
    @classmethod
    def _accept_csv(cls, value: Any) -> Any:
        """A comma-separated env value, not JSON. See ``_sequence_from_env``."""
        return _sequence_from_env(value)


class PerceptionSettings(BaseModel):
    """The Phase 9 perception layer's operational envelope.

    **Nothing here decides an outcome.** Which categories exist is taxonomy data,
    which prompts describe them is taxonomy data, and how a raw score becomes a
    confidence is a governed ``perception_calibration`` document. What is left —
    how much memory the model registry may hold, how long a transcription may
    run, how many prompts one pass may embed — is deployment shape, which is
    exactly what belongs in typed configuration and nowhere else. A knob here
    that changed a *decision* would be critique-log defect #2 arriving through a
    door Phase 6 was built to close.
    """

    max_resident_mb: int = Field(default=2048, gt=0)
    """Ceiling on everything the model registry holds resident, in this process.

    2 GB fits CLIP (~600 MB), e5 (~470 MB) and Whisper small int8 (~500 MB) with
    headroom for the prompt matrices and the interpreter itself. It is deliberately
    below ``worker-ml``'s container limit rather than equal to it: the registry
    can only refuse what it knows about, and torch's allocator, the decoded image,
    and Python's own heap are all outside its accounting. A ceiling equal to the
    container's is a ceiling that is reached by the OOM killer first."""

    #: Declared footprints, in megabytes, used by the registry's ceiling. Stated
    #: rather than measured — see ``perception.registry`` on why the process
    #: cannot truthfully measure its own per-model resident cost, and why an
    #: estimate that is 20% wrong still does this number's actual job.
    clip_footprint_mb: int = Field(default=700, gt=0)
    text_encoder_footprint_mb: int = Field(default=520, gt=0)
    transcriber_footprint_mb: int = Field(default=560, gt=0)
    prompt_matrix_footprint_mb: int = Field(default=8, gt=0)

    warm_load_on_start: bool = True
    """Load the encoders when the worker boots rather than on the first complaint.

    On by default because the alternative is that the first citizen to submit a
    photograph after a deploy waits through a forty-second cold start inside a
    stage with a retry budget — and the retry then races the load it is waiting
    for. A worker that has not finished warming reports unready, which is a
    deployment concern the orchestrator already knows how to handle."""

    max_audio_seconds: float = Field(default=30.0, gt=0)
    """How much of a voice note is listened to.

    Whisper reads thirty seconds at a time. Each thirty costs four seconds
    whatever is in it, and then 32 ms a token: about 7 s for English, and an
    estimated 14 for Hindi and 18 for Marathi, whose words take four to six times
    as many. One fits the thirty seconds §27.1 gives the whole pipeline, in every
    language. Two do not.

    The recorder stops itself at the same length (``VOICE_NOTE_SECONDS`` in
    ``frontend/src/citizen/Viewfinder.tsx``), so nothing said into this product is
    cut. This is for a clip that arrives some other way, which nothing but its
    size would bound: 11 MB of Opus is an hour of speech."""

    max_prompts_per_pass: int = Field(default=512, gt=0)
    """Prompts embedded in one text-tower pass. A tenant with four hundred
    categories times three prompts each is a real shape, and the failure without
    a bound is a single allocation proportional to the taxonomy."""

    #: §27.1 budgets classification as CPU-bound and under this. Recorded here so
    #: the validation harness measures against the stated budget rather than
    #: against a number invented in the harness.
    latency_budget_seconds: float = Field(default=10.0, gt=0)

    @property
    def max_resident_bytes(self) -> int:
        return self.max_resident_mb * 1024 * 1024


class OllamaSettings(BaseModel):
    """Local LLM used by the Investigation Agent (Blueprint §12.4)."""

    base_url: str = "http://host.docker.internal:11434"
    model: str = "llama3.1:8b"
    request_timeout_seconds: float = Field(default=90.0, gt=0)
    # A hung LLM must never hold the pipeline open; on timeout the ambiguous
    # case routes to human review (§27.3).
    connect_timeout_seconds: float = Field(default=5.0, gt=0)


class AgentSettings(BaseModel):
    """Time limits for the Investigation Agent (Phase 16, §27.1).

    The run budget is below §27.1's 90 seconds on purpose: that promise starts
    when the report is submitted, not when the agent starts.
    """

    run_budget_seconds: float = Field(default=75.0, gt=0, le=90)
    #: One question to the model, loading it included.
    model_call_timeout_seconds: float = Field(default=45.0, gt=0, le=90)


class OsmSettings(BaseModel):
    """The OpenStreetMap enrichment cache (B-12.4, Blueprint §13.1).

    **Everything here is operational, and nothing here changes a score.** That
    split is deliberate and it is the same one ``severity.stage`` already makes
    when it reads ``_CLUSTER_COUNT_CAP`` from a model default rather than from
    live settings: a value that influences a severity score must not be an
    environment variable, or the same complaint scores differently on two
    workers and the recorded ``policy_version`` explains neither number. The
    road-class scale and the POI radius are therefore **not** here — they live
    in ``enrichment.scales`` as documented constants. What is here is where to
    fetch from, how long to wait, how big a square to fetch, and when to stop
    retrying, none of which a score depends on.

    **``enabled`` gates the outbound half only.** Reading the cache is free and
    always on; turning this off stops the warmer from making requests, which
    leaves the enrichment permanently degraded and *says so* on every score. It
    exists because a deployment with no egress, or one that would rather load a
    regional extract by other means, must be able to run the pipeline without
    a background task failing every five minutes.
    """

    enabled: bool = True

    #: Overpass is the read API for OSM. The public instance is run by
    #: volunteers under a fair-use policy, which is why `warm_batch_size`
    #: defaults to one square per tick and why `tile_ttl_days` is measured in
    #: weeks: a deployment of any size should point this at its own instance.
    overpass_url: str = "https://overpass-api.de/api/interpreter"

    #: Overpass commonly takes tens of seconds for a cold query and answers with
    #: a 429 or a queue notice when busy. The timeout is therefore generous — it
    #: is a background task and nothing waits on it — while the *connect*
    #: timeout stays short, because an unreachable host should be recorded as a
    #: failure quickly rather than occupying the task for a minute.
    request_timeout_seconds: float = Field(default=60.0, gt=0)
    connect_timeout_seconds: float = Field(default=5.0, gt=0)

    #: Slippy-tile zoom for the cache grid. 14 is about 2.4 km on a side at the
    #: equator and about 2.0 km at Pune's latitude — small enough that one fetch
    #: is a modest query and that an unmapped square is genuinely unmapped,
    #: large enough that a ward is tens of tiles rather than thousands. Bounded
    #: below 10 because a zoom-8 square is 150 km wide and Overpass would refuse
    #: it, and above 18 because the per-tile overhead would dominate.
    tile_zoom: int = Field(default=14, ge=10, le=18)

    #: How long a fetched square is trusted. OSM changes continuously but the
    #: things being measured — a road's class, whether there is a school — move
    #: on the timescale of municipal works, not of edits. Thirty days keeps the
    #: refresh load proportionate to that.
    tile_ttl_days: int = Field(default=30, gt=0)

    #: Attempts before a square is left `failed` and stops being retried. A
    #: permanently failing tile is almost always a malformed query or a boundary
    #: problem rather than a blip, and retrying it on every tick turns one bad
    #: square into sustained load against a service that asked us not to.
    max_fetch_attempts: int = Field(default=3, gt=0)

    #: Squares fetched per warmer tick. One, deliberately: see `overpass_url`.
    warm_batch_size: int = Field(default=1, gt=0)

    #: The ``amenity`` values fetched as sensitive places. §13.1 calls for
    #: "a school, hospital, or other place where harm is more likely", which is
    #: a judgement that differs between a municipality and an industrial park —
    #: so it is configuration rather than a literal in the domain packages.
    poi_amenities: Annotated[tuple[str, ...], NoDecode] = (
        "school",
        "kindergarten",
        "college",
        "university",
        "hospital",
        "clinic",
        "doctors",
    )

    @field_validator("poi_amenities", mode="before")
    @classmethod
    def _accept_csv(cls, value: Any) -> Any:
        """A comma-separated env value, not JSON. See ``_sequence_from_env``."""
        return _sequence_from_env(value)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEMESIS_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        frozen=True,
    )

    # --- runtime -----------------------------------------------------------
    app_env: AppEnv = "local"
    log_level: LogLevel = "INFO"
    service_name: str = "nemesis-api"

    service_version: str = __version__
    """Sourced from the package, never restated.

    This value reaches the ``/health`` response, the OpenAPI document, and the
    OTel ``service.version`` resource attribute. Restating the number here — as
    it was — meant the running service could report a version the artefact did
    not have, which is a lie told at exactly the moment somebody is trying to
    work out what changed. A test asserts the package and ``pyproject.toml``
    agree, so there is one number in one place."""

    # Permissive default for local browser clients; a pilot deployment must set
    # an explicit origin list. Validated below so production cannot ship "*".
    cors_allow_origins: Annotated[tuple[str, ...], NoDecode] = ("http://localhost:3000",)

    # --- datastores --------------------------------------------------------
    database_url: str = "postgresql+asyncpg://nemesis:nemesis@postgres:5432/nemesis"
    database_pool_size: int = Field(default=10, ge=1)
    database_max_overflow: int = Field(default=5, ge=0)
    redis_url: str = "redis://redis:6379/0"

    # --- storage -----------------------------------------------------------
    upload_dir: Path = Path("/data/uploads")
    model_cache_dir: Path = Path("/models")

    # --- auth --------------------------------------------------------------
    jwt_secret: SecretStr = SecretStr("dev-only-insecure-secret-change-me")
    jwt_algorithm: str = "HS256"
    jwt_ttl_seconds: int = Field(default=3600, gt=0)

    control_plane_token: SecretStr = SecretStr("dev-only-insecure-control-plane-token-change-me")
    """Shared secret guarding every control-plane *write* (Phase 5).

    **This is not authentication and is not pretending to be.** Phase 13 owns
    identity; until it lands there is no token to read an operator claim from,
    and the same argument ``api.deps`` makes about ``X-Tenant-ID`` applies here.

    The alternative was ADR-0009's answer for feature flags — CLI-only mutation
    — and it was rejected for this surface specifically: the Phase 5 gate is
    that a solutions engineer onboards a customer *without opening an editor*,
    and "shell into the container" is a worse version of the thing the phase
    exists to remove. A shared secret is a real, if blunt, control: it stops an
    unauthenticated caller creating tenants, and it is one dependency for Phase
    13 to delete.

    What it deliberately does not do is authorise anything per-operator, which
    is why every control-plane mutation still writes an event naming what
    changed. Reads are token-free and tenant-scoped like the rest of the API.

    The production validator below refuses to boot a pilot with this default,
    exactly as it does for the JWT secret."""

    webhook_signing_key: SecretStr = SecretStr("dev-only-insecure-webhook-signing-key-change-me")
    """Root key every webhook endpoint's signing secret is derived from (Phase 4).

    **Nothing signing-related is stored at rest.** An endpoint's secret is
    ``HMAC(this key, endpoint_id || secret_version)``, so a database dump reveals
    no signing material and rotating one endpoint's secret is an integer
    increment. The cost is that this key is now the whole system's webhook
    authenticity: rotating *it* invalidates every subscriber's verification at
    once, which is why ``docs/SECRETS.md`` states that blast radius rather than
    leaving it to be discovered.

    The production validator below refuses to boot a pilot with this default,
    for the same reason it refuses the JWT secret: a well-known signing key means
    anybody can forge a payload that a tenant's handler will accept as ours.
    """

    # --- nested groups -----------------------------------------------------
    ingest: IngestSettings = IngestSettings()
    rate_limit: RateLimitSettings = RateLimitSettings()
    public_api: PublicApiSettings = PublicApiSettings()
    webhooks: WebhookSettings = WebhookSettings()
    dedup: DedupSettings = DedupSettings()
    severity: SeveritySettings = SeveritySettings()
    models: ModelSettings = ModelSettings()
    perception: PerceptionSettings = PerceptionSettings()
    ollama: OllamaSettings = OllamaSettings()
    agent: AgentSettings = AgentSettings()
    osm: OsmSettings = OsmSettings()
    identity: IdentitySettings = IdentitySettings()
    otel: OtelSettings = OtelSettings()
    flags: FeatureFlagSettings = FeatureFlagSettings()

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def _accept_csv(cls, value: Any) -> Any:
        """A comma-separated env value, not JSON. See ``_sequence_from_env``."""
        return _sequence_from_env(value)

    @model_validator(mode="after")
    def _production_safety(self) -> Settings:
        """Refuse to start a pilot deployment with development defaults.

        These are the two mistakes that are trivial to make and expensive to
        discover: shipping the well-known dev signing key, and shipping a
        wildcard CORS policy in front of citizen data.
        """
        if self.app_env == "pilot":
            if "change-me" in self.jwt_secret.get_secret_value():
                raise ValueError(
                    "refusing to start: the development JWT secret is still set. "
                    "Set NEMESIS_JWT_SECRET to a generated value."
                )
            if "change-me" in self.control_plane_token.get_secret_value():
                raise ValueError(
                    "refusing to start: the development control-plane token is still "
                    "set. It guards tenant provisioning and every taxonomy write. "
                    "Set NEMESIS_CONTROL_PLANE_TOKEN to a generated value."
                )
            if "change-me" in self.webhook_signing_key.get_secret_value():
                raise ValueError(
                    "refusing to start: the development webhook signing key is still "
                    "set. Every tenant's webhook secret derives from it, so a "
                    "well-known value lets anybody forge a payload their handler "
                    "will accept as ours. Set NEMESIS_WEBHOOK_SIGNING_KEY."
                )
            if self.webhooks.allow_private_network_targets:
                raise ValueError(
                    "refusing to start: webhook delivery to private network targets "
                    "is enabled. A webhook URL is tenant-supplied, so this turns the "
                    "deployment into an SSRF proxy for its own internal network and "
                    "cloud metadata endpoint. Unset "
                    "NEMESIS_WEBHOOKS__ALLOW_PRIVATE_NETWORK_TARGETS."
                )
            if "*" in self.cors_allow_origins:
                raise ValueError(
                    "refusing to start: wildcard CORS origin in a pilot "
                    "deployment. Set NEMESIS_CORS_ALLOW_ORIGINS explicitly."
                )
        return self

    @property
    def is_production_like(self) -> bool:
        return self.app_env == "pilot"

    @property
    def sync_database_url(self) -> str:
        """Alembic and test bootstrap run on the sync driver."""
        return self.database_url.replace("+asyncpg", "+psycopg")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide singleton. Cached so config is parsed and validated once."""
    return Settings()
