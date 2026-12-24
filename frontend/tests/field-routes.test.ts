import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * The crew's upload, through this application to the job — ADR-0083.
 *
 * The API decides whose job it is. What this route owes is that a cross-site
 * page cannot send one, that it goes under the person's own token, and that
 * nothing but the photograph and its stage goes with it.
 */

const session = vi.hoisted(() => ({
  headers: null as Record<string, string> | null,
}));
vi.mock("@/server/console-session", () => ({
  operatorHeaders: () => Promise.resolve(session.headers),
  noOperatorSession: () => new Response(null, { status: 401 }),
}));

import { POST } from "@/app/api/field/evidence/[id]/route";
import { config } from "@/proxy";

const HERE = "https://console.example.org";
const JOB = "33333333-3333-4333-8333-333333333333";
const upstream = vi.fn<typeof fetch>();

beforeEach(() => {
  session.headers = { Authorization: "Bearer theirs" };
  upstream.mockImplementation(() =>
    Promise.resolve(
      Response.json(
        { evidence_id: "e", work_order_id: JOB, stage: "start", state: "pending" },
        { status: 202, headers: { "Idempotent-Replay": "true" } },
      ),
    ),
  );
  vi.stubGlobal("fetch", upstream);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

function send(
  changes: {
    readonly origin?: string;
    readonly key?: string | null;
    readonly stage?: string;
    readonly photo?: Blob | null;
    readonly job?: string;
  } = {},
): Promise<Response> {
  const body = new FormData();
  body.set("stage", changes.stage ?? "start");
  body.set("actor", "somebody else");
  const photo = changes.photo === undefined ? new Blob(["jpeg"]) : changes.photo;
  if (photo !== null) body.set("photo", photo, "capture.jpg");
  const headers = new Headers({ origin: changes.origin ?? HERE, host: "console.example.org" });
  if (changes.key !== null) headers.set("Idempotency-Key", changes.key ?? "key-12345678");
  return POST(new Request(`${HERE}/api/field/evidence/x`, { method: "POST", headers, body }), {
    params: Promise.resolve({ id: changes.job ?? JOB }),
  });
}

describe("ADR-0083 — the upload route", () => {
  it("sends the photograph and its stage to that job, as the person", async () => {
    const answer = await send();
    expect(answer.status).toBe(202);
    expect(answer.headers.get("Idempotent-Replay")).toBe("true");

    const [url, init] = upstream.mock.calls[0] ?? [];
    expect((url as URL).pathname).toBe(`/api/v1/work-orders/${JOB}/evidence`);
    const headers = new Headers(init?.headers);
    expect(headers.get("Authorization")).toBe("Bearer theirs");
    expect(headers.get("Idempotency-Key")).toBe("key-12345678");
    expect([...(init?.body as FormData).keys()].sort()).toEqual(["photo", "stage"]);
  });

  it.each([
    ["another site", { origin: "https://evil.example" }, 403],
    ["no key to send it by", { key: null }, 422],
    ["a stage no crew photographs", { stage: "midpoint" }, 422],
    ["no photograph", { photo: null }, 422],
    ["an id that is not one", { job: "../../access/grants" }, 404],
  ])("refuses %s before the API hears of it", async (_why, changes, status) => {
    expect((await send(changes)).status).toBe(status);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("answers 401 with nobody signed in, which is what makes the phone wait", async () => {
    session.headers = null;
    expect((await send()).status).toBe(401);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("keeps the upload off the proxy, which would cut a large photograph short", () => {
    expect(config.matcher).toContain("/api/field/jobs");
    expect(config.matcher.some((path) => path.startsWith("/api/field/:"))).toBe(false);
    expect(config.matcher.some((path) => path.includes("evidence"))).toBe(false);
  });
});
