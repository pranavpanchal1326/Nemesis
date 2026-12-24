import { cookies } from "next/headers";

import { consoleAuthConfig, SESSION_COOKIE, sessionCookieOptions } from "@/server/console-session";
import { problem, sameOrigin, seeOther, signOut } from "@/server/session-route";
import { nowSeconds, sealTokens, tokensFromResponse } from "@/server/session-seal";
import { upstream } from "@/server/upstream";

/**
 * Sign in, and sign out — ADR-0079, superseding ADR-0062.
 *
 * **A person, not a passphrase.** The form takes an email and a password and
 * exchanges them at `POST /api/v1/auth/token`, in the tenant this console
 * serves (the upstream client names it, ADR-0040). What comes back is that person's Phase 13 session, sealed into the
 * cookie; every privileged call after this carries their own bearer token, so
 * the backend authorises against *their* grants and the event chain names them.
 *
 * **Every refusal of the credentials answers the same way.** Unknown address,
 * wrong password, locked account, deactivated user: one sentence. The backend
 * already refuses to distinguish them, and a BFF that re-introduced the
 * distinction would be the oracle the backend was careful not to be. Two other
 * answers *are* distinct because they are not about the credentials: too many
 * attempts from this network (the backend's per-network limiter — the person
 * needs to know to wait), and the API not answering (they need to know it is
 * not their password).
 *
 * **A form post works with JavaScript disabled**, as ADR-0062 required: it is
 * answered with a `303` to the console, or back to the door with the reason. A
 * JSON post (the e2e fixture, a scripted operator) gets a status and a body.
 */

type Refusal = "refused" | "throttled" | "unavailable" | "unconfigured";

const TITLES: Record<Refusal, string> = {
  refused: "Those sign-in details were not accepted.",
  throttled: "Too many sign-in attempts from this network. Wait a few minutes and try again.",
  unavailable: "The service is not answering, so nobody can sign in right now.",
  unconfigured: "The console is not configured for sign-in.",
};

export async function POST(request: Request): Promise<Response> {
  const form = isForm(request);
  if (!sameOrigin(request)) return refuse(form, "refused", 403);

  const config = consoleAuthConfig();
  if (config.kind === "unconfigured") {
    // A message to whoever deployed this, not an oracle: the variable names
    // are in `.env.example` already. The door itself does not print them.
    return form
      ? seeOther("/sign-in?refused=unconfigured")
      : problem(
          503,
          TITLES.unconfigured,
          `Set ${config.missing.join(" and ")} — see frontend/.env.example and ADR-0079.`,
        );
  }

  const submitted = await readCredentials(request, form);
  if (submitted === null) return refuse(form, "refused", 401);
  const { toField, ...credentials } = submitted;

  // The tenant is attached by the upstream client's own middleware, from the
  // server-held NEMESIS_TENANT_ID (ADR-0040) — the one place in the BFF that
  // names a tenant. `consoleAuthConfig()` above has already refused to run
  // without it, because `/auth/token` cannot resolve an email without one.
  const { data, response } = await upstream.POST("/api/v1/auth/token", {
    body: credentials,
    cache: "no-store",
  });

  if (data === undefined) {
    if (response.status === 429) return refuse(form, "throttled", 429, toField);
    // 400 is "tenant not specified or malformed" — the deployment's fault and
    // never the person's — and 5xx is the API not answering.
    if (response.status === 400 || response.status >= 500) {
      return refuse(form, "unavailable", 503, toField);
    }
    return refuse(form, "refused", 401, toField);
  }

  const now = nowSeconds();
  const tokens = tokensFromResponse(data, now);
  const jar = await cookies();
  jar.set(
    SESSION_COOKIE,
    sealTokens(config.secret, tokens),
    sessionCookieOptions(tokens.refreshExpiresAt - now),
  );

  // A user issued a temporary password (`must_change_password`, set by an
  // administrator's reset) lands on the screen that changes it, not on the
  // command view. The upstream does not block their other routes, so this is
  // the console's half of the promise rather than its enforcement.
  const mustChange = data.must_change_password ?? false;
  return form
    ? seeOther(mustChange ? "/console/account?must=1" : toField ? "/field" : "/console")
    : Response.json({ signedIn: true, mustChangePassword: mustChange }, { status: 200 });
}

/** Sign out, for a JSON client. The console's button posts to
 *  `/api/session/sign-out` instead, because an HTML form cannot send DELETE. */
export async function DELETE(request: Request): Promise<Response> {
  if (!sameOrigin(request)) return problem(403, "That request was refused.");
  await signOut();
  return Response.json({ signedIn: false }, { status: 200 });
}

function refuse(form: boolean, reason: Refusal, status: number, toField = false): Response {
  return form
    ? seeOther(`/sign-in?refused=${reason}${toField ? "&to=field" : ""}`)
    : problem(status, TITLES[reason]);
}

function isForm(request: Request): boolean {
  return !(request.headers.get("content-type") ?? "").includes("application/json");
}

/**
 * Both shapes, because the page posts a form and the e2e specs post JSON.
 * `identifier` is the backend's word: an email or a subject, in one field.
 */
async function readCredentials(
  request: Request,
  form: boolean,
): Promise<{
  readonly identifier: string;
  readonly password: string;
  /** They came from the field app and go back to it. A flag and never a path,
   *  so this cannot be made to redirect anywhere else. */
  readonly toField: boolean;
} | null> {
  let toField = false;
  let identifier: unknown;
  let password: unknown;

  try {
    if (form) {
      const fields = await request.formData();
      identifier = fields.get("identifier");
      password = fields.get("password");
      toField = fields.get("to") === "field";
    } else {
      const body: unknown = await request.json();
      if (typeof body !== "object" || body === null) return null;
      const record = body as Record<string, unknown>;
      identifier = record["identifier"];
      password = record["password"];
    }
  } catch {
    return null;
  }

  if (typeof identifier !== "string" || typeof password !== "string") return null;
  const trimmed = identifier.trim();
  // The backend's own bounds (`PasswordGrantRequest`), checked here so an
  // oversized body is refused before it costs a round trip.
  if (trimmed === "" || trimmed.length > 320 || password === "" || password.length > 1024) {
    return null;
  }
  return { identifier: trimmed, password, toField };
}
