import { describe, expect, it } from "vitest";

import { keyIntensity } from "../src/clay/sun.ts";
import {
  INK_LINEAR,
  INK_SET,
  PAPER_LINEAR,
  RENDER,
  WEATHER,
} from "../src/design/generated/tokens.ts";
import { planPress } from "../src/press/press-model.ts";

/**
 * ADR-0092 — the film's photograph is exposed for its own inks.
 *
 * `press-grade.test.ts` measures the grade against three sample colours. The
 * scene never rendered any of them: it rendered darker, so the grade held and
 * the city still printed solid. This starts one step earlier, at the light.
 */

type Rgb = readonly [number, number, number];

const dot = (row: Rgb, v: Rgb) => row[0] * v[0] + row[1] * v[1] + row[2] * v[2];
const times = (m: readonly [Rgb, Rgb, Rgb], v: Rgb): Rgb => [
  dot(m[0], v),
  dot(m[1], v),
  dot(m[2], v),
];

/** three.js's `acesFilmicToneMapping`, which `scene.ts` prints through. */
function aces(colour: Rgb, exposure: number): Rgb {
  const scaled = colour.map((v) => (v * exposure) / 0.6) as unknown as Rgb;
  const fitted = times(
    [
      [0.59719, 0.35458, 0.04823],
      [0.076, 0.90834, 0.01566],
      [0.0284, 0.13383, 0.83777],
    ],
    scaled,
  ).map(
    (v) => (v * (v + 0.0245786) - 0.000090537) / (v * (0.983729 * v + 0.432951) + 0.238081),
  ) as unknown as Rgb;
  return times(
    [
      [1.60475, -0.53108, -0.07367],
      [-0.10208, 1.10813, -0.00605],
      [-0.00327, -0.07276, 1.07602],
    ],
    fitted,
  ).map((v) => Math.min(1, Math.max(0, v))) as unknown as Rgb;
}

/** Coverage on the brown plate, unclamped. 1 is solid ink. */
function coverage(light: number, exposure: number): number {
  const plan = planPress({ surface: "story", quality: "full", severity: "high", seed: 1 });
  // §E7.1: the clay body is this ink.
  const body = INK_LINEAR["riso-brown"];
  const sample = aces(body.map((v) => (v * light) / Math.PI) as unknown as Rgb, exposure);
  const sheet = PAPER_LINEAR[INK_SET.story.sheet];
  const needed = sheet.map((s, c) => Math.log(s) - Math.log(Math.max(sample[c] ?? 0, 1e-4)));
  return Math.max(
    ...plan.plates.map((plate) =>
      plate.separation.reduce((sum, r, c) => sum + r * (needed[c] ?? 0) * plan.gradeGamma, 0),
    ),
  );
}

/** The light on a roof, a sunlit wall and a shaded wall at a sun altitude. */
function faces(altitudeDeg: number) {
  const up = Math.max(WEATHER.minSunUp, Math.sin((altitudeDeg * Math.PI) / 180));
  const key = Math.max(WEATHER.keyFloor, keyIntensity(altitudeDeg));
  return {
    roof: key * up + WEATHER.fillFraction,
    wall: key * Math.sqrt(1 - up * up) + WEATHER.fillFraction,
    shade: WEATHER.fillFraction,
  };
}

const HOURS = [75, 60, 30, 12, 2.5, 0, -6, -20] as const;

describe("ADR-0092 — the city is visible in the film's print", () => {
  const film = INK_SET.story.exposure;

  it.each(HOURS)("prints every face short of solid with the sun at %d°", (altitude) => {
    for (const [face, light] of Object.entries(faces(altitude))) {
      expect(coverage(light, film), face).toBeLessThan(0.85);
      expect(coverage(light, film), face).toBeGreaterThan(0.05);
    }
  });

  it.each(HOURS)("keeps a sunlit wall apart from a shaded one at %d°", (altitude) => {
    const { wall, shade } = faces(altitude);
    expect(coverage(shade, film) - coverage(wall, film)).toBeGreaterThan(0.08);
  });

  it("still prints night darker than noon", () => {
    expect(coverage(faces(-20).roof, film)).toBeGreaterThan(coverage(faces(60).roof, film) + 0.2);
  });

  it("would print solid at the renderer's default, which is the defect", () => {
    expect(coverage(faces(-20).roof, RENDER.exposure)).toBeGreaterThan(1);
    expect(coverage(faces(2.5).shade, RENDER.exposure)).toBeGreaterThan(1);
  });

  it("changes no other run", () => {
    const changed = Object.entries(INK_SET)
      .filter(([, set]) => (set.exposure as number) !== RENDER.exposure)
      .map(([name]) => name);
    expect(changed).toEqual(["story"]);
  });
});
