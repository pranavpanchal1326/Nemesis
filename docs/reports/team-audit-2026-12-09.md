# Team audit — 2026-12-09

**Branch:** `fix/ci-reproducible-builds` (on top of `9f61081`, Phase 15 merged)
**Scope:** roadmap status, backend/infra health, frontend, in depth
**Method:** read `PHASES.md`, `HANDOVER.md`, `BACKLOG.md` and the reports; read the
frontend source; ran the frontend gates. Not run here: the backend suite (no Python
3.12 or `ruff` on this host), Playwright E2E, Lighthouse, or the live stack.
Backend health figures come from `HANDOVER.md`, not from a fresh run.
Previous audit: [`senior-audit-2026-11-24.md`](senior-audit-2026-11-24.md).

---

## 1 · Phase scorecard: 11 of 31 remain

The plan of record has **31 phases** (0, 1a, 1b, 2–29).

| State | Count | Phases |
|---|---:|---|
| ✅ Gated (backend) | 15 | 0, 1a, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 13, 14, 15 |
| ✅ Shipped with carried clauses (Track E) | 5 | 18, 19, 20, 21, 22 (A15 and A16 open, 60 fps gate failed, closure dissolve not built) |
| ⛔ Deferred | 1 | 1b, waiting on a choice of deploy target |
| ❌ Not started | 10 | 11, 16, 17, 23, 24, 25, 26, 27, 28, 29 |

**Remaining: 11 phases.** Using the backlog's own sizes: **5 XL** (11, 16, 23, 26, 29),
**5 L** (17, 24, 25, 27, 28), plus 1b.

| # | Phase | Size | Blocked by | Notes |
|---|---|---|---|---|
| 16 | Investigation Agent | XL | — (9, 10 done) | **Next by dependency.** Needs a prompt-injection suite and an eval harness |
| 17 | Contractor transparency, fraud, equity | L | — (15 done) | Owes G17 (computed rating) and the appeal path |
| 11 | ML platform: labelling, drift | XL | **G1, no photo corpus** | Blocked on data, not on code |
| 23 | Analytics & metrics layer | XL | — | Also owns G13 (drift sweep) and parts of G6 |
| 24 | Experimentation | L | 23 | |
| 25 | Security hardening (RLS, CSP, pen test) | L | 17 | Some items can start now (see §3) |
| 26 | Privacy & DPDP | XL | 23 | G2 face-blur gap is a privacy obligation today |
| 27 | Tenant ops, metering, support console | L | — | Impersonation UI (G10) overlaps |
| 28 | Performance, resilience, DR | L | 25 | Closes G7 (k6, toxiproxy) |
| 29 | Seed, E2E, release certification | XL | all | Needs a working frontend for the full loop |
| 1b | Cloud environments | — | a decision | Not engineering work until a target is chosen |

**The real critical path is not the backend.** Track E was marked closed on
2026-08-26, *before* Phases 12–15 shipped. Four phases of backend capability have
no UI, and Phase 29's gate (submit → … → citizen confirm → public record, end to
end in Playwright) cannot pass until it does. In practice the frontend is
**about four phases behind the backend**, and the roadmap table does not show that.

---

## 2 · Frontend audit

### What is solid

- `tsc --noEmit` is clean, `eslint .` is clean, and **611/611 Vitest tests pass in 35 files** (run today).
- Strict TS with zero `any`, a generated OpenAPI client with a drift check, a token pipeline
  shared with the shaders, and a `Translated` branded type that stops hard-coded copy.
- Unwired screens are honest about it: `devOnly()` makes them 404 in production, and `<NotWired>` labels them.
- Lighthouse budgets run against a production build, and axe runs across densities and scripts.

### Findings, by priority

#### P0: the backend shipped and the UI did not follow

**FE-1 · The console ignores Phase 13 identity.**
`src/generated/api.ts` already has `/api/v1/auth/{password,oidc/*,session,sessions,refresh,logout}`.
Nothing in `src/` calls them. The console still runs on the ADR-0062 shared-password
cookie (`src/server/console-session.ts`), whose own docstring says it fits "a pilot
with a small named team", and the BFF still sends the shared `X-Control-Plane-Token`
on five privileged routes (`src/app/api/control/*`, `src/app/api/policy/*`). Every write is
attributed to "an operator". HANDOVER G11 cannot close while the UI depends on that token.
→ Sign in through `/auth/*`, forward the user's session to the backend, drop
`controlPlaneHeaders()`, and filter the rail by the user's declared permissions.

**FE-2 · Work board (Phase 14) is still a fixture.**
`src/console/screens.ts:74` reads `wiring: { kind: "roadmap", phase: "14" }`, but the client has
the work-order paths (list, views, bulk transitions, assignment, candidates, budget,
assignment distribution, unrouted). HANDOVER §1: "nothing subscribes to the five events it
would render." → Build the kanban against the real endpoints and subscribe through the
existing Zustand realtime store.

**FE-3 · Citizens have no way to confirm a repair (G16).**
Nothing calls `/closures/pending`, `/closures/{id}/response`, `/closures/notifications` or
`/closures/streak`. The citizen half of the product's core loop (§21.2) exists only
as HTTP, so most closures auto-confirm. → Add a confirmation prompt on `/t/[complaintId]`,
an in-app inbox, and the streak.

**FE-4 · The clay scene treats a timeout as agreement (G18).**
`src/clay/live.ts:109` sets `resolved` on `citizen_confirmed` without reading
`auto_confirmed`. On the signature screen, a closure nobody answered looks like one a citizen
agreed to. → Small fix: branch on the flag and give it a distinct resting state.

#### P1: stale wiring and missing safety surfaces

| ID | Finding | Where | Fix |
|---|---|---|---|
| FE-5 | Closure (15) and Roles (13) screens are still fixtures, and so is half of Area (12) | `src/console/screens.ts:67,81,130` | Wire them. Area stays partial until Phase 23 |
| FE-6 | `SeverityWhy` shows "Not wired · Phase 12", but Phase 12 shipped `SeverityBreakdown` | `src/citizen/SeverityWhy.tsx:58,88`, `src/console/CommandView.tsx:114` | Render the real breakdown |
| FE-7 | No impersonation disclosure (G10). A vendor can act as an officer, and the officer sees nothing | console shell | Persistent banner fed by the session read |
| FE-8 | No security headers at all: no CSP, HSTS, `frame-ancestors` or `Referrer-Policy` | `next.config.ts` has no `headers()` | Add them now. A nonce-based CSP has to account for the inline density boot script in `src/app/layout.tsx:41` |
| FE-9 | `screens.ts` wiring statuses are out of date, so production hides 7 of 12 console screens, including ones that now have a backend | `src/console/screens.ts` | Update it as each screen is wired |

#### P2: quality, performance, polish

- **FE-10 · The clay scene renders at ~21 fps with 5,000 pins** (gate: 60). Report: [`clay-frame-rate.md`](clay-frame-rate.md).
  It reaches 63+ fps only up to about 1,000 pins. → Cluster pins by zoom level (5,000 points
  become a few hundred aggregates at city zoom), cut per-instance shader work, and let the tier
  system drop to the deck.gl 2D tier based on *visible pin count* as well as measured fps.
- **FE-11 · About 7,000 lines of hand-written CSS** sit beside Tailwind (`story.css` 1,150,
  `components.css` 648, `citizen.css` 633, `console.css` 618, `portal.css` 617 …). Two styling
  systems drift apart. → Move layout and spacing to Tailwind utilities on the generated tokens,
  and keep bespoke CSS for the press/ink art direction only.
- **FE-12 · Bundle weight.** three, r3f, drei, deck.gl, maplibre, gsap, Theatre and lenis are all runtime
  dependencies. `@theatre/core` belongs only in the story authoring path. → Confirm with a bundle
  analyser that the citizen `/report` route and the field PWA load none of the 3D stack, and lazy-load it elsewhere.
  `/pune-demo/honesty` measured 86–97 on performance; its median passes but its floor does not.
- **FE-13 · WCAG 2.2 AA manual audit (A15) and usability session (A16) have never been run.**
  Both protocols are written. Known expected failure: **2.5.7 Dragging Movements** on the clay
  camera, which needs button or keyboard pan alternatives. These are the only Phase 18 gates still open, and
  they need people, not code.
- **FE-14 · The closure dissolve scene (Phase 20) is unbuilt.** Its blocker (`citizen_confirmed`)
  is gone. Build it *after* FE-4 so both endings render differently.
- **FE-15 · Hygiene.** `frontend/package.json.bak` and `package-lock.json.bak` are untracked leftovers.
  A stale worktree sits at `.claude/worktrees/agitated-yalow-cadd74`. Two `.pptx` files (~9.7 MB) are
  committed to the repository root; move them to Git LFS or a release asset.

---

## 3 · Backend, infra and process

| Pri | Finding | Ref |
|---|---|---|
| P0 | **Distant-face blur recall is 0.00 below 80 px.** Bystanders in street photos are not blurred. This is a legal and privacy issue, not a feature request | G2 / B-G2 |
| P0 | **No photograph corpus.** The image modality is unmeasured, and this blocks Phase 11 | G1 / B-10.1 |
| P1 | Uncommitted reproducible-build work on this branch (lock files, `check_dependency_locks.py`, Dockerfiles, CI). Finish it and open the PR | working tree |
| P1 | Standards declared but not enforced: no k6, mutmut, toxiproxy or contract tests. §27.1 latency is unproven end to end | G7 |
| P1 | A citizen's device header is a bearer token with no revocation. It gets expensive once Phase 17 attaches money to confirmations | G15 |
| P1 | No cluster-to-cluster merge, so a citizen can be asked to confirm the same repair twice | G6 |
| P2 | The tenant guard is untested against CTEs, `UNION` and `exists()` | G14 |
| P2 | This host has neither Python 3.12 nor `ruff`, so the 14 host-side checkers cannot run here | env |
| P2 | **Docs drift.** The `PHASES.md` track map (lines 101–102) lacks ✅ on 14 and 15. `HANDOVER.md` §2 still says "seventeen of thirty-one … thirteen not started" and "Phase 15 uncommitted". The §44 table has not been reconciled since Phase 3 (G8) | docs |

Phase 25 items that can start **now** with no dependency: CSP and security headers (FE-8),
image scanning in CI, and RLS on the two or three highest-risk tables.

---

## 4 · Recommended order

1. **Sprint A, frontend catch-up (the critical path):** FE-1 identity → FE-2 work board →
   FE-3 citizen confirmation → FE-4, FE-5, FE-6, FE-7. Each one wires endpoints that already exist.
2. **In parallel, backend:** finish this branch's PR, then B-G2 (face blur), then start Phase 16.
3. **Sprint B:** FE-8 headers, FE-10 frame rate, book the A15 and A16 sessions (lead time), Phase 17.
4. **Then** 23 → 24/26, 25 → 28, 27, and last 29. Decide on 1b's deploy target before 28,
   because DR drills need a real environment.
