import "server-only";

import { cookies } from "next/headers";

import { readOperatorTokens, SESSION_COOKIE } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * What the two session route handlers share — ADR-0079.
 *
 * Here rather than exported from a `route.ts`, because a route module may
 * export only its HTTP handlers and segment config: Next's type check refuses
 * anything else, and a helper that lived in one handler's file would be
 * imported by the other through a path that reads like a URL.
 */

/**
 * Sign out. Revokes this session at the API, then deletes the cookie.
 *
 * Revoking matters now in a way it did not under ADR-0062: deleting a cookie
 * forgets a bearer token, it does not end it, and a copy taken before sign-out
 * would otherwise work until its refresh token expired — a fortnight. This
 * session only, not the family (`POST /auth/logout`, not `logout-all`): signing
 * out of the console must not sign the same person out of the field app.
 *
 * The cookie is deleted whatever the API answered. Somebody who pressed "sign
 * out" on a shared terminal must leave it signed out even when the API is down.
 */
export async function signOut(): Promise<void> {
  const tokens = await readOperatorTokens();
  if (tokens !== null) {
    try {
      await upstream.POST("/api/v1/auth/logout", {
        headers: { Authorization: `Bearer ${tokens.accessToken}` },
        cache: "no-store",
      });
    } catch {
      // A thrown error here is this application's own bug (the client already
      // turns an unreachable API into a 503). It must still not keep the
      // cookie alive, so it is swallowed here and the cookie goes below.
    }
  }
  const jar = await cookies();
  jar.delete(SESSION_COOKIE);
}

/**
 * `Origin` must name this host, or be absent.
 *
 * The cookie is `SameSite=strict`, which protects every request that *carries*
 * it — but sign-in is the one request that does not, so SameSite does nothing
 * against a cross-site form that signs a victim into an attacker's account
 * (login CSRF), and nothing against a cross-site form that signs them out.
 *
 * Absent is allowed because a non-browser client (the e2e fixture's
 * `page.request`, a script) does not send it, and such a client is not the
 * threat — that attack needs a victim's browser, and browsers always send
 * `Origin` on a cross-site POST.
 */
export function sameOrigin(request: Request): boolean {
  const origin = request.headers.get("origin");
  if (origin === null) return true;
  const host = request.headers.get("x-forwarded-host") ?? request.headers.get("host");
  if (host === null) return false;
  try {
    return new URL(origin).host === host;
  } catch {
    return false;
  }
}

/** A `303` to a path on this origin. A relative `Location`, so a proxy in
 *  front of the app that rewrites the host does not break the redirect. */
export function seeOther(path: string): Response {
  return new Response(null, { status: 303, headers: { Location: path } });
}

export function problem(status: number, title: string, detail?: string): Response {
  return Response.json(
    { type: "about:blank", title, status, ...(detail === undefined ? {} : { detail }) },
    { status, headers: { "Content-Type": "application/problem+json" } },
  );
}
