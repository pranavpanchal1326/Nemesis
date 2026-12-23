# ADR-0080 — Deploy to an in-country hyperscaler region, on managed containers

- **Status:** Proposed. The project owner accepts it (delivery plan §6, decision 1)
- **Date:** 2026-12-09
- **Owner:** SRE · SEC
- **Blueprint:** §27, §22, Phase 1b

## Context

Phase 1b (cloud environments and promotion) has been deferred since Phase 1a
with one trigger: *a deploy target is chosen*. Everything behind it waits on
that choice: infrastructure as code, build-once promotion, per-PR preview
environments, automatic rollback, a secret manager, always-on observability,
and with them delivery phase D7 and the disaster-recovery drills in D8. The
delivery plan puts D7 on the path to a release candidate, so the choice is now
on the critical path. It is not a technical question waiting for more data.

What the system needs from a target, taken from the code as it stands:

| Need | Why | Source |
|---|---|---|
| Postgres 17 with **PostGIS and pgvector ≥ 0.8 in one database** | dedup joins geometry and embeddings in one plan; `halfvec` and iterative index scans need 0.8 | ADR-0001, ADR-0012, `infra/postgres/Dockerfile` |
| Redis | Celery broker, rate limits, realtime fan-out | ADR-0004 |
| OCI containers, five backend roles plus the Next.js frontend | api, worker-io, worker-ml, beat, relay, webhooks; the BFF holds the session (ADR-0079) | `docker-compose.yml` |
| A **3 GB, CPU-only** worker | CLIP, Whisper and e5 run on CPU by design; no GPU in the request path | ADR-0051, `docs/HARDWARE.md` |
| A secret manager | the contract in `nemesis/deployment.py`: 13 variables, 5 of them secrets | `docs/SECRETS.md` |
| Data held in India | the buyers are Indian municipal bodies, under the DPDP Act and government cloud procurement rules | Phase 26 |

What it does **not** need yet is a GPU. The only model that wants one is the
local LLM, and its one consumer is the Investigation Agent (Phase 16, not
started). That keeps the launch deployment ordinary.

## Decision

1. **An in-country region of a hyperscaler empanelled for Indian government
   workloads**, with a second in-country region for disaster recovery.
   Recommended: **AWS Mumbai (`ap-south-1`) primary, Hyderabad (`ap-south-2`)
   DR**. The named alternative is **Azure Central India (Pune) with South India
   for DR**, and it should win if the first city's procurement prefers it. That
   is the realistic tie-breaker, and nothing below depends on which one is chosen.
2. **Managed services for state; containers for everything else.** Managed
   PostgreSQL (RDS, or Azure Database for PostgreSQL Flexible Server) and managed
   Redis. The six application roles run as containers on a managed orchestrator
   (ECS on Fargate, or Azure Container Apps), with `worker-ml` on a
   memory-sized capacity class. Images are the ones CI already builds from the
   hash-pinned locks, promoted by digest and never rebuilt per environment.
3. **OpenTofu, with the provider boundary in one place.** One module per
   environment (`preview`, `staging`, `production`) composed from modules that
   are the only code naming a provider. Above that layer, nothing in the
   repository learns which cloud it runs on: configuration still arrives
   through the deployment contract in `nemesis/deployment.py`.
4. **The provider's secret manager** feeds the deployment contract, so `nem
   parity` stays the check that a deployed environment supplies every variable.
5. **On-premises and state data centres are a supported variant later, not the
   primary target.** The same images and the same contract run there; what is
   lost is the managed database and fast provisioning, which per-PR previews
   and the Phase 1b rebuild gate depend on.

## Must be verified before this is accepted

The recommendation stands or falls on these. Each is a lookup, not a project.

- The managed Postgres offers **PostgreSQL 17 with pgvector ≥ 0.8 and
  PostGIS** in the chosen region. If it does not, the fallback is Postgres on a
  VM built from `infra/postgres/Dockerfile`, which gives up managed backups and
  point-in-time recovery. That cost has to be written down if it is paid.
- The provider's **current MeitY empanelment** covers the chosen regions.
- The **first city's procurement constraint**. A municipal body may be bound to
  a particular provider or to its state data centre. If so, that answer replaces
  point 1, and points 2 to 5 still hold.

## Alternatives considered

- **One VM per environment running `docker compose`.** Cheapest and closest to
  today. Rejected as the target because Phase 1b's gate needs rolling deploys,
  automatic rollback and rebuild-from-code, all of which would be hand-built on
  top of compose, along with backups, failover and patching of a self-run
  database.
- **On-premises or a state data centre as the primary.** Kept as the later
  variant in point 5. As the primary it removes the managed database and makes
  per-PR preview environments impractical.
- **Developer platforms (Fly.io, Render, Vercel for the frontend).** Fast to
  start, but they offer no basis for an Indian government buyer's residency and
  empanelment questions. Splitting the BFF from the API's network would also put
  the session-carrying hop on the public internet.
- **Kubernetes (EKS or AKS) from the start.** It does everything Phase 1b needs,
  at the cost of running a cluster with no one yet to run it. The managed
  container services cover the gate. If they stop being enough, moving is a
  change of deploy target for the same images.

## Consequences

- Phase 1b is unblocked, and with it D7 and the DR drills in D8.
- Cost is dominated by the managed database and `worker-ml`'s memory class, not
  by the API. A GPU cost appears only when Phase 16 needs the LLM in a deployed
  environment, which needs an ADR of its own (managed model endpoint or a GPU
  capacity class).
- ADR-0007 (opt-in observability) is superseded for deployed environments when
  Phase 1b lands, as Phase 1b already states.
- The provider boundary is a rule with a check: a reviewer rejects any
  provider name outside the OpenTofu provider modules, and Phase 1b adds that
  check to CI.
