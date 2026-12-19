import type { components } from "@/generated/api";
import { WORK_ORDER_ACTIONS } from "@/generated/enums";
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
 * A bulk move — §E19.3, Phase 14 ("bulk transitions").
 *
 * The upstream applies the action to each order independently and reports a
 * per-order outcome, so a refusal on one card is a row in the response rather
 * than a failure of the request. This route passes that report through
 * unchanged; the board renders it, because "eight moved, two were refused and
 * here is why" is the sentence an officer needs after a bulk action.
 */

type BulkRequest = components["schemas"]["BulkTransitionRequest"];

/** The upstream's own ceiling is `BULK_MAX_IDS`; this is a guard against a
 *  body nobody could have produced by clicking, not a second copy of it. */
const MAX_IDS = 500;

export async function POST(request: Request): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const body = await readObject(request);
  if (body === null) return problem(400, "That request could not be read.");

  const ids = body["work_order_ids"];
  const action = body["action"];
  if (
    !Array.isArray(ids) ||
    ids.length === 0 ||
    ids.length > MAX_IDS ||
    !ids.every((id) => isUuid(id)) ||
    typeof action !== "string" ||
    !(WORK_ORDER_ACTIONS as readonly string[]).includes(action)
  ) {
    return problem(422, "A bulk move needs one action and at least one work order.");
  }

  const reason = text(body["reason"], 2000);
  const parsed: BulkRequest = {
    work_order_ids: ids,
    action: action as BulkRequest["action"],
    ...(reason === null ? {} : { reason }),
  };

  const { data, error, response } = await upstream.POST("/api/v1/work-orders/bulk/transitions", {
    headers,
    body: parsed,
  });

  if (data === undefined) return refusal(response, error, "The bulk move was not recorded.");
  return ok(data);
}
