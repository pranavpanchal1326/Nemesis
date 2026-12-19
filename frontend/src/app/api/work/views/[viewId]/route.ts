import { crossSite, isUuid, noContent, problem, refusal, sameOrigin } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/** Delete a saved view. The upstream refuses a view the caller does not own. */
export async function DELETE(
  request: Request,
  context: { params: Promise<{ viewId: string }> },
): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const { viewId } = await context.params;
  if (!isUuid(viewId)) return problem(404, "That view does not exist.");

  const { error, response } = await upstream.DELETE("/api/v1/work-orders/views/{view_id}", {
    headers,
    params: { path: { view_id: viewId } },
  });
  if (!response.ok) return refusal(response, error, "That view was not deleted.");
  return noContent();
}
