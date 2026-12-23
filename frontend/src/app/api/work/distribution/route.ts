import { ok, refusal } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * The assignment distribution — §15.3, ADR-0075.
 *
 * Tenant-wide by construction and labelled as such in its own `scope` field:
 * a concentration warning computed over one zone would miss the contractor
 * winning a little in every zone. The board renders it beside the candidates
 * so the pattern is in front of the officer at the moment of the decision,
 * and it blocks nothing.
 */
export async function GET(request: Request): Promise<Response> {
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const raw = Number(new URL(request.url).searchParams.get("window_days") ?? "90");
  const windowDays = Number.isInteger(raw) ? Math.min(Math.max(raw, 7), 365) : 90;

  const { data, error, response } = await upstream.GET(
    "/api/v1/work-orders/assignment-distribution",
    { headers, params: { query: { window_days: windowDays } }, cache: "no-store" },
  );
  if (data === undefined) return refusal(response, error, "The distribution could not be read.");
  return ok(data);
}
