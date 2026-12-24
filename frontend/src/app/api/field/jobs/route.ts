import { ok, refusal } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * The jobs that are the signed-in crew member's, three at most — §E21, ADR-0083.
 *
 * On the proxy's matcher, so reading it renews the fifteen-minute token. The
 * outbox relies on that: it reads this once before it uploads anything, and the
 * upload route itself is off the matcher (see `evidence/[id]/route.ts`).
 */
export async function GET(): Promise<Response> {
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const { data, error, response } = await upstream.GET("/api/v1/work-orders/mine", {
    headers,
    cache: "no-store",
  });
  return data === undefined ? refusal(response, error, "Your jobs could not be read.") : ok(data);
}
