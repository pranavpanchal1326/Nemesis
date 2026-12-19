import type { components } from "@/generated/api";
import {
  crossSite,
  DEVICE_HEADER,
  deviceOf,
  isUuid,
  ok,
  problem,
  readObject,
  refusal,
  sameOrigin,
  text,
} from "@/server/bff";
import { upstream } from "@/server/upstream";

/**
 * A citizen's answer to "was it fixed?" — §21.2, G16.
 *
 * `confirmed: false` is a dispute, and a dispute should say why: the reason is
 * what the department reads when the job comes back. It is optional upstream
 * (a citizen standing in front of the same pothole needs no words) and
 * optional here.
 */

type ResponseRequest = components["schemas"]["ConfirmationResponseRequest"];

export async function POST(
  request: Request,
  context: { params: Promise<{ confirmationId: string }> },
): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const device = deviceOf(request);
  if (device === null) return problem(400, "This device could not be identified.");

  const { confirmationId } = await context.params;
  if (!isUuid(confirmationId)) return problem(404, "That question is no longer open.");

  const body = await readObject(request);
  if (body === null || typeof body["confirmed"] !== "boolean") {
    return problem(422, "An answer needs a yes or a no.");
  }
  const reason = text(body["reason"], 2000);
  const answer: ResponseRequest = {
    confirmed: body["confirmed"],
    ...(reason === null ? {} : { reason }),
  };

  const { data, error, response } = await upstream.POST(
    "/api/v1/closures/{confirmation_id}/response",
    {
      params: { path: { confirmation_id: confirmationId }, header: { [DEVICE_HEADER]: device } },
      body: answer,
    },
  );
  if (data === undefined) return refusal(response, error, "Your answer was not recorded.");
  return ok(data, 201);
}
