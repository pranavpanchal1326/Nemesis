import type { components } from "@/generated/api";
import { t, type Strings, type Translated } from "@/lib/i18n/strings";

export type Investigation = components["schemas"]["Investigation"];
export type InvestigationStep = components["schemas"]["InvestigationStep"];

/** Only these items are investigated in this release. Any other reason would
 *  show "has not looked", forever, about something the agent never looks at. */
export function isInvestigated(reason: string): boolean {
  return reason === "ambiguous_dedup";
}

/** Whether the answer can still change, which is when it is worth re-reading. */
export function isUnsettled(investigation: Investigation | undefined): boolean {
  return investigation?.status === "none" || investigation?.status === "running";
}

export function groupName(clusterId: string): string {
  return clusterId.split("-")[0] ?? clusterId;
}

/** The one line a reviewer reads first. */
export function headline(investigation: Investigation, strings: Strings): Translated {
  const { status, recommendation, cluster_id: cluster } = investigation;
  if (status === "degraded") {
    return t(strings, "agent.degraded", { cause: investigation.failure_mode ?? "unknown" });
  }
  if (status !== "recommended") return t(strings, `agent.${status}`);
  if (recommendation === "different_problem" && cluster == null) {
    return t(strings, "agent.says.different_problem.alone");
  }
  return t(strings, `agent.says.${recommendation ?? "cannot_tell"}`, {
    group: cluster == null ? "" : groupName(cluster),
  });
}

/** What one check returned, one line per thing found. */
export function findings(step: InvestigationStep, strings: Strings): readonly Translated[] {
  if (step.failure_mode !== null) {
    return [t(strings, "agent.stepFailed", { cause: step.failure_mode })];
  }
  const lines: Translated[] = [];
  if (step.incidents != null) {
    if (step.incidents.length === 0) lines.push(t(strings, "agent.nothingFound"));
    for (const incident of step.incidents) {
      const where = t(strings, "agent.incident", {
        group: groupName(incident.cluster_id),
        metres: incident.distance_meters,
        hours: incident.hours_apart,
        count: incident.report_count,
      });
      lines.push(`${where}, ${t(strings, `agent.job.${incident.job}`)}` as Translated);
    }
    if (step.truncated === true) lines.push(t(strings, "agent.truncated"));
  }
  for (const place of step.places ?? []) {
    const name =
      place.cluster_id === null
        ? t(strings, "agent.place.this")
        : t(strings, "agent.place.group", { group: groupName(place.cluster_id) });
    lines.push(`${name}: ${placeFacts(place, strings).join(", ")}` as Translated);
  }
  return lines;
}

function placeFacts(
  place: components["schemas"]["PlaceReading"],
  strings: Strings,
): readonly Translated[] {
  if (place.coverage !== "measured") return [t(strings, `agent.place.${place.coverage}`)];
  const facts: Translated[] = [
    place.road_type == null
      ? t(strings, "agent.place.noRoad")
      : t(strings, "agent.place.road", {
          road: place.road_type,
          metres: place.road_distance_meters ?? "?",
        }),
  ];
  if (place.amenity != null) {
    facts.push(
      t(strings, "agent.place.amenity", {
        amenity: place.amenity,
        metres: place.amenity_distance_meters ?? "?",
      }),
    );
  }
  return facts;
}
