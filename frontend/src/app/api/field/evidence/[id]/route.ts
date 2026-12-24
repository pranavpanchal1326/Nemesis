import { crossSite, isUuid, ok, problem, refusal, sameOrigin } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstreamFetch } from "@/server/upstream";

/**
 * A crew's photograph, on its way to the job it was taken for — ADR-0083.
 *
 * **Not on the proxy's matcher, on purpose.** Next buffers a request body that
 * passes through a proxy and cuts it at ten megabytes, and the API accepts
 * fifteen. A photograph the phone could not compress would arrive truncated.
 * The phone reads `/api/field/jobs` first, which is matched, so the token this
 * handler finds is a fresh one.
 */

const IDEMPOTENCY_HEADER = "Idempotency-Key";
/** §E21's two moments a crew stands at the job with a camera. */
const STAGES = new Set(["start", "complete"]);

export async function POST(
  request: Request,
  context: { params: Promise<{ id: string }> },
): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const session = await operatorHeaders();
  if (session === null) return noOperatorSession();

  const { id } = await context.params;
  if (!isUuid(id)) return problem(404, "That job is not one of yours.");

  // Required here as it is upstream: a photograph that cannot be sent twice
  // safely is one a dead zone can lose or double (ADR-0056).
  const key = request.headers.get(IDEMPOTENCY_HEADER);
  if (key === null) return problem(422, "That photo has no key to send it by.");

  const incoming = await request.formData().catch(() => null);
  const photo = incoming?.get("photo") ?? null;
  const stage = incoming?.get("stage") ?? null;
  if (photo === null || typeof photo === "string") {
    return problem(422, "There was no photo in that.");
  }
  if (typeof stage !== "string" || !STAGES.has(stage)) {
    return problem(422, "A job's photo is of the start or of the finished work.");
  }

  const body = new FormData();
  body.set("photo", photo, photo.name);
  body.set("stage", stage);
  const headers = new Headers(session);
  headers.set(IDEMPOTENCY_HEADER, key);

  // The raw request, because a `File` does not fit the generated body type
  // (`upstreamFetch`). That function takes a path the document knows and not a
  // filled-in one, and the id is a checked UUID by this point.
  const response = await upstreamFetch(
    `/api/v1/work-orders/${id}/evidence` as "/api/v1/work-orders/{work_order_id}/evidence",
    { method: "POST", body, headers },
  );
  const answer: unknown = await response.json().catch(() => null);
  if (response.status !== 202) {
    return refusal(response, answer, "That photo could not be sent.");
  }

  const accepted = ok(answer, 202);
  if (response.headers.get("Idempotent-Replay") !== null) {
    accepted.headers.set("Idempotent-Replay", "true");
  }
  return accepted;
}
