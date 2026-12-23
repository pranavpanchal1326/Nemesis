import { parseBoardQuery } from "@/console/work/board";
import { ok, refusal } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * The work board's list — §E19.3, Phase 14, FE-2.
 *
 * Read **as the signed-in user** (ADR-0079): `/api/v1/work-orders` is
 * `requires("work_orders:read")` and narrows to the session's scope in the
 * handler, so a zone officer's board shows their zone's jobs without this route
 * knowing what a zone is. The query is re-read through `parseBoardQuery` rather
 * than forwarded raw, so only the filters the upstream declares reach it.
 */
export async function GET(request: Request): Promise<Response> {
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const query = parseBoardQuery(new URL(request.url).searchParams);
  const { data, error, response } = await upstream.GET("/api/v1/work-orders", {
    headers,
    params: { query },
    cache: "no-store",
  });

  if (data === undefined) return refusal(response, error, "The work board could not be read.");
  return ok(data);
}
