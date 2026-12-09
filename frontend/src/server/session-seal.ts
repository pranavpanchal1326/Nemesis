import { createCipheriv, createDecipheriv, hkdfSync, randomBytes } from "node:crypto";

import type { components } from "@/generated/api";

/**
 * The console's session cookie: a named user's Phase 13 tokens, sealed — ADR-0079.
 *
 * **What changed from ADR-0062, and why the cookie is now encrypted rather than
 * signed.** The ADR-0062 cookie carried an issue time and an expiry and nothing
 * else, because there was nobody to name. It now carries the access token and
 * the refresh token `POST /api/v1/auth/token` issued to a *person*. Those are
 * bearer credentials, and a signature would protect them from tampering while
 * leaving them readable to anything that sees the cookie: a reverse proxy's
 * request log, a support screenshot of the browser's storage panel, a HAR file
 * attached to a ticket. AES-256-GCM gives both properties — a sealed value
 * that was altered fails to open, and one that leaks is opaque.
 *
 * **No `server-only` import, deliberately.** `src/proxy.ts` reads and rewrites
 * this cookie, and the proxy is bundled without React's `react-server`
 * condition, under which `server-only` throws on import. The module touches
 * `node:crypto` and nothing in `next/headers`, and `console-session.ts` — which
 * *does* import `server-only` — is what pages and route handlers import.
 *
 * **Everything here is pure.** The key and the clock are arguments, so the
 * properties that matter (a tampered cookie fails, a cookie sealed under
 * another key fails, an expired refresh token is no session) are testable
 * without a request, the same split ADR-0062 made.
 */

export type TokenResponse = components["schemas"]["TokenResponse"];

/** The cookie's name, unchanged from ADR-0062 so a deployment does not grow a
 *  second cookie. An ADR-0062 value in it fails to open (its scheme is `v1`)
 *  and reads as signed out, which is the correct migration. */
export const SESSION_COOKIE = "nemesis_console";

/** Bumped when the sealed shape or the cipher changes. Bound in as associated
 *  data, so a value sealed under one scheme never opens under another. */
const SCHEME = "v2";

/** Refresh this long before the access token expires, so a request that starts
 *  with a valid token does not reach the API with an expired one. */
export const REFRESH_LEEWAY_SECONDS = 60;

/** What is sealed. Times are seconds since the epoch, computed from the
 *  backend's relative `expires_in` at the moment the response arrived — the
 *  backend sends seconds rather than instants because a client's clock may be
 *  wrong, and this keeps that property. */
export interface ConsoleTokens {
  readonly accessToken: string;
  readonly accessExpiresAt: number;
  readonly refreshToken: string;
  readonly refreshExpiresAt: number;
}

export function nowSeconds(): number {
  return Math.floor(Date.now() / 1000);
}

/** The backend's answer, turned into what is sealed. */
export function tokensFromResponse(body: TokenResponse, now: number = nowSeconds()): ConsoleTokens {
  return {
    accessToken: body.access_token,
    accessExpiresAt: now + body.expires_in,
    refreshToken: body.refresh_token,
    refreshExpiresAt: now + body.refresh_expires_in,
  };
}

/**
 * The AES key, derived from the configured secret with HKDF.
 *
 * Derived rather than used directly, because `NEMESIS_CONSOLE_SECRET` is a
 * string somebody typed, of whatever length they typed, and AES-256 needs
 * exactly 32 uniformly distributed bytes. The `info` label pins the key to this
 * one purpose: the same secret can never produce the key for anything else.
 */
function keyFor(secret: string): Buffer {
  return Buffer.from(
    hkdfSync("sha256", secret, "nemesis.console", `nemesis.console.session.${SCHEME}`, 32),
  );
}

export function sealTokens(secret: string, tokens: ConsoleTokens): string {
  const iv = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", keyFor(secret), iv);
  cipher.setAAD(Buffer.from(SCHEME));
  const plaintext = Buffer.from(
    JSON.stringify({
      a: tokens.accessToken,
      ae: tokens.accessExpiresAt,
      r: tokens.refreshToken,
      re: tokens.refreshExpiresAt,
    }),
  );
  const sealed = Buffer.concat([cipher.update(plaintext), cipher.final(), cipher.getAuthTag()]);
  return `${SCHEME}.${iv.toString("base64url")}.${sealed.toString("base64url")}`;
}

/**
 * Open a sealed cookie, or `null`.
 *
 * Every failure is the same `null`, for the reason ADR-0062 gave: a caller able
 * to tell "the tag did not verify" from "the JSON did not parse" could report
 * which, and a sign-in surface that reports which is an oracle.
 *
 * **An expired *access* token still opens.** That is the proxy's input — it is
 * exactly the state in which a refresh is due. An expired *refresh* token does
 * not, because nothing can be done with it: the person has to sign in again.
 */
export function openTokens(
  secret: string,
  value: string | undefined,
  now: number = nowSeconds(),
): ConsoleTokens | null {
  if (value === undefined || value === "") return null;
  const parts = value.split(".");
  if (parts.length !== 3) return null;
  const [scheme, ivPart, sealedPart] = parts;
  if (scheme !== SCHEME || ivPart === undefined || sealedPart === undefined) return null;

  const iv = Buffer.from(ivPart, "base64url");
  const sealed = Buffer.from(sealedPart, "base64url");
  // A 12-byte nonce and more than a 16-byte tag. Checked first because
  // `setAuthTag` throws on a short tag, and a throw here would be a 500 that
  // anybody could trigger with a cookie header.
  if (iv.length !== 12 || sealed.length <= 16) return null;

  let plaintext: string;
  try {
    const decipher = createDecipheriv("aes-256-gcm", keyFor(secret), iv);
    decipher.setAAD(Buffer.from(SCHEME));
    decipher.setAuthTag(sealed.subarray(sealed.length - 16));
    plaintext = Buffer.concat([
      decipher.update(sealed.subarray(0, sealed.length - 16)),
      decipher.final(),
    ]).toString("utf8");
  } catch {
    return null;
  }

  let raw: unknown;
  try {
    raw = JSON.parse(plaintext);
  } catch {
    return null;
  }
  if (typeof raw !== "object" || raw === null) return null;
  const { a, ae, r, re } = raw as Record<string, unknown>;
  if (typeof a !== "string" || typeof r !== "string") return null;
  if (typeof ae !== "number" || typeof re !== "number") return null;
  if (re <= now) return null;

  return { accessToken: a, accessExpiresAt: ae, refreshToken: r, refreshExpiresAt: re };
}

/** True when the access token has expired or will within the leeway. */
export function needsRefresh(tokens: ConsoleTokens, now: number = nowSeconds()): boolean {
  return tokens.accessExpiresAt - REFRESH_LEEWAY_SECONDS <= now;
}

/** True when the access token can be sent as it is. */
export function accessIsLive(tokens: ConsoleTokens, now: number = nowSeconds()): boolean {
  return tokens.accessExpiresAt > now;
}

/**
 * Cookie attributes. The cookie lives as long as the refresh token does — the
 * access token inside it turns over every fifteen minutes, but what decides
 * whether somebody is still signed in is the refresh token's expiry.
 *
 * `secure` follows `NODE_ENV` for the transport reason ADR-0062 recorded: a
 * `Secure` cookie is not sent over plain `http`, which would make local
 * development impossible without weakening the gate itself.
 */
export function sessionCookieOptions(maxAgeSeconds: number): {
  readonly httpOnly: true;
  readonly sameSite: "strict";
  readonly secure: boolean;
  readonly path: "/";
  readonly maxAge: number;
} {
  return {
    httpOnly: true,
    sameSite: "strict",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: Math.max(0, maxAgeSeconds),
  };
}

/** The sealing secret, or `undefined`. An empty string is absent: an empty
 *  `NEMESIS_CONSOLE_SECRET=` line in a `.env` must not become a valid key. */
export function consoleSecret(): string | undefined {
  const secret = process.env["NEMESIS_CONSOLE_SECRET"];
  return secret === undefined || secret === "" ? undefined : secret;
}

/** Where the FastAPI app is. Shared by the proxy and the BFF. */
export function apiBaseUrl(): string {
  return process.env["NEMESIS_API_URL"] ?? "http://127.0.0.1:8000";
}
