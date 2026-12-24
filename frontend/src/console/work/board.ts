import type { SeverityLevel } from "@/design/generated/tokens";
import type { components } from "@/generated/api";
import { levelForEventScore } from "@/lib/severity";
import {
  WORK_ORDER_ACTIONS,
  WORK_ORDER_STATUSES,
  type WorkOrderAction,
  type WorkOrderStatus,
} from "@/generated/enums";

/**
 * The work board's pure half — §E19.3, Phase 14, FE-2.
 *
 * Everything here is a function of its arguments: no fetch, no React, no
 * clock it did not take as a parameter. The route handler reads the same
 * query shape the client writes, and the board's two non-obvious rules —
 * which bulk actions are offered, and which column a card sits in — are
 * tested without a browser.
 */

export type QueueCard = components["schemas"]["QueueCard"];
export type QueuePage = components["schemas"]["QueuePage"];
export type SavedView = components["schemas"]["SavedViewResponse"];

/** The filters `/api/v1/work-orders` accepts, and nothing else. */
export interface BoardQuery {
  readonly status?: WorkOrderStatus;
  readonly include_closed?: boolean;
  readonly department_id?: string;
  readonly assigned_to_id?: string;
  readonly unassigned_only?: boolean;
  readonly overdue_only?: boolean;
  readonly sort?: BoardSort;
  readonly limit?: number;
  readonly offset?: number;
}

export const BOARD_SORTS = ["sla", "severity"] as const;
export type BoardSort = (typeof BOARD_SORTS)[number];

/** The board's page size. The upstream's own ceiling is 200; a kanban with more
 *  than this many live cards needs a filter, not a longer scroll. */
export const BOARD_LIMIT = 200;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function flag(value: string | null): boolean | undefined {
  if (value === "true") return true;
  if (value === "false") return false;
  return undefined;
}

function bounded(value: string | null, min: number, max: number): number | undefined {
  if (value === null || value === "") return undefined;
  const parsed = Number(value);
  if (!Number.isInteger(parsed)) return undefined;
  return Math.min(Math.max(parsed, min), max);
}

/**
 * Read a board query from URL parameters, keeping only what is well-formed.
 *
 * An unknown status or a malformed id is *dropped*, not forwarded: the
 * upstream would answer it with a 422 worded for a developer, and a board that
 * renders "Unprocessable" because somebody edited the address bar has told the
 * officer nothing.
 */
export function parseBoardQuery(params: URLSearchParams): BoardQuery {
  const status = params.get("status");
  const sort = params.get("sort");
  const department = params.get("department_id");
  const assignee = params.get("assigned_to_id");

  const query: Record<string, unknown> = {
    status:
      status !== null && (WORK_ORDER_STATUSES as readonly string[]).includes(status)
        ? status
        : undefined,
    include_closed: flag(params.get("include_closed")),
    department_id: department !== null && UUID.test(department) ? department : undefined,
    assigned_to_id: assignee !== null && UUID.test(assignee) ? assignee : undefined,
    unassigned_only: flag(params.get("unassigned_only")),
    overdue_only: flag(params.get("overdue_only")),
    sort: sort !== null && (BOARD_SORTS as readonly string[]).includes(sort) ? sort : undefined,
    limit: bounded(params.get("limit"), 1, BOARD_LIMIT),
    offset: bounded(params.get("offset"), 0, Number.MAX_SAFE_INTEGER),
  };
  return Object.fromEntries(Object.entries(query).filter(([, value]) => value !== undefined));
}

/** The inverse of `parseBoardQuery`, for the client's fetch. */
export function boardSearch(query: BoardQuery): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === false) continue;
    params.set(key, String(value));
  }
  const search = params.toString();
  return search === "" ? "" : `?${search}`;
}

/**
 * A board query as the address bar carries it — §E19.3, "a filter is a URL".
 *
 * `boardSearch` minus the noise: the page size is the board's own constant and
 * the SLA order is the default, so neither is written. What is left is exactly
 * what somebody chose, which is what a reload or a link pasted to a colleague
 * should restore. Read back through `parseBoardQuery`, like every other way in.
 */
export function boardAddress(query: BoardQuery): string {
  const { limit: _limit, sort, ...rest } = query;
  return boardSearch(sort === undefined || sort === "sla" ? rest : { ...rest, sort });
}

/**
 * A saved view's filters, as a board query.
 *
 * `filters` is an open object on the wire (`dict[str, Any]`), restricted on the
 * server to `SavedViewList.allowed_filters`. It is read back through the same
 * parser the address bar goes through, so a view saved by a newer client with a
 * filter this one does not know is applied as far as it can be, not refused.
 */
export function queryFromView(view: SavedView): BoardQuery {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(view.filters)) {
    if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
      params.set(key, String(value));
    }
  }
  if (view.department_id !== null) params.set("department_id", view.department_id);
  params.set("sort", view.sort);
  return parseBoardQuery(params);
}

/** A board query as the filters a saved view stores. Paging is not a filter. */
export function viewFilters(query: BoardQuery): Record<string, string | boolean> {
  const filters: Record<string, string | boolean> = {};
  if (query.status !== undefined) filters["status"] = query.status;
  if (query.include_closed === true) filters["include_closed"] = true;
  if (query.unassigned_only === true) filters["unassigned_only"] = true;
  if (query.overdue_only === true) filters["overdue_only"] = true;
  if (query.assigned_to_id !== undefined) filters["assigned_to_id"] = query.assigned_to_id;
  return filters;
}

/** One kanban column per lifecycle status, in lifecycle order, always all six.
 *  An empty `disputed` column is information; a missing one is a board that
 *  cannot display its own failures (`enums.ts`, `WORK_ORDER_STATUSES`). */
export function columns(
  cards: readonly QueueCard[],
): readonly { readonly status: WorkOrderStatus; readonly cards: readonly QueueCard[] }[] {
  return WORK_ORDER_STATUSES.map((status) => ({
    status,
    cards: cards.filter((card) => card.status === status),
  }));
}

/**
 * The actions a bulk move may offer: those **every** selected card allows.
 *
 * An intersection, not a union. A union would offer `close` on a selection
 * where one card cannot be closed, and the bulk endpoint would then apply it to
 * nine cards and refuse the tenth — a partial success the officer did not ask
 * for. Ordered by the generated action list so the buttons do not reorder as
 * the selection changes. `assign` is excluded: it needs an assignee, which is
 * a per-card decision the candidate ranking exists to inform.
 */
export function commonActions(cards: readonly QueueCard[]): readonly WorkOrderAction[] {
  if (cards.length === 0) return [];
  return WORK_ORDER_ACTIONS.filter(
    (action) =>
      action !== "assign" && cards.every((card) => card.available_actions.includes(action)),
  );
}

/**
 * Whether an action needs a written reason before it is sent.
 *
 * The three that reverse or contest someone else's work. A return for rework
 * tells a contractor their evidence was not accepted; a dispute and a reopen
 * overturn a closure. Each is a judgement about a person, and a judgement with
 * no reason on the chain is the kind §E3.3 says this product does not record.
 */
export function needsReason(action: WorkOrderAction): boolean {
  return action === "return_for_rework" || action === "dispute" || action === "reopen";
}

/**
 * Seconds to deadline as a compact duration: `3d 4h`, `5h 12m`, `40m`.
 * Negative is overdue and is returned as the magnitude, flagged — the caller
 * words it, because "overdue by" and "due in" are different sentences.
 */
export function deadline(seconds: number): { readonly overdue: boolean; readonly span: string } {
  const overdue = seconds < 0;
  const total = Math.abs(Math.trunc(seconds));
  const days = Math.floor(total / 86_400);
  const hours = Math.floor((total % 86_400) / 3_600);
  const minutes = Math.floor((total % 3_600) / 60);
  const span =
    days > 0
      ? `${String(days)}d ${String(hours)}h`
      : hours > 0
        ? `${String(hours)}h ${String(minutes)}m`
        : `${String(minutes)}m`;
  return { overdue, span };
}

/**
 * The band a card's badge shows, or `null` for an incident nobody has scored.
 *
 * `QueueCard.severity` is the incident's worst report score as the rubric
 * produced it, so it is 0–10 (ADR-0093). Read as 0–100 it would file every job
 * in the city under "low".
 */
export function cardLevel(card: Pick<QueueCard, "severity">): SeverityLevel | null {
  return card.severity === null ? null : levelForEventScore(card.severity);
}

/** §E19.1's breach line, as counts. */
export interface BreachSummary {
  /** Live work past its SLA deadline now. */
  readonly overdue: number;
  /** Live work whose deadline falls in the next 24 hours. */
  readonly soon: number;
  /** Of `soon`, how many nobody has been assigned. */
  readonly soonUnassigned: number;
  /** The read was one page; more live work existed than was counted. */
  readonly truncated: boolean;
}

const DAY_SECONDS = 86_400;

/**
 * Count what breaches, from one SLA-sorted page of live work.
 *
 * `overdue` trusts the card's own flag rather than re-deriving it from
 * `seconds_to_deadline`: the server computed both against its clock, and the
 * flag is the one the escalation sweep acts on. `truncated` is carried so the
 * command view can say "at least" rather than state a count it did not make.
 */
export function breachSummary(page: QueuePage): BreachSummary {
  let overdue = 0;
  let soon = 0;
  let soonUnassigned = 0;
  for (const card of page.items) {
    if (card.status === "closed") continue;
    if (card.overdue) {
      overdue += 1;
      continue;
    }
    const seconds = card.seconds_to_deadline;
    if (seconds !== null && seconds >= 0 && seconds <= DAY_SECONDS) {
      soon += 1;
      if (card.assigned_to_id === null) soonUnassigned += 1;
    }
  }
  return { overdue, soon, soonUnassigned, truncated: page.total > page.items.length };
}

/** The first block of a UUID, for a card label. The full id is in the panel. */
export function shortId(id: string): string {
  return id.split("-")[0] ?? id;
}
