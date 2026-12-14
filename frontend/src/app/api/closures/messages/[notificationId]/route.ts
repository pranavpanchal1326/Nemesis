import {
  crossSite,
  DEVICE_HEADER,
  deviceOf,
  isUuid,
  noContent,
  problem,
  refusal,
  sameOrigin,
} from "@/server/bff";
import { upstream } from "@/server/upstream";

/** Mark one in-app message read — §21.1. Scoped to the presenting device. */
export async function POST(
  request: Request,
  context: { params: Promise<{ notificationId: string }> },
): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const device = deviceOf(request);
  if (device === null) return problem(400, "This device could not be identified.");

  const { notificationId } = await context.params;
  if (!isUuid(notificationId)) return problem(404, "That message does not exist.");

  const { error, response } = await upstream.POST(
    "/api/v1/closures/notifications/{notification_id}/read",
    {
      params: { path: { notification_id: notificationId }, header: { [DEVICE_HEADER]: device } },
    },
  );
  if (!response.ok) return refusal(response, error, "That message was not marked read.");
  return noContent();
}
