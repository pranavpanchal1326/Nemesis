import type { components } from "@/generated/api";

/**
 * §13.1's explainability payload, explained — FE-6.
 *
 * Phase 12 stores, beside every score, the inputs and every adjustment that
 * produced it, so a citizen holding the payload can do the arithmetic and get
 * the number they were shown. The formula, from `schemas.SeverityBreakdown`:
 *
 *     score = max( Σ(component × weight) × multiplier_applied, floor_applied )
 *             × density_multiplier
 *
 * This module performs that arithmetic and reports each step, so the panel can
 * print the working rather than a table of factors whose sum does not match
 * the badge above it — the exact gap the extra fields exist to close.
 */

export type SeverityBreakdown = components["schemas"]["SeverityBreakdown"];

export interface FactorRow {
  readonly factor: string;
  readonly measured: number;
  readonly weight: number;
  readonly contribution: number;
  /** Nothing could measure this factor; it took the rubric's default. */
  readonly defaulted: boolean;
}

export interface Explanation {
  readonly rows: readonly FactorRow[];
  /** Σ(component × weight). */
  readonly weightedSum: number;
  /** Present only when it changed something (≠ 1). */
  readonly multiplier: number | null;
  /** Present only when it was the larger term and so decided the score. */
  readonly floor: number | null;
  /** Present only when it changed something (≠ 1). */
  readonly density: number | null;
  /** The formula's result, from the breakdown alone. */
  readonly computed: number;
  /** The score this explanation is for: the breakdown's own, else the caller's. */
  readonly score: number | null;
  /** Whether `computed` matches `score` to the precision it is displayed at. */
  readonly reproduces: boolean | null;
  /** `initial` or `cluster_density` — §12.5's rule, named. */
  readonly reason: string | null;
}

/** Displayed to two places, so agreement is judged at half the last digit. */
const TOLERANCE = 0.005;

export function explain(
  breakdown: SeverityBreakdown | null | undefined,
  score: number | null | undefined,
): Explanation | null {
  if (breakdown === null || breakdown === undefined) return null;

  const measured = breakdown.components ?? {};
  const weights = breakdown.weights ?? {};
  const missing = new Set(breakdown.missing_components ?? []);

  const factors = new Set([...Object.keys(measured), ...Object.keys(weights)]);
  const rows = [...factors]
    .map((factor) => {
      const value = measured[factor] ?? 0;
      const weight = weights[factor] ?? 0;
      return {
        factor,
        measured: value,
        weight,
        contribution: value * weight,
        defaulted: missing.has(factor),
      };
    })
    .sort((a, b) => b.contribution - a.contribution || a.factor.localeCompare(b.factor));

  if (rows.length === 0) return null;

  const weightedSum = rows.reduce((total, row) => total + row.contribution, 0);
  const multiplier = breakdown.multiplier_applied ?? 1;
  const floor = breakdown.floor_applied ?? 0;
  const density = breakdown.density_multiplier ?? 1;

  const scaled = weightedSum * multiplier;
  const floorDecided = floor > scaled;
  const computed = Math.max(scaled, floor) * density;

  const target = breakdown.score ?? score ?? null;

  return {
    rows,
    weightedSum,
    multiplier: multiplier === 1 ? null : multiplier,
    floor: floorDecided ? floor : null,
    density: density === 1 ? null : density,
    computed,
    score: target,
    reproduces: target === null ? null : Math.abs(computed - target) < TOLERANCE,
    reason: breakdown.reason ?? null,
  };
}
