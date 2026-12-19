import { DEVICE_HEADER, deviceOf, ok, problem } from "@/server/bff";
import { upstream } from "@/server/upstream";

/**
 * Everything a citizen's device has waiting — §21.2, §21.3, G16, FE-3.
 *
 * One read for three upstream reads: the open confirmation questions, the
 * in-app messages, and the streak. The tracking page needs all three on the
 * same paint, and on the phone it is opened from — often on a 2G connection in
 * a ward office queue — three round trips is three chances for the prompt that
 * matters to arrive last.
 *
 * **Public, and identified by device only** (ADR-0078). There is no operator
 * session here and there must not be: this is the citizen's surface. The
 * upstream scopes every read to the device header, so a device sees only the
 * questions its own reports were asked.
 *
 * A failed part is `null` rather than a failed whole. A streak the upstream
 * could not compute must not stop a citizen answering "was it fixed?".
 */
export async function GET(request: Request): Promise<Response> {
  const device = deviceOf(request);
  if (device === null) return problem(400, "This device could not be identified.");

  const header = { [DEVICE_HEADER]: device };
  const [pending, messages, streak] = await Promise.all([
    upstream.GET("/api/v1/closures/pending", { params: { header }, cache: "no-store" }),
    upstream.GET("/api/v1/closures/notifications", { params: { header }, cache: "no-store" }),
    upstream.GET("/api/v1/closures/streak", { params: { header }, cache: "no-store" }),
  ]);

  if (pending.data === undefined && messages.data === undefined && streak.data === undefined) {
    return problem(503, "Your messages could not be read just now.");
  }

  return ok({
    pending: pending.data?.confirmations ?? null,
    messages: messages.data ?? null,
    streak: streak.data ?? null,
  });
}
