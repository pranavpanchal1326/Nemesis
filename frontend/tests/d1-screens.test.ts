import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { SeverityWhy } from "@/citizen/SeverityWhy";
import {
  closedBy,
  conditions,
  evidencePair,
  outcomeSpread,
  score,
  type ClosureRecord,
} from "@/console/closure/closure";
import {
  grantState,
  instant,
  readDelegation,
  readGrant,
  scopeNeedsRef,
} from "@/console/roles/grants";
import {
  BOARD_LIMIT,
  boardAddress,
  breachSummary,
  cardLevel,
  columns,
  commonActions,
  deadline,
  needsReason,
  parseBoardQuery,
  type QueueCard,
  type QueuePage,
} from "@/console/work/board";
import type { Complaint } from "@/lib/api/complaints";
import { explain } from "@/lib/severity-breakdown";

/**
 * D1's pure halves — the board, the closure record, the grant reader and the
 * severity working.
 *
 * Each of these decides something a screen then states as fact: which moves
 * a selection has in common, whether a closure was confirmed by a person or by
 * silence, whether a grant is live, whether a score's arithmetic reproduces.
 * A screen can be read and still be wrong in any of those, so they are
 * asserted here, without a browser and without the stack.
 */

const A = "00000000-0000-4000-8000-00000000000a";
const B = "00000000-0000-4000-8000-00000000000b";
const SHA_1 = "1".repeat(64);
const SHA_2 = "2".repeat(64);

function card(overrides: Partial<QueueCard>): QueueCard {
  return {
    actual_cost: null,
    assigned_to_id: null,
    assigned_to_type: null,
    available_actions: [],
    budgeted_cost: null,
    category: null,
    cluster_id: A,
    created_at: "2026-12-01T00:00:00Z",
    department_code: null,
    department_id: null,
    first_reported: "2026-12-01T00:00:00Z",
    fund_released: false,
    milestone_stage: null,
    overdue: false,
    report_count: 1,
    seconds_to_deadline: null,
    severity: null,
    sla_deadline: null,
    sla_escalate_at: null,
    sla_escalated_at: null,
    sla_response_deadline: null,
    status: "created",
    updated_at: "2026-12-01T00:00:00Z",
    ward: null,
    work_order_id: A,
    ...overrides,
  };
}

function page(items: readonly QueueCard[], total = items.length): QueuePage {
  return {
    as_of: "2026-12-09T00:00:00Z",
    items: [...items],
    limit: BOARD_LIMIT,
    offset: 0,
    sort: "sla",
    total,
  };
}

function record(overrides: Partial<ClosureRecord>): ClosureRecord {
  return {
    closed_at: null,
    confirmation_channel: null,
    confirmation_kind: null,
    confirmation_requested_at: null,
    confirmation_window_hours: null,
    dispute_reason: null,
    disputed_at: null,
    outcomes: {},
    perceptual_hash_distance: null,
    perceptual_hash_matched: null,
    reporters_asked: 0,
    ssim_passed: null,
    ssim_score: null,
    ssim_threshold: null,
    status: "pending_verification",
    verified_at: null,
    work_order_id: A,
    ...overrides,
  };
}

describe("a card's severity", () => {
  it("bands the 0–10 score the queue sends, and leaves an unscored job unscored", () => {
    expect([9.1, 6.4, 4, 1.2, 0, null].map((severity) => cardLevel(card({ severity })))).toEqual([
      "critical",
      "high",
      "medium",
      "low",
      "low",
      null,
    ]);
  });
});

describe("the work board", () => {
  it("always draws six columns, in lifecycle order, empty ones included", () => {
    const drawn = columns([card({ status: "assigned" })]);
    expect(drawn.map((column) => column.status)).toEqual([
      "created",
      "assigned",
      "in_progress",
      "pending_verification",
      "closed",
      "disputed",
    ]);
    expect(drawn.find((column) => column.status === "assigned")?.cards).toHaveLength(1);
  });

  it("offers only the moves every selected order allows, and never assign in bulk", () => {
    const selection = [
      card({ available_actions: ["assign", "start", "dispute"] }),
      card({ available_actions: ["assign", "start"] }),
    ];
    expect(commonActions(selection)).toEqual(["start"]);
    expect(commonActions([])).toEqual([]);
  });

  it("asks for a reason exactly where the backend requires one", () => {
    expect(needsReason("return_for_rework")).toBe(true);
    expect(needsReason("dispute")).toBe(true);
    expect(needsReason("reopen")).toBe(true);
    expect(needsReason("start")).toBe(false);
    expect(needsReason("close")).toBe(false);
  });

  it("states a deadline as a span, and overdue as its own fact", () => {
    expect(deadline(90_000)).toEqual({ overdue: false, span: "1d 1h" });
    expect(deadline(-3_660)).toEqual({ overdue: true, span: "1h 1m" });
    expect(deadline(59)).toEqual({ overdue: false, span: "0m" });
  });

  it("reads a URL into a query and drops what it does not recognise", () => {
    const query = parseBoardQuery(
      new URLSearchParams(
        `status=closed&sort=severity&overdue_only=true&department_id=${B}&limit=9999&status2=x`,
      ),
    );
    expect(query).toMatchObject({
      status: "closed",
      sort: "severity",
      overdue_only: true,
      department_id: B,
    });
    expect(parseBoardQuery(new URLSearchParams("status=bogus&sort=name&department_id=1"))).toEqual(
      {},
    );
  });

  it("writes a query to the address bar as only what somebody chose, and reads it back", () => {
    // The default board is the bare path: no page size, no default order.
    expect(boardAddress({ sort: "sla", limit: BOARD_LIMIT })).toBe("");
    // A false flag is not a filter; a non-default order is.
    expect(
      boardAddress({ sort: "severity", overdue_only: true, unassigned_only: false, limit: 50 }),
    ).toBe("?overdue_only=true&sort=severity");

    // Round trip: what the board writes, the page reads back as the same filters.
    const chosen = { status: "assigned", department_id: B, overdue_only: true } as const;
    const back = parseBoardQuery(new URLSearchParams(boardAddress({ ...chosen, sort: "sla" })));
    expect(back).toEqual(chosen);
  });

  it("counts the breach line from live work only, and says when it saw one page", () => {
    const summary = breachSummary(
      page(
        [
          card({ overdue: true, seconds_to_deadline: -10 }),
          card({ seconds_to_deadline: 3_600 }),
          card({ seconds_to_deadline: 7_200, assigned_to_id: B }),
          card({ seconds_to_deadline: 200_000 }),
          card({ status: "closed", overdue: true }),
        ],
        12,
      ),
    );
    expect(summary).toEqual({ overdue: 1, soon: 2, soonUnassigned: 1, truncated: true });
  });
});

describe("the closure record", () => {
  it("keeps a citizen's yes, silence and a department's close as three facts", () => {
    expect(closedBy(record({ confirmation_kind: "citizen_confirmed" }))).toBe("citizen_confirmed");
    expect(closedBy(record({ confirmation_kind: "auto_unconfirmed" }))).toBe("auto_unconfirmed");
    expect(closedBy(record({ confirmation_kind: "department_closed" }))).toBe("department_closed");
    expect(closedBy(record({ confirmation_requested_at: "2026-12-09T00:00:00Z" }))).toBe("pending");
    expect(closedBy(record({}))).toBe("open");
  });

  it("never lets an auto-confirmation meet the citizen's condition", () => {
    const pair = { before: SHA_1, after: SHA_2 };
    const silent = conditions(
      record({
        ssim_passed: true,
        confirmation_requested_at: "2026-12-09T00:00:00Z",
        confirmation_kind: "auto_unconfirmed",
      }),
      pair,
    );
    expect(silent.map((condition) => condition.met)).toEqual([true, true, true, false]);

    const answered = conditions(
      record({
        ssim_passed: true,
        confirmation_requested_at: "2026-12-09T00:00:00Z",
        confirmation_kind: "citizen_confirmed",
      }),
      pair,
    );
    expect(answered.every((condition) => condition.met)).toBe(true);
  });

  it("compares the first start photograph with the last completed one", () => {
    const milestones = [
      { stage: "start", media_sha256: null },
      { stage: "start", media_sha256: SHA_1 },
      { stage: "complete", media_sha256: SHA_2 },
      { stage: "complete", media_sha256: "3".repeat(64) },
      { stage: "complete", media_sha256: "not-a-hash" },
    ] as unknown as Parameters<typeof evidencePair>[0];
    expect(evidencePair(milestones)).toEqual({ before: SHA_1, after: "3".repeat(64) });
    expect(evidencePair([])).toEqual({ before: null, after: null });
  });

  it("shows every outcome, zeros and unknown ones included", () => {
    const spread = outcomeSpread(record({ outcomes: { confirmed: 1, novel: 2 } }));
    expect(spread.map((row) => row.outcome)).toEqual([
      "confirmed",
      "auto_confirmed",
      "disputed",
      "pending",
      "superseded",
      "novel",
    ]);
    expect(spread.find((row) => row.outcome === "disputed")?.count).toBe(0);
  });

  it("prints a score to the backend's precision, and absence as absence", () => {
    expect(score(0.41234)).toBe("0.412");
    expect(score(null)).toBe("—");
  });
});

describe("grants and delegation", () => {
  const now = new Date("2026-12-09T12:00:00Z");

  it("needs a reference for a scope that is about something", () => {
    expect(scopeNeedsRef("tenant")).toBe(false);
    expect(scopeNeedsRef("self")).toBe(false);
    expect(scopeNeedsRef("department")).toBe(true);
    expect(readGrant({ user_id: A, role_id: B, scope_kind: "department" })).toBeNull();
    expect(
      readGrant({ user_id: A, role_id: B, scope_kind: "department", scope_ref: A }),
    ).toMatchObject({ scopeKind: "department", scopeRef: A });
  });

  it("drops a scope reference a scope does not take, and refuses an unknown scope", () => {
    expect(readGrant({ user_id: A, role_id: B, scope_ref: A })?.scopeRef).toBeNull();
    expect(readGrant({ user_id: A, role_id: B, scope_kind: "planet" })).toBeNull();
    expect(readGrant({ user_id: "me", role_id: B })).toBeNull();
  });

  it("reads 'valid until the 14th' as through the 14th", () => {
    expect(instant("2026-12-14")).toBe("2026-12-14T23:59:59.000Z");
    expect(instant("not a date")).toBeNull();
    expect(readGrant({ user_id: A, role_id: B, valid_until: "soon" })).toBeNull();
  });

  it("holds a delegation to an end date within ninety days and a ten-character reason", () => {
    const base = { to_user_id: A, role_id: B, scope_kind: "tenant" };
    expect(
      readDelegation({ ...base, valid_until: "2026-12-20", reason: "covering leave" }, now),
    ).toMatchObject({ userId: A, reason: "covering leave" });
    expect(readDelegation({ ...base, valid_until: "2026-12-20", reason: "short" }, now)).toBeNull();
    expect(readDelegation({ ...base, reason: "covering leave" }, now)).toBeNull();
    expect(
      readDelegation({ ...base, valid_until: "2027-06-01", reason: "covering leave" }, now),
    ).toBeNull();
    expect(
      readDelegation({ ...base, valid_until: "2026-12-01", reason: "covering leave" }, now),
    ).toBeNull();
  });

  it("says where a grant stands, and revocation outranks every date", () => {
    const open = { revoked_at: null, valid_from: null, valid_until: null };
    expect(grantState(open, now)).toBe("live");
    expect(grantState({ ...open, valid_until: "2026-12-01T00:00:00Z" }, now)).toBe("expired");
    expect(grantState({ ...open, valid_from: "2026-12-10T00:00:00Z" }, now)).toBe("scheduled");
    expect(
      grantState(
        {
          revoked_at: "2026-12-02T00:00:00Z",
          valid_from: null,
          valid_until: "2026-12-01T00:00:00Z",
        },
        now,
      ),
    ).toBe("revoked");
  });
});

describe("the citizen's severity badge", () => {
  it.each([
    [9.1, "critical"],
    [6.4, "high"],
    [4, "medium"],
    [1.2, "low"],
  ])("bands a stored score of %s as %s, and prints the score as stored", (stored, level) => {
    const html = renderToStaticMarkup(
      createElement(SeverityWhy, {
        complaint: { severity_score: stored } as Complaint,
        strings: { locale: "en", namespace: "common", bundle: {}, missing: new Set<string>() },
      }),
    );
    expect(html).toContain(`data-severity="${level}"`);
    expect(html).toContain(stored.toFixed(2));
  });
});

describe("the severity working", () => {
  it("reproduces the score from the breakdown, and names only what decided it", () => {
    const explanation = explain(
      {
        components: { hazard: 0.8, reach: 0.5 },
        weights: { hazard: 0.6, reach: 0.4 },
        multiplier_applied: 1,
        floor_applied: 0.1,
        density_multiplier: 1,
        reason: "initial",
        score: 0.68,
      },
      null,
    );
    expect(explanation?.rows.map((row) => row.factor)).toEqual(["hazard", "reach"]);
    expect(explanation?.weightedSum).toBeCloseTo(0.68);
    expect(explanation?.multiplier).toBeNull();
    expect(explanation?.floor).toBeNull();
    expect(explanation?.density).toBeNull();
    expect(explanation?.reproduces).toBe(true);
  });

  it("shows the floor when it was the larger term, and density when it moved the score", () => {
    const explanation = explain(
      {
        components: { hazard: 0.1 },
        weights: { hazard: 1 },
        multiplier_applied: 1.5,
        floor_applied: 0.4,
        density_multiplier: 1.25,
        reason: "cluster_density",
        score: 0.5,
      },
      null,
    );
    expect(explanation?.multiplier).toBe(1.5);
    expect(explanation?.floor).toBe(0.4);
    expect(explanation?.density).toBe(1.25);
    expect(explanation?.computed).toBeCloseTo(0.5);
    expect(explanation?.reason).toBe("cluster_density");
  });

  it("marks a defaulted factor, and says so when the arithmetic does not reproduce", () => {
    const explanation = explain(
      { components: { hazard: 0.5 }, weights: { hazard: 1 }, missing_components: ["hazard"] },
      0.9,
    );
    expect(explanation?.rows[0]?.defaulted).toBe(true);
    expect(explanation?.score).toBe(0.9);
    expect(explanation?.reproduces).toBe(false);
  });

  it("has nothing to explain without a breakdown or without factors", () => {
    expect(explain(null, 0.5)).toBeNull();
    expect(explain({}, 0.5)).toBeNull();
  });
});
