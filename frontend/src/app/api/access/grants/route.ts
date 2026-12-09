import type { components } from "@/generated/api";
import { readGrant } from "@/console/roles/grants";
import { crossSite, ok, problem, readObject, refusal, sameOrigin } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * Grant a role to a user, on a scope — §18.2, Phase 13.
 *
 * `grants:write`, enforced upstream. Every grant lands on the tenant's own
 * audit chain with the granting session's subject, which is why this goes
 * through a named user's session and never the deprecated shared token
 * (ADR-0066): a grant attributed to "an operator" is the record Phase 13
 * exists to stop writing.
 */

type GrantSpec = components["schemas"]["GrantSpec"];

export async function POST(request: Request): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const body = await readObject(request);
  const parsed = body === null ? null : readGrant(body);
  if (parsed === null) return problem(422, "A grant needs a user, a role and a scope.");

  const spec: GrantSpec = {
    user_id: parsed.userId,
    role_id: parsed.roleId,
    scope_kind: parsed.scopeKind,
    ...(parsed.scopeRef === null ? {} : { scope_ref: parsed.scopeRef }),
    ...(parsed.validUntil === null ? {} : { valid_until: parsed.validUntil }),
    ...(parsed.reason === null ? {} : { reason: parsed.reason }),
  };

  const { data, error, response } = await upstream.POST("/api/v1/access/grants", {
    headers,
    body: spec,
  });
  if (data === undefined) return refusal(response, error, "That grant was not recorded.");
  return ok(data, 201);
}
