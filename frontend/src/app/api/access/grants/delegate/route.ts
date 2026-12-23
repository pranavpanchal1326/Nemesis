import type { components } from "@/generated/api";
import { readDelegation } from "@/console/roles/grants";
import { crossSite, ok, problem, readObject, refusal, sameOrigin } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * Delegate a role — §18.2, Phase 13 (`grants:delegate`).
 *
 * A delegation is a grant that must end and must say why: the upstream caps it
 * at ninety days and refuses a reason shorter than ten characters, and the
 * delegator can only hand on what they hold. Checked here as well so the
 * officer is told before the round trip; the upstream's check is the one that
 * counts.
 */

type DelegationSpec = components["schemas"]["DelegationSpec"];

export async function POST(request: Request): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const body = await readObject(request);
  const parsed = body === null ? null : readDelegation(body, new Date());
  if (parsed === null) {
    return problem(
      422,
      "A delegation needs a user, a role, a scope, an end within ninety days and a reason.",
    );
  }

  const spec: DelegationSpec = {
    to_user_id: parsed.userId,
    role_id: parsed.roleId,
    scope_kind: parsed.scopeKind,
    valid_until: parsed.validUntil,
    reason: parsed.reason,
    ...(parsed.scopeRef === null ? {} : { scope_ref: parsed.scopeRef }),
  };

  const { data, error, response } = await upstream.POST("/api/v1/access/grants/delegate", {
    headers,
    body: spec,
  });
  if (data === undefined) return refusal(response, error, "That delegation was not recorded.");
  return ok(data, 201);
}
