import { test, type Page } from "@playwright/test";

import { CITY, TEST_CITY } from "./city.ts";

/**
 * Is there anything behind this front end? Asked here, once.
 *
 * **Why this file exists.** Ten specs carried their own copy of that question,
 * and most of them asked something that does not know the answer:
 *
 * - `/api/realtime` answers from configuration. With no tenant it says
 *   `{"available": false}` under a `200`, and with one it says `true` whether
 *   or not anything is listening.
 * - A public page says *"Published by …"* for a city that publishes nothing,
 *   because the sentence belongs to the shell.
 * - The film's reel is in the server's HTML for everybody (§E13 Tier D), so
 *   looking for it in the DOM raced the frame that takes it out again.
 *
 * So in CI's `frontend` job, which has no backend, the guards said *up*, and
 * two dozen tests filed reports against nothing until they timed out. Every one
 * of those specs promised to skip loudly when the stack is down. This is what
 * makes the promise true.
 *
 * Each probe asks for the thing the test is about to depend on, and reads it
 * off the server's answer rather than off a page that is still hydrating.
 */

/**
 * Sends a test to CI's `e2e-live` job, and out of the one with no backend
 * (`playwright.config.ts`).
 *
 * For a test that needs the API and a seeded city and nothing more. One that
 * waits on the pipeline's workers must not carry it: that job boots none.
 */
export const LIVE = { tag: "@live" } as const;

/**
 * Probes that have answered yes.
 *
 * Only a yes is kept. A stack that is up stays up for the run, so asking before
 * every test would spend forty requests learning one fact; a stack that is down
 * costs nothing to ask again, and somebody may be starting it.
 */
const answered = new Set<string>();

/**
 * Nothing is caught here, deliberately. With the backend down the BFF still
 * answers — a `502`, or a page saying the city publishes nothing — so a request
 * that *throws* means the front end itself is not answering, and a suite that
 * skipped on that would go green on a broken build.
 */
async function ask(
  page: Page,
  path: string,
  proves: (body: string) => boolean = () => true,
): Promise<boolean> {
  if (answered.has(path)) return true;
  const response = await page.request.get(path);
  const yes = response.ok() && proves(await response.text());
  if (yes) answered.add(path);
  return yes;
}

/**
 * Skip, unless this run was promised a stack.
 *
 * CI's `e2e-live` job sets `NEMESIS_E2E_REQUIRE_STACK=1` after booting one, and
 * there a missing backend is a broken job rather than a reason to skip:
 * otherwise the job could go green having run nothing (B-S6).
 */
function skipUnless(up: boolean, why: string): void {
  if (up) return;
  if (process.env["NEMESIS_E2E_REQUIRE_STACK"] === "1") {
    throw new Error(`NEMESIS_E2E_REQUIRE_STACK=1, but ${why}`);
  }
  test.skip(true, why);
}

/**
 * The API answers, for the tenant this deployment serves.
 *
 * Resolving a coordinate is the cheapest read that crosses the whole path — the
 * BFF, the tenant header, the API, PostGIS — and nothing along it can answer
 * from configuration. The coordinate is Kothrud, where the live specs file from.
 */
export async function needsBackend(
  page: Page,
  why = "the backend is not answering — run `nem up`, then `nem e2e-city`",
): Promise<void> {
  // Before asking anybody: a front end started without the tests' own city serves
  // whatever `.env.local` names, and these specs would file their reports there.
  skipUnless(TEST_CITY !== null, "there is no city for the tests — run `nem e2e-city`");
  skipUnless(await ask(page, "/api/places/resolve?latitude=18.5074&longitude=73.8077"), why);
}

/** {@link CITY} publishes places: its index links to at least one of them. */
export async function needsPublishedCity(page: Page): Promise<void> {
  skipUnless(
    await ask(page, `/${CITY}`, (html) => html.includes("place-index__item")),
    `${CITY} publishes nothing here — run \`nem up\`, then \`nem e2e-city\``,
  );
}

/**
 * There is a city to film.
 *
 * `<Walk>` renders its stage only when the server found a published centroid to
 * put a camera over, so the stage being in the HTML is the answer. A browser
 * that then cannot run the film is a different question, and not a reason to
 * skip.
 */
export async function needsFilm(page: Page): Promise<void> {
  skipUnless(
    await ask(page, `/developers/proof/story?tenant=${CITY}&t=0`, (html) =>
      html.includes('class="walk__stage"'),
    ),
    "there is no published city to film — run `nem up`, then `nem e2e-city`",
  );
}

/**
 * Take the transport's own notice out of a picture.
 *
 * Whether a hub is configured is a fact about the deployment, not about the
 * screen. `<DegradedBanner>` sits above the surface and takes its height from
 * it, so one design came out 680 px tall on a machine with a tenant and 610 in
 * the job without one, and its baseline could only ever match the first. The
 * notice has a golden of its own, in the contract matrix.
 */
export async function hideTransportNotice(page: Page): Promise<void> {
  await page.addStyleTag({ content: ".degraded-banner { display: none; }" });
}
