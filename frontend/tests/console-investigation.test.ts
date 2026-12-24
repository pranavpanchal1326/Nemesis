import { describe, expect, it } from "vitest";

import {
  findings,
  headline,
  isInvestigated,
  isUnsettled,
  type Investigation,
  type InvestigationStep,
} from "../src/console/review/investigation";
import consoleBundle from "../src/i18n/base/console.json" with { type: "json" };
import openapi from "../../backend/nemesis/api/openapi.json" with { type: "json" };
import type { Strings } from "../src/lib/i18n/strings";

const strings: Strings = {
  locale: "en",
  namespace: "console",
  bundle: consoleBundle,
  missing: new Set<string>(),
};

const GROUP = "1f3c4175-6c49-4b78-9d7a-c26ce95d21ca";

function found(changes: Partial<Investigation>): Investigation {
  return { status: "recommended", ...changes };
}

function step(changes: Partial<InvestigationStep>): InvestigationStep {
  return {
    step: 1,
    action: "location_history",
    tool: "location_history",
    options: ["location_history"],
    chosen_by: "rule",
    failure_mode: null,
    duration_ms: 5,
    ...changes,
  };
}

describe("the investigation panel says what happened in words", () => {
  it("names the group it compared", () => {
    const line = headline(found({ recommendation: "same_problem", cluster_id: GROUP }), strings);
    expect(line).toBe("Suggests: the same problem as group 1f3c4175");
  });

  it("never shows a suggestion when the run failed", () => {
    const line = headline(found({ status: "degraded", failure_mode: "connect_timeout" }), strings);
    expect(line).toContain("no suggestion");
    expect(line).toContain("connect_timeout");
  });

  it("tells unmeasured map data from nothing being there", () => {
    const place = { road_type: null, road_distance_meters: null, amenity: null };
    const lines = findings(
      step({
        places: [
          { ...place, cluster_id: null, coverage: "not_fetched" },
          { ...place, cluster_id: GROUP, coverage: "measured" },
        ] as NonNullable<InvestigationStep["places"]>,
      }),
      strings,
    );
    expect(lines).toEqual([
      "This report: map data not fetched yet",
      "Group 1f3c4175: no road close by",
    ]);
  });

  it("re-reads only while the answer can still change", () => {
    expect(isUnsettled(found({ status: "running" }))).toBe(true);
    expect(isUnsettled(found({ status: "recommended" }))).toBe(false);
    expect(isInvestigated("safety_trigger")).toBe(false);
  });

  it("has a sentence for every state the contract can send", () => {
    const states = openapi.components.schemas.Investigation.properties.status.enum;
    expect(states.length).toBeGreaterThan(3);
    for (const status of states) headline(found({ status: status as never }), strings);
    for (const recommendation of ["same_problem", "different_problem", "cannot_tell"]) {
      headline(found({ recommendation, cluster_id: GROUP }), strings);
    }
    expect([...strings.missing]).toEqual([]);
  });
});
