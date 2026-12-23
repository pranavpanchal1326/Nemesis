# 0082 — Single sign-on returns to a page of ours before the console opens

- **Status:** Accepted
- **Date:** 2026-12-23
- **Owner:** PROD · SEC
- **Blueprint:** §E19, §25; ADR-0064, ADR-0079
- **Resolves:** ADR-0079's follow-up "OIDC sign-in is not wired"

## Context

The backend has run the whole OpenID Connect flow since Phase 13 (ADR-0064). It
holds the client secret, the nonce and the PKCE verifier, checks the return
address against an exact list, and accepts each `state` once, for five minutes.
The console offered only a password.

Two facts about browsers shape the console's half:

1. The session cookie is `SameSite=strict` (ADR-0079). A browser withholds such
   a cookie for the whole of a redirect chain that another site began, and the
   return from a provider is exactly that. Redirected straight to `/console`,
   a person who had just signed in would be shown the door again.
2. The backend proves that *somebody* started a flow. It cannot know which
   browser did. An attacker could start one, sign in as themselves, and send a
   victim the return address (login CSRF).

## Decision

- The door draws one button for each provider the city has registered, from
  `GET /auth/providers`, under the name the city gave it. Each is a form post,
  so it works with JavaScript disabled and carries the same `Origin` check as
  the password form.
- **The browser is bound to the flow by a cookie of its own.** `nemesis_sso`
  holds the `state`, is httpOnly, lasts five minutes, and is sent only to
  `/api/session/sso`. It is `SameSite=lax` because the request that must carry
  it is a navigation from another site. A return whose `state` does not match it
  exchanges nothing.
- **The return ends at `/sign-in/welcome`**, which moves on to `/console` by
  itself, without JavaScript, and has a link for a browser that ignores the
  refresh. The navigation that leaves that page is same-site, so it carries the
  session cookie. Relaxing the session cookie to `lax` would have avoided the
  page and weakened every other request to save one.
- The return address is configured, `NEMESIS_OIDC_REDIRECT_URI`, and never built
  from the `Host` header. Unset means no buttons.
- Every failure is one sentence at the door. The reason is in the backend's log.

## Consequences

- A deployment sets the same address in three places: the frontend, the
  backend's `NEMESIS_IDENTITY__OIDC_REDIRECT_URIS`, and the provider. A mismatch
  is refused, not guessed at.
- If the provider list cannot be read, the door shows the password form alone.
- `return_to` is not used. The callback does not return it, so everybody lands on
  the command screen.
- **Not exercised against a real provider.** The issuer must be `https`, which
  the test stack has no way to serve. The round trip was driven once in Chromium
  against a stand-in on another site, with and without JavaScript; the route
  handlers are held by `frontend/tests/sso.test.ts`.
