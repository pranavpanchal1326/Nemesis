# 0092 — The film's photograph is exposed for its own inks

- **Status:** Accepted
- **Date:** 2026-12-24
- **Owner:** DESIGN · PROD
- **Blueprint:** §E6.1, §E7.1, §E9.2, §E16; ADR-0061
- **Taken at:** after D1, on a report that the landing's city still could not be seen

## Context

ADR-0061 graded the story run at 0.72 so that the clay would print short of
solid. The landing still printed as flat brown.

The grade was measured against three sample colours, `#B98A78`, `#925F52` and
`#6B4238`. The scene does not render them. The clay's albedo is the brown ink,
and the light on it at noon is about half of what would return that ink's own
tone, so at the renderer's 1.35 the photograph is darker than the samples at
every hour. Coverage on the brown plate, calculated from the scene's lights:

| Sun | Roof | Sunlit wall | Shaded wall |
|---|---|---|---|
| 60°, exposure 1.35 | 0.93 | 1.10 | 1.47 |
| 2.5°, exposure 1.35 | 1.43 | 1.11 | 1.47 |
| night, exposure 1.35 | 1.46 | 1.35 | 1.47 |
| 60°, exposure 6 | 0.27 | 0.39 | 0.72 |
| 2.5°, exposure 6 | 0.68 | 0.40 | 0.72 |
| night, exposure 6 | 0.71 | 0.61 | 0.72 |

Anything at 1 or over is solid ink.

There was a second fault. When the quality ladder moved, `applyPlan()` rebuilt
the press on the bare lens instead of the tone-mapped photograph, so a slow
device lost the exposure altogether.

## Decision

**An ink set may state the exposure its photograph is taken at, and the story run
states 6.** Every other run keeps `render.exposure`, so the console and the
public maps print as they did. A rebuilt press reads the same photograph as the
first one.

ADR-0061's grade stands. The exposure places the tones and the grade sets how far
apart they print.

## Consequences

- The city's streets and buildings are visible at noon, at dusk and at night, and
  night is still the darkest print.
- `tests/story-exposure.test.ts` starts from the light rather than from a sample
  colour, at eight sun altitudes, and fails at the old exposure.
- The nine act goldens change and have to be recorded again.

## Rejected

- **Raising `render.exposure` for every run.** The other runs have a black plate
  or a different subject, and none of them was wrong.
- **An exposure that follows the sun.** It would print noon and midnight alike,
  and §E7's light is the city's real local time.
