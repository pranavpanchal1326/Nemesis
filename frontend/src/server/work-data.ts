import "server-only";

import type { components } from "@/generated/api";
import { BOARD_LIMIT, breachSummary, type BreachSummary } from "@/console/work/board";
import { operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * The work board's first paint, read on the server — §E19.3, FE-2.
 *
 * Server-rendered for the reason `review-data.ts` gives: a board that only
 * exists after hydration is blank in the Lighthouse run and blank to a screen
 * reader for the first second. After the first paint the client owns it, and
 * the socket's work-order envelopes are what make it move.
 *
 * Four independent reads, each nullable on its own. A distribution the
 * upstream could not compute must not take the board down with it, and the
 * screen says which part is missing rather than showing an error for all four.
 */

export type DistributionRead = components["schemas"]["DistributionResponse"];
export type UnroutedRead = components["schemas"]["UnroutedPage"];
export type ViewsRead = components["schemas"]["SavedViewList"];
export type BoardRead = components["schemas"]["QueuePage"];

export interface WorkBoardSnapshot {
  readonly board: BoardRead | null;
  readonly views: ViewsRead | null;
  readonly distribution: DistributionRead | null;
  readonly unrouted: UnroutedRead | null;
}

const EMPTY: WorkBoardSnapshot = { board: null, views: null, distribution: null, unrouted: null };

export async function fetchWorkBoard(): Promise<WorkBoardSnapshot> {
  const headers = await operatorHeaders();
  if (headers === null) return EMPTY;

  const [board, views, distribution, unrouted] = await Promise.all([
    upstream.GET("/api/v1/work-orders", {
      headers,
      params: { query: { sort: "sla", limit: BOARD_LIMIT } },
      cache: "no-store",
    }),
    upstream.GET("/api/v1/work-orders/views", { headers, cache: "no-store" }),
    upstream.GET("/api/v1/work-orders/assignment-distribution", {
      headers,
      params: { query: { window_days: 90 } },
      cache: "no-store",
    }),
    upstream.GET("/api/v1/work-orders/unrouted", {
      headers,
      params: { query: { limit: 20 } },
      cache: "no-store",
    }),
  ]);

  return {
    board: board.data ?? null,
    views: views.data ?? null,
    distribution: distribution.data ?? null,
    unrouted: unrouted.data ?? null,
  };
}

/**
 * §E19.1's breach line — what is overdue, and what breaches in the next day.
 *
 * One SLA-sorted page of live work, counted by `breachSummary`. Sorted by SLA
 * so the cards nearest their deadline are the ones on the page: if the city
 * has more live work than one page, the uncounted remainder is the work
 * furthest from breaching, and the summary says it was truncated. `null` when
 * the session cannot read work orders or the upstream did not answer — a
 * different fact from zero, and rendered as one.
 */
export async function fetchBreachSummary(): Promise<BreachSummary | null> {
  const headers = await operatorHeaders();
  if (headers === null) return null;

  const { data } = await upstream.GET("/api/v1/work-orders", {
    headers,
    params: { query: { sort: "sla", limit: BOARD_LIMIT } },
    cache: "no-store",
  });
  return data === undefined ? null : breachSummary(data);
}

/**
 * The closure console's three lanes — §E19.4, Phase 15, FE-5.
 *
 * Awaiting verification is the officer's work; disputed is the work that came
 * back; closed is the record. Three reads rather than one filtered client-side
 * because the upstream pages each status separately and a busy city's closed
 * lane would push the other two off a single page.
 */
export interface ClosureLanes {
  readonly pending: BoardRead | null;
  readonly disputed: BoardRead | null;
  readonly closed: BoardRead | null;
}

export async function fetchClosureLanes(): Promise<ClosureLanes> {
  const headers = await operatorHeaders();
  if (headers === null) return { pending: null, disputed: null, closed: null };

  const lane = (status: "pending_verification" | "disputed" | "closed") =>
    upstream.GET("/api/v1/work-orders", {
      headers,
      params: {
        query: { status, include_closed: status === "closed", sort: "sla", limit: 50 },
      },
      cache: "no-store",
    });

  const [pending, disputed, closed] = await Promise.all([
    lane("pending_verification"),
    lane("disputed"),
    lane("closed"),
  ]);
  return {
    pending: pending.data ?? null,
    disputed: disputed.data ?? null,
    closed: closed.data ?? null,
  };
}
