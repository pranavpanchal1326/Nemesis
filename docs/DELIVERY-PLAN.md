# NEMESIS — Delivery plan to 1.0

**Date:** 2026-12-09 · **Status:** proposed, awaiting decisions in §6
**Relationship to other plans:** [`PHASES.md`](PHASES.md) stays the plan of
record and owns every exit gate. [`BACKLOG.md`](BACKLOG.md) owns the tasks. This
document only answers **in what order, in what groups, and when is it done** —
for the backend and the frontend together, which no other document does.
Inputs: [`reports/team-audit-2026-12-09.md`](reports/team-audit-2026-12-09.md).

---

## 1 · The answer

**Ten delivery phases, D0 to D9**, grouped into **four releases**:

| Release | Phases | What it means |
|---|---|---|
| **Alpha** | D0–D1 | Every backend feature that exists has a working screen. The core loop runs end to end through the UI. |
| **Beta** | D2–D4 | Intelligence and accountability are complete. A pilot city could use it with supervision. |
| **Release candidate** | D5–D7 | Analytics, security, privacy, cloud and tenant operations. A city could buy it. |
| **1.0** | D8–D9 | Measured performance, audited accessibility, tested with real users, certified. |

The 31 engineering phases in `PHASES.md` are not renumbered. Each delivery phase
below closes a named set of them, plus the audit findings (FE-n) and handover gaps
(G-n) that belong with them.

### Why ten, and why these boundaries

A senior team groups work so that **every phase ends in something a person can
use and a gate can check**. Three rules produced the boundaries:

1. **No backend phase closes without its screen.** Track E was closed before
   Phases 12–15 shipped, which is how the frontend ended up four phases behind.
   From here on, a backend feature with no UI is not done.
2. **Work with long lead times starts on day one.** The photo corpus, the
   accessibility audit, the usability sessions, the pen test and the DPDP legal
   review all need people or data outside this repository. They are booked in D0
   and land when their phase needs them.
3. **Each phase is two to seven weeks.** Shorter is overhead. Longer cannot be
   reviewed as one unit.

### What "perfect" means here

"Perfect" cannot be a gate. These numbers can, and 1.0 ships when all of them hold:

| Area | 1.0 bar |
|---|---|
| Backend tests | ≥ 85 % coverage (current floor), **mutation score ≥ 70 %** on scoring, dedup, authorisation and the hash chain |
| Contracts | Consumer-driven contract tests between BFF and API; generated client drift fails CI (already does) |
| Latency | Every §27.1 budget held as a `k6` CI threshold at target volume |
| Resilience | Every §27.3 runbook scenario passes as an automated fault-injection test |
| Recovery | Full restore within stated RTO/RPO, drilled and timed |
| Security | No high-severity finding open; pen test remediated or formally accepted; RLS proven |
| Privacy | Erasure within the statutory window without breaking chain integrity |
| Frontend quality | Lighthouse ≥ 90 performance and accessibility on every route family; zero `any`; Storybook coverage for every §E26 contract |
| Accessibility | WCAG 2.2 AA **audited by a person**, not only by `axe` |
| Usability | Measured task success from real field staff and department users, findings tracked to closure |
| 3D | Frame budget met on the reference laptop, or a published, accepted deviation |
| Honesty | Every claim in `README.md` and §44 traces to a passing test or a shipped artefact |

---

## 2 · The phases

Sizes: **S** ≤ 1 week, **M** 2–3 weeks, **L** 4–5 weeks, **XL** 6–8 weeks, all
for the team in §4. Each phase lists its exit gate. Items in *italics* need
people or data from outside the team.

### D0 · Stabilise and baseline · **S** · Alpha

Get the ground flat before building on it.

- Land the reproducible-build branch (lock files, Dockerfiles, CI) as its own PR
- Land console sign-in (ADR-0079) as its own PR; create the e2e user in CI
- Python 3.12 and `ruff` on every developer machine; `nem doctor` enforces it
- Fix the docs drift: the `PHASES.md` track map, `HANDOVER.md` §2 counts, `CHANGELOG.md` (G9)
- Silent-skip guard for the integration suite (B-S6)
- **Decide the deploy target** (unblocks Phase 1b)
- *Book now:* photo corpus sourcing (G1), licensed spoken audio (G3), WCAG auditor (A15), usability participants (A16), pen-test vendor, DPDP legal review

**Gate:** `main` is green including Playwright e2e against a live stack with a
real signed-in user; `nem up && nem seed-demo && nem console-operator` gives a
working console from a clean checkout.

### D1 · Frontend catch-up · **L** · Alpha

Every shipped backend capability gets its screen. Closes the UI half of Phases 12–15.

- **Work board** (Phase 14, FE-2): views, bulk transitions, assignment with ranked candidates, budget; live through the five work-order events
- **Closure console** (Phase 15, FE-5): evidence, SSIM delta, the auto-confirmed vs citizen-confirmed distinction
- **Citizen confirmation** (G16, FE-3): prompt on `/t/[id]`, in-app inbox, streak
- **Roles and grants** screen (Phase 13): users, roles, scoped grants, delegation, impersonation sessions visible to the tenant
- **Severity breakdown** rendered from the real `SeverityBreakdown` (FE-6)
- Clay scene reads `auto_confirmed` (G18, FE-4)
- Change-password flow and OIDC sign-in button (ADR-0079 follow-ups)
- `screens.ts` statuses updated as each screen is wired (FE-9)

**Gate:** Playwright drives **submit → classify → cluster → score → route →
assign → execute → SSIM verify → citizen confirm → public record** entirely
through the UI, as three different signed-in roles, and every screen in the rail
reads real data.

**Where the gate stands (2026-12-23): met but for one step.** `nem journey`
drives the whole sentence against the running pipeline, as a department head, a
field worker and a zone officer, with a resident at both ends. The crew
photographs the repair at `/field`. Nothing there can say which job the
photograph is evidence for, because the field app does not list anybody's jobs
yet, so that link is made over HTTP with the crew member's own token
(`scripts/field_evidence.py`). A job list and an "attach to this job" control on
`/field` close it. The run needs the models, so it is not in CI, whose live job
boots none; run it before a release.

### D2 · Data foundations · **M** (runs alongside D1) · Beta

The intelligence phases are blocked on data, not on code.

- *Photo corpus* (G1, B-10.1), with licensing recorded; image modality measured; dedup `image_weight` exercised
- **Distant-face blur** below 80 px (G2) — a privacy obligation, not a feature
- *Licensed spoken audio*: transcription quality measured (G3); Whisper length ceiling enforced to match §27.1 (G5)
- Marathi accuracy gap diagnosed (G4)

**Gate:** published F1 for the image modality on a held-out split; face-blur
recall at ≥ 80 px **and** below it meets the §22.1 target; transcription WER
published per language.

### D3 · Intelligence · **XL** · Beta

Closes **Phase 11** and **Phase 16**.

- Labelling pipeline from review decisions, merge overrides, disputes and closures; versioned datasets; drift detection; champion/challenger
- Investigation Agent: ~~LangGraph over~~ local `llama3.1:8b`, tool registry, replayable trace, evaluation harness, prompt-injection suite
  - *2026-12-24:* first slice, unclear duplicates only. LangGraph dropped (ADR-0087). The additional-photo tool waits for G16. The real model scored 7 of 16. Still owed: a prompt or model that does better, and a fix for the 174 s cold start
- Wire the ambiguous dedup band to the agent (B-16.8)
- **UI:** agent trace viewer in the review screen; model performance per tenant on the Area screen

**Gate:** Phase 11's and Phase 16's gates from `PHASES.md`, plus the agent's
step-by-step trace readable by a reviewer in the console.

### D4 · Accountability · **L** · Beta

Closes **Phase 17** and the accountability gaps.

- Contractor profiles, rate-card anomalies, entity resolution (internal), budget transparency, equity flag
- **Appeal workflow in the same phase**, as §6.5 requires
- Cluster-to-cluster merge (G6), so a citizen is never asked twice
- Citizen device identity hardened before money attaches to it (G15)
- **UI:** Integrity and Money screens wired (FE: §E19.5, §E19.6); public contractor page on real data; closure dissolve scene, rendering the two endings differently (FE-14)

**Gate:** Phase 17's gate; the contractor rating keeps auto-confirmed and
citizen-confirmed closures distinguishable (G17); a contested flag disappears
from public view pending review, proven through the UI.

### D5 · Analytics · **XL** · Release candidate

Closes **Phase 23** and **Phase 24**.

- CDC to an analytical store, governed metrics layer, data-quality monitoring
- Work-order projection drift sweep (G13)
- Experiment framework; first experiment on the resolution streak
- **UI:** Reports builder and the analytics half of the Area screen; tenant-facing dashboards

**Gate:** Phases 23 and 24's gates; the same KPI on a dashboard, an API and a
printed report provably agree.

### D6 · Security and privacy · **XL** · Release candidate

Closes **Phase 25** and **Phase 26**.

- Postgres RLS on the highest-risk tables; tenant guard tested against CTEs, `UNION` and `exists()` (G14)
- Every §25.1 threat mapped to a test; `toxiproxy` fault injection
- **CSP and security headers** (FE-8), started earlier if convenient
- Remove the shared control-plane token from the backend (G11, ADR-0066)
- Consent registry, data-subject requests with cryptographic erasure, automated retention, breach drill
- *Third-party pen test* and *DPDP legal review*, booked in D0

**Gate:** Phases 25 and 26's gates; no high-severity finding open.

### D7 · Platform and tenant operations · **L** · Release candidate

Closes **Phase 1b** and **Phase 27**.

- Infrastructure as code for dev, staging and production; build once, promote the same artefact; preview environments; automated rollback
- Secret manager; always-on observability; on-call routing
- Self-serve provisioning, usage metering, invoicing integration, **support console** (impersonation is already audited and now visible)

**Gate:** Phases 1b and 27's gates; a new tenant goes live with no engineer involved.

### D8 · Performance, resilience and experience quality · **L** · 1.0

Closes **Phase 28** and every frontend quality item.

- `k6` budgets in CI; capacity model; timed restore drill; game day
- Clay scene frame rate (FE-10): zoom-level clustering, then a published deviation if hardware still refuses
- CSS consolidation onto tokens and Tailwind (FE-11); bundle split so citizen and field routes load no 3D (FE-12)
- *WCAG 2.2 AA audit* (A15), including 2.5.7 Dragging alternatives for the clay camera; fixes landed
- *Usability sessions* (A16): task success measured, findings fixed
- Mutation testing (B-S2) and consumer contract tests (B-S3) at their 1.0 bars

**Gate:** every row of the 1.0 bar in §1 except "Honesty" holds.

### D9 · Release certification · **M** · 1.0

Closes **Phase 29**.

- Deterministic seed with 12 months of history, three structurally different tenants
- Full e2e on the demo laptop, on battery, Wi-Fi off; kill-and-restart across every service
- §44 REAL/SIMULATED/ROADMAP reconciled line by line (G8); README claims traced
- Operator documentation, one-command bootstrap, recorded fallback demo

**Gate:** Phase 29's gate, and the "Honesty" row of §1.

---

## 3 · Order and overlap

```
Week:  0    4    8    12   16   20   24   28   32
D0     ██
D1       ██████
D2       █████                 (data, parallel to D1)
D3              ████████        (needs D2)
D4              ██████          (needs D1)
D5                    ████████  (needs D4 for contractor metrics)
D6                    ████████  (needs D4 for Phase 25)
D7          ██████████          (starts once D0 picks a deploy target)
D8                            ██████
D9                                  ███
```

**Critical path:** D0 → D1 → D4 → D6 → D8 → D9, about **28 weeks**.
D2/D3, D5 and D7 run beside it. Milestones fall roughly at:

| Milestone | Week |
|---|---|
| Alpha (D0–D1 done) | ~7 |
| Beta (D2–D4 done) | ~16 |
| Release candidate (D5–D7 done) | ~24 |
| **1.0** | **~31** |

## 4 · Team and timeline honesty

The weeks above assume **six people**: two backend, two frontend, one data/ML,
and one split between SRE and security. That is a small senior product team.

| Team | Realistic time to 1.0 |
|---|---|
| Six people, as above | **7–8 months** |
| Three people | 12–15 months |
| One developer with AI assistance | 18–24 months, and the external items (corpus, audit, pen test, usability) still need other people |

The external items set a floor no team size removes. If they are not booked in
D0, they become the critical path at D8.

## 5 · How the work runs

- **Every phase starts with a one-page brief** (scope, gate, risks) and ends with a **gate review**: the gate is run, the result is published in `reports/`, and failing numbers are published rather than relaxed, as `PHASES.md` already requires.
- **One PR per coherent change**, behind CI; no phase merges with a red gate.
- **Backend and its screen ship together.** A backend PR that adds an event names the screen that renders it, or adds it to `UNSURFACED` with a reason.
- **Weekly:** risk review of the lead-time items. **Per phase:** update §44, `HANDOVER.md` and `CHANGELOG.md` as part of done, not at the end.
- **Scope changes** are written into this file with a date, never silently.

## 6 · Decisions needed before D0 can finish

| # | Decision | Why it blocks |
|---|---|---|
| 1 | **Deploy target** (cloud provider or on-premises). **Proposed in ADR-0080:** an in-country hyperscaler region on managed containers, AWS Mumbai recommended. Three checks listed there before acceptance | Phase 1b, and with it D7 and the DR drills in D8 |
| 2 | **Team size and roles** | Turns §3 into dates |
| 3 | **Is Phase 24 (experimentation) in 1.0?** | It is the easiest phase to move to 1.1 and saves ~3 weeks. Recommended: move it |
| 4 | **Is invoicing integration (part of Phase 27) in 1.0?** | A pilot can run on manual invoicing. Recommended: metering in 1.0, invoicing in 1.1 |
| 5 | **Budget for the external items** | Corpus licensing, auditor, pen test, legal review, participant incentives |

With decisions 3 and 4 taken as recommended, 1.0 moves about four weeks earlier.
