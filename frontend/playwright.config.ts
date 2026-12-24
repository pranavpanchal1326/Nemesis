import { defineConfig, devices } from "@playwright/test";

import { TEST_CITY } from "./tests/fixtures/city.ts";

/**
 * The browser harness — §E24.
 *
 * Some of this project's gates cannot be asserted anywhere but in a real
 * engine: "text layers are byte-identical with the press on and off"
 * (ADR-0038), "the WebGL2 backend renders the same scene as WebGPU, verified
 * by golden image" (Phase 19), "every fallback tier is exercised in CI by
 * forcing its trigger" (Phase 20). A jsdom test cannot see a pixel.
 *
 * Determinism is the whole point, so: one worker, no retries locally, animations
 * disabled at screenshot time, and a fixed viewport and device scale factor.
 * A golden image that depends on how busy the machine was is not a gate.
 */
/**
 * The specs that need a live backend and a real signed-in user (ADR-0079).
 *
 * CI runs them in the `e2e-live` job against a booted stack. The `frontend`
 * job has no backend and opts out **by name**, with
 * `NEMESIS_E2E_WITHOUT_STACK=1`. An explicit opt-out rather than an opt-in
 * on purpose: a developer who runs `npm run test:e2e` with no stack is told
 * the console specs need one, instead of seeing a green run that never ran
 * them (B-S6).
 *
 * Whole files match {@link LIVE_STACK_SPECS}. A single test that needs the
 * stack inside an otherwise stack-free spec (the console's density control, the
 * citizen loop, the published pages) is tagged {@link LIVE_STACK_TAG} instead,
 * so the file's other tests still run in the `frontend` job. `e2e-live` runs
 * both: the files by name, the tag by `--grep`. Since ADR-0079 put `/console`
 * behind a sign-in, a console test that is in neither set fails in the job with
 * no backend.
 *
 * A test that also waits on the pipeline's workers carries no tag, because
 * `e2e-live` does not boot them: it skips by name in both jobs and runs on a
 * machine with the whole stack. `tests/fixtures/stack.ts` is how any of them
 * finds out whether there is one.
 */
const LIVE_STACK_SPECS = /console(-gate|-real|-roadmap|-d1)?\.spec\.ts$/;
const LIVE_STACK_TAG = /@live\b/;
const WITHOUT_STACK = process.env["NEMESIS_E2E_WITHOUT_STACK"] === "1";

/**
 * The front end these tests start serves the tests' own city, whatever
 * `.env.local` says: that file usually names the demo, and the specs file
 * reports. `nem journey` has provisioned another city and says so itself.
 */
const SERVES =
  TEST_CITY === null || WITHOUT_STACK || process.env["NEMESIS_JOURNEY"] === "1"
    ? null
    : { NEMESIS_TENANT_ID: TEST_CITY.tenant, NEMESIS_STORY_TENANT: TEST_CITY.slug };

export default defineConfig({
  testDir: "./tests",
  testMatch: /.*\.spec\.ts/,
  testIgnore: WITHOUT_STACK ? LIVE_STACK_SPECS : [],
  ...(WITHOUT_STACK ? { grepInvert: LIVE_STACK_TAG } : {}),
  fullyParallel: false,
  workers: 1,
  retries: process.env["CI"] === undefined ? 0 : 1,
  reporter: process.env["CI"] === undefined ? "list" : [["list"], ["html", { open: "never" }]],

  use: {
    baseURL: "http://127.0.0.1:3210",
    trace: "retain-on-failure",
    deviceScaleFactor: 1,
    viewport: { width: 1280, height: 800 },
  },

  /**
   * Snapshot assertions run on Linux only — the rule `golden.spec.ts` and
   * `nem web-golden` both already state, now enforced instead of trusted.
   *
   * Both documents say baselines are captured on Linux, in the container image
   * CI runs, and *never* on the host, because "a gate that can only pass on one
   * machine is a gate somebody turns off". Nothing enforced it, so 53
   * `-chromium-win32` baselines were committed from host runs.
   *
   * Deleting them is not enough on its own. Playwright's default mode for an
   * absent baseline is `missing`, which **writes** the screenshot and fails that
   * test — so the next `npm run test:e2e` on a Windows machine would silently
   * recreate all 53, as valid PNGs that no integrity check would flag. The files
   * were a symptom; this flag is the cause.
   *
   * `ignoreSnapshots` skips only the snapshot expectations. Every other
   * assertion in those specs — axe sweeps, the press text-exemption, the
   * stamp-from-the-ledger checks — still runs on a developer's machine, which
   * is where their value is. The image comparison waits for Linux.
   */
  ignoreSnapshots: process.platform !== "linux",

  expect: {
    toHaveScreenshot: {
      // Zero tolerance. Every one of these assertions is about whether a
      // pipeline touched something it was told not to touch, and "nearly
      // identical" is not the claim §E6.2 makes.
      maxDiffPixels: 0,
      animations: "disabled",
    },
  },

  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],

  webServer: {
    command: "npm run dev -- --port 3210",
    url: "http://127.0.0.1:3210/developers",
    // One that is already running may be serving another city, and would not say.
    reuseExistingServer: process.env["CI"] === undefined && SERVES === null,
    ...(SERVES === null ? {} : { env: SERVES }),
    timeout: 180_000,
  },
});
