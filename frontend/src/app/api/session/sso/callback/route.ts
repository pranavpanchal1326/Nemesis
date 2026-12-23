import { cookies } from "next/headers";

import { consoleAuthConfig, SESSION_COOKIE, sessionCookieOptions } from "@/server/console-session";
import { seeOther } from "@/server/session-route";
import { nowSeconds, sealTokens, tokensFromResponse } from "@/server/session-seal";
import { returnedCode, SSO_COOKIE, SSO_PATH } from "@/server/sso";
import { upstream } from "@/server/upstream";

/**
 * Back from the identity provider — ADR-0082.
 *
 * **The one `GET` here that changes something**, because the provider sends
 * the browser back with a `GET` and there is no other way to arrive. What makes
 * it safe is `returnedCode`: without the cookie this browser was given when it
 * left, nothing is exchanged.
 *
 * **It ends at `/sign-in/welcome` and not at `/console`.** The session cookie
 * is `SameSite=strict`, and a browser withholds a strict cookie for the whole of
 * a redirect chain that another site began. Straight to the console, the person
 * would be signed in and shown the door again. The welcome page is ours, so the
 * navigation that leaves it carries the cookie.
 *
 * Every failure is one sentence at the door. Which check failed is in the
 * backend's log, where whoever runs the provider can use it.
 */
export async function GET(request: Request): Promise<Response> {
  const config = consoleAuthConfig();
  if (config.kind === "unconfigured") return seeOther("/sign-in?refused=unconfigured");

  const jar = await cookies();
  const started = jar.get(SSO_COOKIE)?.value;
  // Once, whatever happens next. The backend refuses a second use as well.
  jar.delete({ name: SSO_COOKIE, path: SSO_PATH });

  const returned = returnedCode(new URL(request.url).searchParams, started);
  if (returned === null) return seeOther("/sign-in?refused=sso");

  const { data } = await upstream.POST("/api/v1/auth/oidc/callback", {
    body: returned,
    cache: "no-store",
  });
  if (data === undefined) return seeOther("/sign-in?refused=sso");

  const now = nowSeconds();
  const tokens = tokensFromResponse(data, now);
  jar.set(
    SESSION_COOKIE,
    sealTokens(config.secret, tokens),
    sessionCookieOptions(tokens.refreshExpiresAt - now),
  );
  return seeOther("/sign-in/welcome");
}
