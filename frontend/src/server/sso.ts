import "server-only";

import { createHash, timingSafeEqual } from "node:crypto";

import { upstream } from "@/server/upstream";

/**
 * Sign-in through the city's own identity provider — ADR-0082, ADR-0064.
 *
 * The backend runs the OpenID Connect flow: it holds the client secret, the
 * nonce and the PKCE verifier, and it fetches the ID token itself. What the
 * console adds is the two redirects a browser has to make, and the one check
 * only the console can do, which is that the browser coming back is the one
 * that left.
 */

/** Holds the flow's `state` while the person is at the provider. */
export const SSO_COOKIE = "nemesis_sso";

/** The cookie is sent to the two routes that need it and to nothing else. */
export const SSO_PATH = "/api/session/sso";

/** The backend's own `AUTH_REQUEST_TTL`: a flow older than this is refused
 *  there, so a cookie that outlived it would vouch for nothing. */
const SSO_SECONDS = 300;

/** `OidcCallbackRequest`'s bounds. */
const MAX_STATE = 128;
const MAX_CODE = 4096;

/**
 * Where the provider sends the browser back to, or `undefined` when this
 * deployment has not said.
 *
 * Configured rather than built from the `Host` header. The backend compares it
 * exactly with `NEMESIS_IDENTITY__OIDC_REDIRECT_URIS` and the provider compares
 * it exactly with its own registration, so the value is a fact three parties
 * agreed on and not something a request may suggest.
 */
export function ssoRedirectUri(): string | undefined {
  const value = process.env["NEMESIS_OIDC_REDIRECT_URI"];
  return value === undefined || value === "" ? undefined : value;
}

/**
 * `SameSite=lax`, where the session cookie is `strict`, because the request
 * that has to carry this one *is* a navigation from another site: the provider
 * sending the person back. It holds no credential, only the value that has to
 * match the address the person returns on.
 */
export function ssoCookieOptions(): {
  readonly httpOnly: true;
  readonly sameSite: "lax";
  readonly secure: boolean;
  readonly path: string;
  readonly maxAge: number;
} {
  return {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: SSO_PATH,
    maxAge: SSO_SECONDS,
  };
}

/** One provider the door can offer: what to call it, and what to ask for. */
export interface SignInProvider {
  readonly slug: string;
  readonly name: string;
}

/**
 * The providers to draw a button for. Empty when there are none, when this
 * deployment has no return address, and when the API did not answer: each of
 * those is a door with a password form and no button that cannot work.
 */
export async function signInProviders(): Promise<readonly SignInProvider[]> {
  if (ssoRedirectUri() === undefined) return [];
  const { data } = await upstream.GET("/api/v1/auth/providers", { cache: "no-store" });
  return (data ?? []).flatMap((provider) => {
    const slug = provider["slug"];
    const name = provider["display_name"];
    return slug === undefined || name === undefined ? [] : [{ slug, name }];
  });
}

/**
 * The code to exchange, or `null` when this return is not one to act on.
 *
 * **The cookie is what stops login CSRF.** The backend proves that *somebody*
 * started this flow. Without the comparison here, an attacker could start one,
 * sign in as themselves, and send a victim the return address: the victim's
 * browser would be signed in as the attacker and record its work under their
 * name.
 */
export function returnedCode(
  params: URLSearchParams,
  started: string | undefined,
): { readonly state: string; readonly code: string } | null {
  const state = params.get("state");
  const code = params.get("code");
  if (state === null || code === null || started === undefined || started === "") return null;
  if (state.length > MAX_STATE || code === "" || code.length > MAX_CODE) return null;
  return sameValue(state, started) ? { state, code } : null;
}

/** Hashed first, so the comparison takes one length and one time. */
function sameValue(left: string, right: string): boolean {
  const digest = (value: string): Buffer => createHash("sha256").update(value).digest();
  return timingSafeEqual(digest(left), digest(right));
}
