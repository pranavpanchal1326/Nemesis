import "server-only";

import { problem, sameOrigin } from "@/server/session-route";

/**
 * The shared half of every D1 route handler — §E14.1, ADR-0040, ADR-0079.
 *
 * Phases 13 to 15 added twenty-odd operator routes, and each BFF handler for
 * them does the same four things: refuse a cross-site write, read a JSON body
 * without throwing, hand the upstream's verdict to the browser without its
 * internals, and say `no-store`. Written once here so a handler is the one line
 * that differs — *which* upstream path, with *which* body — and the next
 * handler cannot forget the origin check the others carry.
 *
 * `problem` and `sameOrigin` are the sign-in route's own (`session-route.ts`),
 * re-exported rather than rewritten, so there is one definition of what a
 * cross-site request is.
 *
 * **What is forwarded from an upstream refusal, and why only that.** §25 treats
 * an error response as a disclosure surface (`upstream.ts`, `UpstreamProblem`).
 * The status and the title are always safe. The `detail` is forwarded only for
 * the statuses whose detail the backend writes for the person in front of the
 * screen: 403 names the *permission* the session lacks and never the resource
 * (`identity_deps.translate`), 409 and 422 say what about the request was
 * wrong. A 5xx detail can carry internals and is dropped.
 */

export { problem, sameOrigin };

/** Statuses whose upstream `detail` is written for the caller. */
const SAFE_DETAIL = new Set([400, 401, 403, 404, 409, 422, 423, 429]);

/** A successful upstream body, passed through untouched. */
export function ok(body: unknown, status = 200): Response {
  return Response.json(body, { status, headers: { "Cache-Control": "no-store" } });
}

/** An upstream `204`, which has no body to pass through. */
export function noContent(): Response {
  return new Response(null, { status: 204, headers: { "Cache-Control": "no-store" } });
}

/**
 * The upstream's refusal, reshaped for the browser.
 *
 * `fallbackTitle` is this route's own sentence, used whenever the upstream did
 * not answer with a problem document — a transport failure arrives as the 503
 * `upstream.ts` synthesises, and a 2xx that failed to parse is a contract breach
 * reported as 502.
 */
export function refusal(response: Response, error: unknown, fallbackTitle: string): Response {
  const status = response.ok ? 502 : response.status;
  const document =
    typeof error === "object" && error !== null ? (error as Record<string, unknown>) : {};
  const title = typeof document["title"] === "string" ? document["title"] : fallbackTitle;
  const detail =
    SAFE_DETAIL.has(status) && typeof document["detail"] === "string" ? document["detail"] : null;
  return problem(status, status >= 500 ? fallbackTitle : title, detail ?? undefined);
}

export function crossSite(): Response {
  return problem(403, "That request was refused.");
}

/** The body as a plain object, or `null` for anything that is not one. */
export async function readObject(request: Request): Promise<Record<string, unknown> | null> {
  try {
    const body: unknown = await request.json();
    return typeof body === "object" && body !== null && !Array.isArray(body)
      ? (body as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** A value that must be a UUID. Checked here so a malformed id is refused by
 *  this route rather than by an upstream 422 worded for a developer. */
export function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID.test(value);
}

/**
 * The citizen's device id, as their browser presented it — ADR-0078.
 *
 * The reporting device is the citizen's only identity, and `/api/v1/closures/*`
 * reads it from `X-Nemesis-Device` (8–128 characters). The browser sends the
 * same header to this BFF, which forwards it after checking its shape. It is a
 * header and never a query parameter, so it does not reach an access log, a
 * `Referer` or the browser history — the reason the upstream puts it there too.
 */
export const DEVICE_HEADER = "X-Nemesis-Device";
const DEVICE = /^[A-Za-z0-9._-]{8,128}$/;

export function deviceOf(request: Request): string | null {
  const value = request.headers.get(DEVICE_HEADER);
  return value !== null && DEVICE.test(value) ? value : null;
}

/** A trimmed, bounded, non-empty string, or `null`. */
export function text(value: unknown, max: number): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed === "" || trimmed.length > max ? null : trimmed;
}
