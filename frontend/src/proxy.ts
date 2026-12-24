import { NextResponse, type NextRequest } from "next/server";

import { refreshTokens } from "@/server/session-refresh";
import {
  apiBaseUrl,
  consoleSecret,
  needsRefresh,
  nowSeconds,
  openTokens,
  SESSION_COOKIE,
  sealTokens,
  sessionCookieOptions,
} from "@/server/session-seal";

/**
 * Keeping a console session alive — ADR-0079.
 *
 * **Why this is the one piece of auth in a proxy.** ADR-0062 put the gate in
 * `(console)/layout.tsx` rather than here, and the gate stays there: a layout
 * cannot be forgotten by a new screen, and it is read beside the thing it
 * protects. But the access token now expires every fifteen minutes, and
 * rotating it means *writing a cookie*, which a server component cannot do. A
 * proxy runs before the layout, can rewrite the cookie on the response, and can
 * hand the rotated value down on the request so the layout and every handler in
 * this same request see the new token rather than the expired one.
 *
 * **It decides nothing.** No redirect lives here. A cookie that will not open
 * is deleted; a refresh the backend refuses deletes it; everything else passes
 * through unchanged, and whether a request may proceed is the layout's and the
 * backend's call, as before. Next's own guidance is the same: a proxy is for
 * optimistic work, not for authorization.
 *
 * **Matched narrowly.** Only the console, the door, and the handlers that act
 * as the operator. The public, citizen and story surfaces never see a session
 * and must not become dynamic because a proxy read a cookie on their behalf.
 */
export async function proxy(request: NextRequest): Promise<NextResponse> {
  const secret = consoleSecret();
  const raw = request.cookies.get(SESSION_COOKIE)?.value;
  if (secret === undefined || raw === undefined) return NextResponse.next();

  const now = nowSeconds();
  const tokens = openTokens(secret, raw, now);
  if (tokens === null) return forget(request);
  if (!needsRefresh(tokens, now)) return NextResponse.next();

  const outcome = await refreshTokens(tokens.refreshToken, { baseUrl: apiBaseUrl() });
  if (outcome.kind === "rejected") return forget(request);
  // The API did not answer. Keep the cookie: the access token may still have
  // a few seconds left, and if not the layout reads "unavailable" rather than
  // signing the person out for an outage that is not theirs.
  if (outcome.kind === "unavailable") return NextResponse.next();

  const sealed = sealTokens(secret, outcome.tokens);
  request.cookies.set(SESSION_COOKIE, sealed);
  const response = NextResponse.next({ request: { headers: new Headers(request.headers) } });
  response.cookies.set(
    SESSION_COOKIE,
    sealed,
    sessionCookieOptions(outcome.tokens.refreshExpiresAt - nowSeconds()),
  );
  return response;
}

/** Drop the cookie on both sides: the request below sees no session, and the
 *  browser stops sending one. */
function forget(request: NextRequest): NextResponse {
  request.cookies.delete(SESSION_COOKIE);
  const response = NextResponse.next({ request: { headers: new Headers(request.headers) } });
  response.cookies.delete(SESSION_COOKIE);
  return response;
}

export const config = {
  matcher: [
    "/console",
    "/console/:path*",
    "/sign-in",
    "/api/session/:path*",
    "/api/control/:path*",
    "/api/policy/:path*",
    "/api/review/:path*",
    "/api/work/:path*",
    "/api/access/:path*",
    // The crew's list and not the upload beside it: Next cuts a body that
    // passes through here at ten megabytes (`api/field/evidence`).
    "/api/field/jobs",
  ],
};
