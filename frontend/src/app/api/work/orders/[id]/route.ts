import { isUuid, ok, problem, refusal } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * One work order, with its budget, milestones and the raw chain trail —
 * §E19.3. The board's side panel reads this when a card is opened.
 */
export async function GET(
  _request: Request,
  context: { params: Promise<{ id: string }> },
): Promise<Response> {
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const { id } = await context.params;
  if (!isUuid(id)) return problem(404, "That work order is not on this board.");

  const { data, error, response } = await upstream.GET("/api/v1/work-orders/{work_order_id}", {
    headers,
    params: { path: { work_order_id: id }, query: { limit: 50 } },
    cache: "no-store",
  });

  if (data === undefined) return refusal(response, error, "That work order could not be read.");
  return ok(data);
}
