import type { components } from "@/generated/api";

import { nowSeconds, tokensFromResponse, type ConsoleTokens } from "./session-seal";

/**
 * Rotating a refresh token, once — ADR-0079.
 *
 * **Why "once" is the whole design.** `identity.sessions.rotate` treats a
 * refresh token presented a second time as theft: it revokes the entire session
 * family and the person is signed out everywhere (`REVOKED_REUSE`). That is the
 * right response to a replay and it is a trap for a browser, because a console
 * page load is several requests at once — the document, its RSC payload, the
 * queue poll, a prefetch — and every one of them carries the same cookie. If
 * the access token is about to expire, every one of them would refresh, the
 * second would be read as a replay, and opening a screen at minute fifteen
 * would sign an officer out.
 *
 * So refreshes are **single-flight per refresh token**: the first request
 * starts the rotation, every concurrent request with the same token awaits that
 * same promise, and the outcome is kept for a short grace window so a request
 * that left the browser just before the new cookie arrived gets the new pair
 * instead of starting a second rotation.
 *
 * **The limit, stated.** This map is per process. Two Next instances behind a
 * load balancer without session affinity can still race each other, and the
 * backend will answer the loser with a family revocation. A deployment with
 * more than one frontend instance needs sticky sessions until the backend
 * offers a reuse grace window of its own; ADR-0079 records this.
 *
 * **What the grace window does not widen.** A rotated pair is handed only to a
 * caller presenting the *old* refresh token, which lives only inside the sealed
 * cookie. Anybody who can present it can already open the cookie's session.
 */

type TokenResponse = components["schemas"]["TokenResponse"];

export type RefreshOutcome =
  | { readonly kind: "rotated"; readonly tokens: ConsoleTokens }
  /** The backend refused: expired, revoked, or reused. Sign in again. */
  | { readonly kind: "rejected" }
  /** The backend did not answer. Keep the cookie; try again next request. */
  | { readonly kind: "unavailable" };

/** How long a finished rotation is remembered for late concurrent requests. */
export const ROTATION_GRACE_MS = 30_000;

interface Flight {
  readonly outcome: Promise<RefreshOutcome>;
  settledAt: number | null;
}

const flights = new Map<string, Flight>();

export interface RefreshOptions {
  readonly baseUrl: string;
  readonly fetchImpl?: typeof fetch;
  /** Milliseconds since the epoch. Injectable so the grace window is testable. */
  readonly nowMs?: () => number;
}

export function refreshTokens(
  refreshToken: string,
  options: RefreshOptions,
): Promise<RefreshOutcome> {
  const nowMs = options.nowMs ?? Date.now;
  prune(nowMs());

  const existing = flights.get(refreshToken);
  if (existing !== undefined) return existing.outcome;

  const flight: Flight = {
    outcome: rotate(refreshToken, options).then((outcome) => {
      // An unavailable upstream is not remembered: the next request should
      // try again rather than inherit thirty seconds of somebody else's outage.
      if (outcome.kind === "unavailable") flights.delete(refreshToken);
      else flight.settledAt = nowMs();
      return outcome;
    }),
    settledAt: null,
  };
  flights.set(refreshToken, flight);
  return flight.outcome;
}

async function rotate(refreshToken: string, options: RefreshOptions): Promise<RefreshOutcome> {
  const fetchImpl = options.fetchImpl ?? fetch;
  let response: Response;
  try {
    response = await fetchImpl(new URL("/api/v1/auth/refresh", options.baseUrl), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: refreshToken }),
      cache: "no-store",
    });
  } catch {
    return { kind: "unavailable" };
  }

  if (response.status === 401 || response.status === 403 || response.status === 400) {
    return { kind: "rejected" };
  }
  if (!response.ok) return { kind: "unavailable" };

  try {
    const body = (await response.json()) as TokenResponse;
    return { kind: "rotated", tokens: tokensFromResponse(body, nowSeconds()) };
  } catch {
    return { kind: "unavailable" };
  }
}

function prune(now: number): void {
  for (const [token, flight] of flights) {
    if (flight.settledAt !== null && now - flight.settledAt > ROTATION_GRACE_MS) {
      flights.delete(token);
    }
  }
}

/** Test seam: forget every flight. */
export function resetRefreshFlights(): void {
  flights.clear();
}
