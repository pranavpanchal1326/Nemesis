import { NextResponse } from "next/server";

import type { components } from "@/generated/api";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

type Investigation = components["schemas"]["Investigation"];

/**
 * What the Investigation Agent found about one item, read as the signed-in
 * reviewer (ADR-0079). The backend applies the item's own authorization, so a
 * reviewer who cannot open the item cannot open its trace either.
 */
export async function GET(
  _request: Request,
  context: { params: Promise<{ itemId: string }> },
): Promise<Response> {
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const { itemId } = await context.params;
  const { data, error, response } = await upstream.GET(
    "/api/v1/review/queue/{item_id}/investigation",
    { headers, params: { path: { item_id: itemId } } },
  );

  if (error !== undefined) {
    const status = response.status === 200 ? 502 : response.status;
    return NextResponse.json(
      { status, title: "The agent's notes could not be read." },
      { status, headers: { "Cache-Control": "no-store" } },
    );
  }
  return NextResponse.json(data satisfies Investigation, {
    headers: { "Cache-Control": "no-store" },
  });
}
