import { crossSite, isUuid, noContent, problem, refusal, sameOrigin, text } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * Revoke a grant — §18.2, Phase 13 (`grants:write`).
 *
 * The reason is required by the upstream (`reason` is a required query
 * parameter) and carried onto the chain. A revoked grant is not deleted: it
 * stays listed with its revocation time, because who had access and when is
 * the question an audit asks.
 */
export async function DELETE(
  request: Request,
  context: { params: Promise<{ grantId: string }> },
): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const { grantId } = await context.params;
  if (!isUuid(grantId)) return problem(404, "That grant does not exist.");

  const reason = text(new URL(request.url).searchParams.get("reason"), 2000);
  if (reason === null) return problem(422, "Revoking a grant needs a reason.");

  const { error, response } = await upstream.DELETE("/api/v1/access/grants/{grant_id}", {
    headers,
    params: { path: { grant_id: grantId }, query: { reason } },
  });
  if (!response.ok) return refusal(response, error, "That grant was not revoked.");
  return noContent();
}
