import type { components } from "@/generated/api";
import { BOARD_SORTS } from "@/console/work/board";
import {
  crossSite,
  isUuid,
  ok,
  problem,
  readObject,
  refusal,
  sameOrigin,
  text,
} from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * Saved board views — §E19.3, ADR-0073 ("a saved view is not event-sourced").
 *
 * A view is a named filter, owned by one officer and optionally shared with
 * their department. The upstream restricts `filters` to its declared
 * `allowed_filters` and answers anything else with a 422 that names the key,
 * which is forwarded: "unknown filter 'ward'" is the right sentence for the
 * person who typed it.
 */

type ViewRequest = components["schemas"]["SavedViewRequest"];

export async function GET(): Promise<Response> {
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const { data, error, response } = await upstream.GET("/api/v1/work-orders/views", {
    headers,
    cache: "no-store",
  });
  if (data === undefined) return refusal(response, error, "The saved views could not be read.");
  return ok(data);
}

export async function POST(request: Request): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const body = await readObject(request);
  if (body === null) return problem(400, "That request could not be read.");

  const name = text(body["name"], 120);
  const filters = body["filters"];
  const sort = body["sort"];
  const department = body["department_id"];
  if (
    name === null ||
    typeof filters !== "object" ||
    filters === null ||
    Array.isArray(filters) ||
    (sort !== undefined && !(BOARD_SORTS as readonly unknown[]).includes(sort)) ||
    (department !== undefined && department !== null && !isUuid(department))
  ) {
    return problem(422, "A view needs a name and a set of filters.");
  }

  const parsed: ViewRequest = {
    name,
    filters: filters as Record<string, unknown>,
    is_shared: body["is_shared"] === true,
    ...(typeof sort === "string" ? { sort } : {}),
    ...(typeof department === "string" ? { department_id: department } : {}),
  };

  const { data, error, response } = await upstream.POST("/api/v1/work-orders/views", {
    headers,
    body: parsed,
  });
  if (data === undefined) return refusal(response, error, "That view was not saved.");
  return ok(data, 201);
}
