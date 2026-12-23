import type { components } from "@/generated/api";
import { ASSIGNEE_TYPES, WORK_ORDER_ACTIONS } from "@/generated/enums";
import {
  crossSite,
  isUuid,
  ok,
  problem,
  readObject,
  refusal,
  sameOrigin,
  text,
} from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * The per-order operations of §E19.3 and §E19.4, one handler per verb.
 *
 * One file for six upstream paths because they share everything except the
 * path and the body: the same session, the same id check, the same refusal
 * shape. Each branch below still calls the **typed** client with a literal
 * path, so a renamed upstream route fails to compile here exactly as it would
 * in its own file.
 *
 *   GET  candidates    → `/work-orders/{id}/candidates`           (work_orders:read)
 *   GET  closure       → `/work-orders/{id}/closure`              (work_orders:read)
 *   POST transitions   → `/work-orders/{id}/transitions`          (work_orders:transition)
 *   POST assignment    → `/work-orders/{id}/assignment`           (work_orders:assign)
 *   POST budget        → `/work-orders/{id}/budget`               (work_orders:budget)
 *   POST verification  → `/work-orders/{id}/closure/verification` (work_orders:verify_closure)
 *
 * The permission is the upstream's to enforce, and it does, per scope. This
 * route never checks one itself: a second, client-side copy of the rule would
 * be the copy that drifts.
 */

interface Context {
  params: Promise<{ id: string; operation: string }>;
}

type TransitionRequest = components["schemas"]["nemesis__api__v1__work_orders__TransitionRequest"];
type AssignRequest = components["schemas"]["AssignRequest"];
type BudgetRequest = components["schemas"]["BudgetRequest"];
type VerificationRequest = components["schemas"]["ClosureVerificationRequest"];

const NOT_HERE = "That work order is not on this board.";
const SHA256 = /^[0-9a-f]{64}$/;

export async function GET(_request: Request, context: Context): Promise<Response> {
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const { id, operation } = await context.params;
  if (!isUuid(id)) return problem(404, NOT_HERE);
  const path = { work_order_id: id };

  if (operation === "candidates") {
    const { data, error, response } = await upstream.GET(
      "/api/v1/work-orders/{work_order_id}/candidates",
      { headers, params: { path, query: { limit: 10 } }, cache: "no-store" },
    );
    return data === undefined
      ? refusal(response, error, "The candidates could not be ranked.")
      : ok(data);
  }

  if (operation === "closure") {
    const { data, error, response } = await upstream.GET(
      "/api/v1/work-orders/{work_order_id}/closure",
      { headers, params: { path }, cache: "no-store" },
    );
    return data === undefined
      ? refusal(response, error, "The closure record could not be read.")
      : ok(data);
  }

  return problem(404, "There is no such reading of a work order.");
}

export async function POST(request: Request, context: Context): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const { id, operation } = await context.params;
  if (!isUuid(id)) return problem(404, NOT_HERE);
  const path = { work_order_id: id };

  const body = await readObject(request);
  if (body === null) return problem(400, "That request could not be read.");

  if (operation === "transitions") {
    const parsed = readTransition(body);
    if (parsed === null) return problem(422, "A move needs one of the work-order actions.");
    const { data, error, response } = await upstream.POST(
      "/api/v1/work-orders/{work_order_id}/transitions",
      { headers, params: { path }, body: parsed },
    );
    return data === undefined
      ? refusal(response, error, "That move was not recorded.")
      : ok(data, 201);
  }

  if (operation === "assignment") {
    const parsed = readAssignment(body);
    if (parsed === null) return problem(422, "An assignment needs an assignee and its kind.");
    const { data, error, response } = await upstream.POST(
      "/api/v1/work-orders/{work_order_id}/assignment",
      { headers, params: { path }, body: parsed },
    );
    return data === undefined
      ? refusal(response, error, "That assignment was not recorded.")
      : ok(data, 201);
  }

  if (operation === "budget") {
    const parsed = readBudget(body);
    if (parsed === null) return problem(422, "A budget needs at least one line.");
    const { data, error, response } = await upstream.POST(
      "/api/v1/work-orders/{work_order_id}/budget",
      { headers, params: { path }, body: parsed },
    );
    return data === undefined
      ? refusal(response, error, "That budget was not recorded.")
      : ok(data, 201);
  }

  if (operation === "verification") {
    const parsed = readVerification(body);
    if (parsed === null) {
      return problem(422, "Verification needs a before and an after photograph.");
    }
    const { data, error, response } = await upstream.POST(
      "/api/v1/work-orders/{work_order_id}/closure/verification",
      { headers, params: { path }, body: parsed },
    );
    return data === undefined
      ? refusal(response, error, "The photographs were not compared.")
      : ok(data, 201);
  }

  return problem(404, "There is no such operation on a work order.");
}

function readTransition(body: Record<string, unknown>): TransitionRequest | null {
  const action = body["action"];
  if (typeof action !== "string") return null;
  if (!(WORK_ORDER_ACTIONS as readonly string[]).includes(action)) return null;
  const reason = text(body["reason"], 2000);
  return {
    action: action as TransitionRequest["action"],
    ...(reason === null ? {} : { reason }),
  };
}

function readAssignment(body: Record<string, unknown>): AssignRequest | null {
  const kind = body["assignee_type"];
  const assignee = body["assignee_id"];
  if (typeof kind !== "string" || !(ASSIGNEE_TYPES as readonly string[]).includes(kind)) {
    return null;
  }
  if (!isUuid(assignee)) return null;
  return { assignee_type: kind as AssignRequest["assignee_type"], assignee_id: assignee };
}

function readBudget(body: Record<string, unknown>): BudgetRequest | null {
  const lines = body["lines"];
  if (!Array.isArray(lines) || lines.length === 0 || lines.length > 100) return null;

  const parsed: BudgetRequest["lines"] = [];
  for (const line of lines) {
    if (typeof line !== "object" || line === null) return null;
    const record = line as Record<string, unknown>;
    const code = text(record["item_code"], 63);
    // A string, as the upstream insists: the number the officer typed is the
    // number that is multiplied by the rate (`BudgetLineRequest.quantity`).
    const quantity = text(record["quantity"], 32);
    if (code === null || quantity === null) return null;
    parsed.push({ item_code: code, quantity });
  }

  const source = text(body["funding_source"], 128);
  const year = text(body["fiscal_year"], 16);
  return {
    lines: parsed,
    ...(source === null ? {} : { funding_source: source }),
    ...(year === null ? {} : { fiscal_year: year }),
  };
}

function readVerification(body: Record<string, unknown>): VerificationRequest | null {
  const before = body["before_media_sha256"];
  const after = body["after_media_sha256"];
  if (typeof before !== "string" || typeof after !== "string") return null;
  if (!SHA256.test(before) || !SHA256.test(after)) return null;
  return { before_media_sha256: before, after_media_sha256: after };
}
