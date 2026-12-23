import { cookies } from "next/headers";

import { consoleAuthConfig } from "@/server/console-session";
import { problem, sameOrigin, seeOther } from "@/server/session-route";
import { SSO_COOKIE, ssoCookieOptions, ssoRedirectUri } from "@/server/sso";
import { upstream } from "@/server/upstream";

/**
 * Leave for the identity provider — ADR-0082.
 *
 * A form post from the door, so it works with JavaScript disabled like the
 * password form beside it. Not a link: starting a flow writes a row upstream
 * and a cookie here, and a `GET` would let any page on the internet do both
 * with an `<img>` tag.
 */

/** `OidcStartRequest.provider`'s bound. */
const MAX_SLUG = 64;

export async function POST(request: Request): Promise<Response> {
  if (!sameOrigin(request)) return problem(403, "That request was refused.");
  if (consoleAuthConfig().kind === "unconfigured") return seeOther("/sign-in?refused=unconfigured");
  const redirectUri = ssoRedirectUri();
  if (redirectUri === undefined) return seeOther("/sign-in?refused=sso");

  let provider: unknown;
  try {
    provider = (await request.formData()).get("provider");
  } catch {
    provider = null;
  }
  if (typeof provider !== "string" || provider === "" || provider.length > MAX_SLUG) {
    return seeOther("/sign-in?refused=sso");
  }

  const { data } = await upstream.POST("/api/v1/auth/oidc/start", {
    body: { provider, redirect_uri: redirectUri },
    cache: "no-store",
  });
  if (data === undefined) return seeOther("/sign-in?refused=sso");

  const jar = await cookies();
  jar.set(SSO_COOKIE, data.state, ssoCookieOptions());
  return seeOther(data.authorization_url);
}
