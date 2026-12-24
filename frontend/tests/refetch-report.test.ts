import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { complaintHistoryKey, complaintKey, refetchReport } from "@/lib/api/queries";

/**
 * From a name on the stream to a read — ADR-0089.
 *
 * The stream says a report's handle and the read path takes its id. The cache
 * is where the two meet, so these run against a real `QueryClient`.
 */

const MINE = { id: "report-mine", handle: "rpt_mine" };
const THEIRS = { id: "report-theirs", handle: "rpt_theirs" };

let client: QueryClient;
let stops: (() => void)[] = [];

function mount(
  key: readonly unknown[],
  read: () => Promise<{ stream_handle: string }>,
): ReturnType<typeof vi.fn> {
  const queryFn = vi.fn(read);
  stops.push(
    new QueryObserver(client, { queryKey: key, queryFn, retry: false }).subscribe(() => undefined),
  );
  return queryFn;
}

const says = (handle: string) => () => Promise.resolve({ stream_handle: handle });

async function settled(): Promise<void> {
  await vi.waitFor(() => {
    expect(client.isFetching()).toBe(0);
  });
}

beforeEach(() => {
  client = new QueryClient();
  client.mount();
});

afterEach(() => {
  for (const stop of stops) stop();
  stops = [];
  client.clear();
  client.unmount();
});

describe("a report's handle reaches that report's reads and no others", () => {
  it("refetches the projection and the ledger, and leaves the neighbour alone", async () => {
    const mine = mount(complaintKey(MINE.id), says(MINE.handle));
    const ledger = mount(complaintHistoryKey(MINE.id), says(MINE.handle));
    const theirs = mount(complaintKey(THEIRS.id), says(THEIRS.handle));
    await settled();

    await refetchReport(client, MINE.handle);

    expect(mine).toHaveBeenCalledTimes(2);
    expect(ledger).toHaveBeenCalledTimes(2);
    expect(theirs).toHaveBeenCalledTimes(1);
  });

  it("works where only the ledger is mounted, as on the film's pipeline act", async () => {
    const ledger = mount(complaintHistoryKey(MINE.id), says(MINE.handle));
    await settled();

    await refetchReport(client, MINE.handle);
    expect(ledger).toHaveBeenCalledTimes(2);
  });

  it("does nothing for a handle nobody on screen is reading", async () => {
    const mine = mount(complaintKey(MINE.id), says(MINE.handle));
    await settled();

    await refetchReport(client, "rpt_somebody_else");
    expect(mine).toHaveBeenCalledTimes(1);
  });
});

describe("an event that beats the first read", () => {
  it("waits for that read, then asks again, so the hint is not dropped", async () => {
    let answer: (body: { stream_handle: string }) => void = () => undefined;
    const first = new Promise<{ stream_handle: string }>((resolve) => {
      answer = resolve;
    });
    let calls = 0;
    const mine = mount(complaintKey(MINE.id), () => {
      calls += 1;
      return calls === 1 ? first : says(MINE.handle)();
    });

    const refetched = refetchReport(client, MINE.handle);
    // Joined, not restarted.
    expect(mine).toHaveBeenCalledTimes(1);

    answer({ stream_handle: MINE.handle });
    await refetched;
    expect(mine).toHaveBeenCalledTimes(2);
  });

  it("does not retry a read that already failed on every event in the city", async () => {
    const missing = mount(complaintKey("mistyped"), () => Promise.reject(new Error("404")));
    await settled();

    await refetchReport(client, THEIRS.handle);
    expect(missing).toHaveBeenCalledTimes(1);
  });
});
