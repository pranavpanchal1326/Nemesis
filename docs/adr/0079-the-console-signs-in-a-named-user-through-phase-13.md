# 0079 — The console signs in a named user through Phase 13

- **Status:** Accepted
- **Date:** 2026-12-09
- **Owner:** PROD · SEC
- **Blueprint:** §E14.1, §E19, §25; ADR-0040, ADR-0063–0067
- **Supersedes:** ADR-0062
- **Taken at:** `docs/reports/team-audit-2026-12-09.md`, finding FE-1

## Context

ADR-0062 closed audit finding F5 with one shared passphrase and an HMAC cookie
that recorded *that* somebody had signed in. It said plainly that it was right
for a pilot and wrong for a deployment that must answer "who approved this",
and it named Phase 13 as the thing that would retire it.

Phase 13 shipped (ADR-0063 to ADR-0067): users, a role library, scoped grants,
`POST /auth/token`, refresh rotation with reuse detection, and
`GET /auth/session`. The console did not follow. Three consequences:

1. **Every privileged write was attributed to nobody.** The BFF went on sending
   the shared `X-Control-Plane-Token`, which `requires_or_control_plane_token`
   accepts during the migration and logs as deprecated. A policy activation or a
   taxonomy change carried `actor_label` and no actor.
2. **The review queue could not work against a Phase 13 backend.**
   `GET /review/queue` declares `requires("review:read")`, which has no shared-
   token fallback. The console read it with no credential at all.
3. **Scoped grants did nothing in the UI.** A ward-scoped reviewer and a
   tenant administrator saw the same console, because the console had no idea
   who either was.

## Decision

**The console signs in a person, and acts as that person.**

- `/sign-in` takes an email and a password and the BFF exchanges them at
  `POST /api/v1/auth/token`, sending `NEMESIS_TENANT_ID` as `X-Tenant-ID`
  (an email alone does not name a tenant). There is no shared passphrase.
- The access and refresh tokens are kept server-side in the existing
  `nemesis_console` cookie, **sealed with AES-256-GCM** under a key derived by
  HKDF from `NEMESIS_CONSOLE_SECRET`. Encrypted rather than signed because the
  cookie now holds bearer credentials, and a cookie that leaks to a proxy log or
  a HAR file must not leak a usable token. httpOnly, `SameSite=strict`, and
  lives as long as the refresh token.
- Every privileged upstream call carries the person's own
  `Authorization: Bearer` (`operatorHeaders()`), replacing `controlPlaneHeaders()`.
  The frontend no longer knows the control-plane token exists.
- `src/proxy.ts` rotates the access token shortly before it expires, because a
  server component cannot write a cookie. It decides nothing: no redirects, and
  a cookie that will not open or a refresh the backend refuses is deleted.
- The gate stays in `(console)/layout.tsx`, as ADR-0062 argued, and now asks
  `GET /auth/session` rather than trusting the cookie, so a session revoked
  elsewhere closes the console on the next navigation.
- The rail, the command palette and the screen body render from the session's
  *effective* permission set (`Screen.permission`). **This is rendering, never
  authorisation**: the backend's field comment on that set says so, and the
  backend refuses every read and write on its own authority.
- An impersonated session renders a non-dismissible banner naming the support
  engineer (closes HANDOVER G10's missing surface).
- Sign-out revokes this session upstream (`POST /auth/logout`, not
  `logout-all`) and deletes the cookie whatever the API answered.
- Sign-in and sign-out refuse a POST whose `Origin` names another host. The
  cookie's `SameSite=strict` protects requests that carry it; sign-in is the one
  request that does not, so it is the one login CSRF targets.
- `nem console-operator` creates a city user with a generated password printed
  once. `identity.bootstrap` only makes the platform operator, which lives in
  the system tenant and cannot see a complaint.

## Consequences

- **The refresh is single-flight per process.** The backend revokes a whole
  session family when a refresh token is presented twice, and a page load is
  several concurrent requests. `session-refresh.ts` shares one rotation between
  concurrent requests and remembers its result for 30 seconds. **Two frontend
  instances without session affinity can still race**, and the loser signs the
  user out. A multi-instance deployment needs sticky sessions until the backend
  offers a reuse grace window of its own.
- **`must_change_password` is not yet acted on.** The flag is returned by the
  JSON sign-in path and nothing in the console asks for a new password. Follow-up.
  *Resolved at D1:* the form sign-in sends a flagged account to
  `/console/account?must=1`, which asks for a new password through
  `POST /api/session/password` (current password required; every other session
  of the user is revoked by the upstream).
- **OIDC sign-in is not wired.** The backend's `/auth/oidc/*` exists and the
  door offers only the password form. Follow-up, when a deployment has a provider.
  *Resolved at D1:* ADR-0082 adds a button for each provider the city registered.
- **The shared control-plane token can now be removed from deployments that run
  this console** (ADR-0066's removal condition). Nothing here removes it from the
  backend.
- The e2e suite needs a real user: `NEMESIS_E2E_EMAIL` and
  `NEMESIS_E2E_PASSWORD`, with no default, because a default would be a known
  password in the repository.
- `NEMESIS_CONSOLE_PASSPHRASE`, `NEMESIS_CONSOLE_SESSION_SECONDS` and the
  frontend's `NEMESIS_CONTROL_PLANE_TOKEN` are gone. Existing ADR-0062 cookies
  fail to open and read as signed out, which is the correct migration.
