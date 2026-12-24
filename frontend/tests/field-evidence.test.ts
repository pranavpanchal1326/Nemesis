import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { metresBetween, photoState, stillChecking } from "../src/field/job-list.ts";
import type { FieldJob, FieldJobs } from "../src/lib/api/field.ts";
import type { ComplaintDraft } from "../src/lib/api/complaints.ts";
import { drain, enqueue, evidenceOf, type QueuedSubmission } from "../src/lib/offline/queue.ts";

/**
 * A crew's photograph, from the phone to the job — §E21, ADR-0083.
 *
 * Two decisions a screen then states as fact: whose name a photograph may be
 * sent under and when, and what the job list may say about it. The store is
 * stood in for by a map, so what is tested is the outbox's own policy; that
 * IndexedDB keeps a row across a restart is `tests/field.spec.ts`'s to ask.
 */

const store = vi.hoisted(() => new Map<string, unknown>());

vi.mock("../src/lib/offline/db.ts", () => ({
  OUTBOX: "outbox",
  openQueue: () => Promise.resolve({}),
  request: (value: unknown) => Promise.resolve(value),
  withStore: async (_mode: string, work: (s: unknown) => unknown) =>
    await work({
      index: () => ({ getAll: () => [...store.values()] }),
      get: (key: string) => store.get(key),
      put: (row: { idempotencyKey: string }) => store.set(row.idempotencyKey, row),
      delete: (key: string) => store.delete(key),
    }),
}));

const ME = "11111111-1111-4111-8111-111111111111";
const SOMEBODY_ELSE = "22222222-2222-4222-8222-222222222222";
const JOB = "33333333-3333-4333-8333-333333333333";

function photograph(key: string) {
  return {
    idempotencyKey: key,
    workOrderId: JOB,
    stage: "start" as const,
    takenBy: ME,
    photo: new Blob(["jpeg"], { type: "image/jpeg" }),
  };
}

const report: ComplaintDraft = {
  idempotencyKey: "report-1",
  latitude: 18.5,
  longitude: 73.8,
  deviceFingerprint: "d",
  photo: new Blob(["jpeg"]),
};

const row = (key: string) => store.get(key) as QueuedSubmission;

function json(body: unknown, status = 200): Response {
  return Response.json(body, { status });
}

/** The BFF, answering. Returns the requests that reached it. */
function city(answers: {
  readonly jobs: () => Response;
  readonly evidence?: (init: RequestInit) => Response | Promise<Response>;
}): { path: string; init: RequestInit }[] {
  const seen: { path: string; init: RequestInit }[] = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit = {}) => {
    seen.push({ path, init });
    if (path === "/api/field/jobs") return answers.jobs();
    if (path === "/api/complaints") return json({ complaint_id: "c-1" }, 202);
    return (await answers.evidence?.(init)) ?? json({ state: "pending" }, 202);
  });
  return seen;
}

const signedInAs = (person: string) => () =>
  json({ items: [], total: 0, as_of: "2026-12-23T10:00:00Z", crew_member_id: person });
const signedOut = () => json({ title: "This action needs you to be signed in." }, 401);
const uploads = (seen: { path: string; init: RequestInit }[]) =>
  seen.filter((request) => request.path.startsWith("/api/field/evidence/"));

beforeEach(() => {
  store.clear();
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ADR-0083 — whose photograph it is, and when it goes", () => {
  it("sends it to its job, at its stage, under the key it was taken with", async () => {
    const seen = city({ jobs: signedInAs(ME) });
    await enqueue(photograph("photo-1"));
    await drain();

    const [upload] = uploads(seen);
    expect(upload?.path).toBe(`/api/field/evidence/${JOB}`);
    expect(new Headers(upload?.init.headers).get("Idempotency-Key")).toBe("photo-1");
    expect((upload?.init.body as FormData).get("stage")).toBe("start");
    expect(row("photo-1")).toMatchObject({ state: "sent", complaintId: null });
  });

  it("keeps it on a signed-out phone, uploads nothing, and still files reports", async () => {
    const seen = city({ jobs: signedOut });
    await enqueue(photograph("photo-1"));
    await enqueue(report);
    await drain();

    expect(uploads(seen)).toHaveLength(0);
    expect(row("photo-1")).toMatchObject({ state: "waiting", attempts: 0, failure: null });
    expect(row("report-1").state).toBe("sent");
  });

  it("does not send one person's photograph under the next person's name", async () => {
    const seen = city({ jobs: signedInAs(SOMEBODY_ELSE) });
    await enqueue(photograph("photo-1"));
    await drain();
    expect(uploads(seen)).toHaveLength(0);
    expect(row("photo-1").state).toBe("waiting");

    const later = city({ jobs: signedInAs(ME) });
    await drain();
    expect(uploads(later)).toHaveLength(1);
    expect(row("photo-1").state).toBe("sent");
  });

  it("does not count a session that ended mid-upload as an attempt", async () => {
    city({ jobs: signedInAs(ME), evidence: signedOut });
    await enqueue(photograph("photo-1"));
    await drain();
    expect(row("photo-1")).toMatchObject({ state: "waiting", attempts: 0 });
  });

  it("stops at a job that has moved on, with the city's own sentence", async () => {
    city({
      jobs: signedInAs(ME),
      evidence: () => json({ title: "Conflict", detail: "This job is closed." }, 409),
    });
    await enqueue(photograph("photo-1"));
    await drain();
    expect(row("photo-1")).toMatchObject({ state: "parked", failure: "This job is closed." });
  });

  it("tries again when there is no signal to ask over", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new TypeError("offline")));
    await enqueue(photograph("photo-1"));
    await drain();
    expect(row("photo-1").state).toBe("retrying");
  });

  it("sends the one taken while the first was uploading", async () => {
    const seen = city({
      jobs: signedInAs(ME),
      evidence: async () => {
        if (!store.has("photo-2")) {
          await enqueue(photograph("photo-2"));
          await drain();
        }
        return json({ state: "pending" }, 202);
      },
    });
    await enqueue(photograph("photo-1"));
    await drain();
    expect(uploads(seen)).toHaveLength(2);
    expect(row("photo-2").state).toBe("sent");
  });

  it("reads a row written before evidence existed as a report", async () => {
    await enqueue(report);
    expect(evidenceOf(row("report-1"))).toBeNull();
  });
});

// ---------------------------------------------------------------------------

function job(state: string | null, refusal: string | null = null): FieldJob {
  return {
    work_order_id: JOB,
    status: "in_progress",
    category: "roads.pothole",
    ward: "Kothrud",
    first_reported: "2026-12-20T10:00:00Z",
    sla_deadline: null,
    overdue: false,
    latitude: 18.5,
    longitude: 73.8,
    evidence: [
      { stage: "start", state, refusal },
      { stage: "complete", state: null, refusal: null },
    ],
  };
}

function queued(state: QueuedSubmission["state"]): QueuedSubmission {
  return {
    idempotencyKey: "photo-1",
    draft: photograph("photo-1"),
    state,
    attempts: 0,
    createdAt: 0,
    complaintId: null,
    replayed: false,
    failure: null,
  };
}

describe("ADR-0083 — the list never claims more than is true", () => {
  it.each([
    [null, null, "none"],
    ["pending", null, "checking"],
    ["recorded", null, "recorded"],
    ["refused", "unreadable", "unreadable"],
    ["refused", "job_moved_on", "job_moved_on"],
    ["refused", "not_processed", "not_processed"],
    ["refused", "a reason added next year", "not_processed"],
  ])("reads %s/%s as %s", (state, refusal, expected) => {
    expect(photoState(job(state, refusal), "start", [])).toBe(expected);
  });

  it("says a photograph still on the phone is on the phone, whatever came before", () => {
    for (const state of ["queued", "sending", "retrying", "waiting"] as const) {
      expect(photoState(job("refused", "unreadable"), "start", [queued(state)])).toBe("unsent");
    }
    // Refused by the city: the outbox says why, and the job has what it had.
    expect(photoState(job("recorded"), "start", [queued("parked")])).toBe("recorded");
  });

  it("calls a photograph sent since the list was read being checked, not missing", () => {
    expect(photoState(job(null), "start", [queued("sent")])).toBe("checking");
    expect(photoState(job(null), "complete", [queued("sent")])).toBe("none");
  });

  it("reads the list again only while something is being checked", () => {
    const list = (state: string | null): FieldJobs => ({
      items: [job(state)],
      total: 1,
      as_of: "2026-12-23T10:00:00Z",
      crew_member_id: ME,
    });
    expect(stillChecking(list("pending"), [])).toBe(true);
    expect(stillChecking(list("recorded"), [])).toBe(false);
    expect(stillChecking(null, [])).toBe(false);
  });

  it("measures the walk between two places", () => {
    const here = { latitude: 18.5074, longitude: 73.8077 };
    expect(metresBetween(here, here)).toBe(0);
    // A hundredth of a degree of latitude is 1.11 km anywhere on earth.
    expect(metresBetween(here, { ...here, latitude: 18.5174 })).toBeCloseTo(1112, 0);
  });
});
