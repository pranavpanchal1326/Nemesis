import "server-only";

import { cookies } from "next/headers";
import { cache } from "react";

import type { components } from "@/generated/api";
import { upstream } from "@/server/upstream";

import {
  accessIsLive,
  consoleSecret,
  openTokens,
  SESSION_COOKIE,
  sessionCookieOptions,
  type ConsoleTokens,
} from "./session-seal";

/**
 * The operator session — ADR-0079, superseding ADR-0062.
 *
 * **What this replaced.** ADR-0062 closed audit finding F5 with one shared
 * passphrase and a cookie that recorded *that* somebody had signed in, and said
 * in its own words that it was right for a pilot and wrong for a deployment that
 * must answer "who approved this". Phase 13 shipped the answer — users, roles,
 * scoped grants, sessions — and the console went on lending one shared
 * `X-Control-Plane-Token` to every privileged write, so every policy activation
 * and every taxonomy change was attributed to "an operator". This module is
 * where that ends: the cookie now carries the person's own Phase 13 tokens
 * (sealed, see `session-seal.ts`), and every privileged upstream call carries
 * their own bearer token, so the backend decides — per grant, per scope — and
 * the event chain names them.
 *
 * **What the frontend decides, and what it does not.** Nothing here authorises
 * anything. `GET /auth/session` returns the user's *effective* permission set,
 * and the backend's own field comment says it is for rendering only: a greyed
 * out button, a hidden tab. The console uses it for exactly that — the rail
 * hides what the user cannot use — and the backend refuses everything else on
 * its own authority. A frontend that authorised from this list would be wrong
 * on the first ward-scoped grant.
 *
 * **Where refresh happens.** Not here. A server component cannot set a cookie,
 * so the access token is rotated in `src/proxy.ts` before the request reaches
 * any page or handler, and the rotated cookie is handed down on the request. By
 * the time `readOperatorTokens()` runs, a live session has a live access token.
 */

export { SESSION_COOKIE, sessionCookieOptions };

type SessionResponse = components["schemas"]["SessionResponse"];

/**
 * The configuration, or the precise reason there is none.
 *
 * **Fail closed, in every environment including local**, unchanged from
 * ADR-0062: there is no "open when `NODE_ENV` is not production" branch,
 * because that branch is exactly how an unauthenticated console comes back.
 *
 * Two variables now. The secret seals the cookie. The tenant is what the
 * upstream client sends to `POST /auth/token` (its `tenantHeader` middleware), because an email address alone
 * does not name a tenant and the backend refuses to search every tenant for it
 * (`api/v1/auth.py` explains why that would be a cross-tenant read).
 */
export type ConsoleAuthConfig =
  | { readonly kind: "configured"; readonly secret: string; readonly tenant: string }
  | { readonly kind: "unconfigured"; readonly missing: readonly string[] };

export function consoleAuthConfig(): ConsoleAuthConfig {
  const secret = consoleSecret();
  const tenantRaw = process.env["NEMESIS_TENANT_ID"];
  const tenant = tenantRaw === undefined || tenantRaw === "" ? undefined : tenantRaw;

  if (secret !== undefined && tenant !== undefined) return { kind: "configured", secret, tenant };

  const missing: string[] = [];
  if (secret === undefined) missing.push("NEMESIS_CONSOLE_SECRET");
  if (tenant === undefined) missing.push("NEMESIS_TENANT_ID");
  return { kind: "unconfigured", missing };
}

/**
 * The tokens on this request, or `null`.
 *
 * `null` when the access token has expired, too: the proxy refreshes ahead of
 * expiry, so an expired token here means the refresh failed — the backend was
 * down, or refused — and sending a dead token upstream would turn that into a
 * 401 that reads like a permissions problem.
 */
export async function readOperatorTokens(): Promise<ConsoleTokens | null> {
  const secret = consoleSecret();
  if (secret === undefined) return null;
  const jar = await cookies();
  const tokens = openTokens(secret, jar.get(SESSION_COOKIE)?.value);
  if (tokens === null || !accessIsLive(tokens)) return null;
  return tokens;
}

/**
 * The header a privileged upstream call carries: the signed-in person's own
 * bearer token. Replaces ADR-0062's `controlPlaneHeaders()`.
 *
 * **Returned per call rather than added by middleware**, for the reason the
 * old function gave: a middleware would attach the credential to every
 * upstream request, including the public transparency reads, and reading the
 * cookie there would also make every public page dynamic. A route that acts
 * as the operator says so by asking.
 *
 * **`null` means refuse locally, before the network.** Sending the request
 * without a credential would get the backend's 401 and report an
 * authentication failure as whatever the screen does with a refusal.
 */
export async function operatorHeaders(): Promise<Readonly<Record<string, string>> | null> {
  const tokens = await readOperatorTokens();
  return tokens === null ? null : { Authorization: `Bearer ${tokens.accessToken}` };
}

/** Who is signed in, shaped for the console's chrome. Derived from the
 *  generated `SessionResponse`; nothing here describes the contract itself. */
export interface ConsoleOperator {
  readonly name: string;
  readonly subject: string;
  readonly email: string | null;
  /** For rendering only — see the module docstring. */
  readonly permissions: readonly string[];
  readonly impersonation: {
    readonly by: string;
    readonly endsAt: string | null;
    readonly allowsWrites: boolean;
  } | null;
}

export type OperatorRead =
  | { readonly kind: "signed-in"; readonly operator: ConsoleOperator }
  | { readonly kind: "signed-out" }
  /** The API did not answer. Not the same as signed out: the cookie is kept. */
  | { readonly kind: "unavailable" };

/**
 * The console's first call, once per request (`cache`), whichever of the
 * layout and the page asks first.
 */
export const readConsoleOperator = cache(async (): Promise<OperatorRead> => {
  const headers = await operatorHeaders();
  if (headers === null) return { kind: "signed-out" };

  const { data, response } = await upstream.GET("/api/v1/auth/session", {
    headers,
    cache: "no-store",
  });

  // `data` rather than `error`: the document declares no error body for this
  // route, so the generated `error` is `never` and narrowing on it would make
  // the refusal branch unreachable to the type checker.
  if (data === undefined) {
    // 401: revoked, signed out elsewhere, or the user was deactivated. Any
    // other refusal or a transport failure is the API's state, not the user's.
    return response.status === 401 || response.status === 403
      ? { kind: "signed-out" }
      : { kind: "unavailable" };
  }
  return { kind: "signed-in", operator: toOperator(data) };
});

export function toOperator(session: SessionResponse): ConsoleOperator {
  const impersonator = session.impersonated_by ?? null;
  return {
    name: session.display_name ?? session.email ?? session.subject,
    subject: session.subject,
    email: session.email ?? null,
    permissions: session.permissions,
    impersonation:
      impersonator === null
        ? null
        : {
            by: impersonator,
            endsAt: session.impersonation_ends_at ?? null,
            allowsWrites: session.impersonation_allows_writes ?? false,
          },
  };
}

/**
 * The refusal a privileged route returns when there is no live session.
 *
 * One shape, in one place, so no handler disagrees about what an
 * unauthenticated write looks like. `401` now rather than ADR-0062's `403`:
 * there *is* an authentication scheme now, and the answer to "who are you" is
 * "sign in", not "you may not".
 */
export function noOperatorSession(): Response {
  return Response.json(
    {
      type: "about:blank",
      title: "This action needs you to be signed in.",
      status: 401,
      detail: "Sign in at /sign-in.",
    },
    { status: 401, headers: { "Content-Type": "application/problem+json" } },
  );
}
