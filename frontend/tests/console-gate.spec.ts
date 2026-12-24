import { expect } from "@playwright/test";

import { test } from "./fixtures/origin.ts";
import { operatorCredentials, signInFresh } from "./fixtures/operator.ts";

/**
 * The gate refuses — ADR-0079 (superseding ADR-0062, which closed audit
 * finding F5).
 *
 * **Why this file exists separately from `console.spec.ts`.** Every test in
 * that file calls `signInAsOperator()` first, because it is testing the
 * console. So the entire console suite could pass against a build with the gate
 * deleted — signing in would simply be a redundant request. A gate nobody has
 * watched refuse is not a gate, which is the argument `golden.spec.ts` makes
 * about baselines in its own words: *"a baseline nobody has watched fail is a
 * screenshot, not a gate."*
 *
 * So these tests deliberately do **not** sign in. Playwright gives each test a
 * fresh browser context, so there is no cookie to clear — the absence is the
 * fixture.
 *
 * The write assertions matter more than the redirect. A screen an anonymous
 * caller cannot see is a disclosure control; a *write* an anonymous caller
 * cannot make is the thing that stops someone recording the one permitted
 * judgement on a citizen's report forever.
 */

/** Every route handler that acts as the signed-in operator. */
const PRIVILEGED_WRITES = [
  { method: "POST", path: "/api/control/taxonomy" },
  { method: "POST", path: "/api/control/tenants" },
  { method: "PUT", path: "/api/control/tenants/pune-demo/publication" },
  { method: "POST", path: "/api/policy/tuning/dedup" },
  { method: "POST", path: "/api/policy/severity/3/activate" },
  { method: "POST", path: "/api/review/queue/00000000-0000-0000-0000-000000000000/decision" },
  { method: "POST", path: "/api/field/evidence/00000000-0000-0000-0000-000000000000" },
] as const;

test.describe("without an operator session", () => {
  test("every console screen redirects to the door rather than rendering", async ({ page }) => {
    // The command screen and one roadmap screen: the gate is in the shared
    // layout, so if it holds for these two it holds for all thirteen — and
    // asserting all thirteen would be asserting the layout thirteen times.
    for (const route of ["/console", "/console/review", "/console/policy"]) {
      await page.goto(route);
      await expect(page).toHaveURL(/\/sign-in$/);
      // Not merely redirected — the console's own root must not be in the
      // document. A redirect that still streamed the shell would have leaked
      // the queue before the browser followed it.
      await expect(page.locator(".console")).toHaveCount(0);
    }
  });

  test("the door asks for a person, and says decisions carry their name", async ({ page }) => {
    await page.goto("/sign-in");

    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await expect(page.locator("#identifier")).toBeVisible();
    await expect(page.locator("#password")).toBeVisible();
    await expect(page.locator("#passphrase")).toHaveCount(0);
    // Opened directly, not from the home page, which used to be the only
    // thing that loaded this stylesheet: the fields drew with no outline.
    await expect(page.locator("#identifier")).toHaveCSS("border-top-width", "1px");
    // §E3.3: the page must state what signing in means, and under Phase 13
    // that is the opposite of ADR-0062's sentence.
    await expect(page.getByText(/recorded under your name/i)).toBeVisible();
  });

  for (const { method, path } of PRIVILEGED_WRITES) {
    test(`${method} ${path} is refused`, async ({ request }) => {
      const response = await request.fetch(path, {
        method,
        // A well-formed body, so a 401 cannot be a validation error wearing
        // the wrong status. The point is that it never reaches validation.
        data: { decision: "approve", rationale: "test", publish: true, key: "x" },
        failOnStatusCode: false,
      });

      // 401 rather than ADR-0062's 403: there is an authentication scheme
      // now, and the answer to an anonymous write is "sign in".
      expect(response.status()).toBe(401);
      const body: unknown = await response.json();
      expect(body).toMatchObject({ status: 401 });
    });
  }

  test("a wrong password is refused, and the right one is accepted", async ({ page }) => {
    const { identifier } = operatorCredentials();
    const refused = await page.request.post("/api/session", {
      data: { identifier, password: "not the password" },
      failOnStatusCode: false,
    });
    expect(refused.status()).toBe(401);

    // Still refused afterwards — a failed attempt must not leave a session.
    await page.goto("/console");
    await expect(page).toHaveURL(/\/sign-in$/);

    await signInFresh(page);
    await page.goto("/console");
    await expect(page.locator(".console")).toBeVisible();
  });

  test("the form signs in without JavaScript's help, and names the person", async ({ page }) => {
    const { identifier, password } = operatorCredentials();
    await page.goto("/sign-in");
    await page.locator("#identifier").fill(identifier);
    await page.locator("#password").fill(password);
    await page.getByRole("button", { name: /sign in/i }).click();

    // An account issued a temporary password (`nem console-operator` issues
    // one) lands on the change-password screen rather than the command view.
    // Either way the form has signed in, and the shell names the person.
    await expect(page).toHaveURL(/\/console(\/account\?must=1)?$/);
    await expect(page.locator(".console__operator-name")).toBeVisible();
  });

  test("a sign-in posted from another origin is refused — login CSRF", async ({ request }) => {
    const response = await request.post("/api/session", {
      data: operatorCredentials(),
      headers: { Origin: "https://evil.example" },
      failOnStatusCode: false,
    });
    expect(response.status()).toBe(403);
    expect(response.headers()["set-cookie"]).toBeUndefined();
  });

  test("signing out closes the console again", async ({ page }) => {
    await signInFresh(page);
    await page.goto("/console");
    await expect(page.locator(".console")).toBeVisible();

    await page.getByRole("button", { name: /sign out/i }).click();
    await expect(page).toHaveURL(/\/sign-in\?signedOut=1$/);

    await page.goto("/console");
    await expect(page).toHaveURL(/\/sign-in$/);
  });
});
