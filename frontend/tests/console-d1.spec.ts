import AxeBuilder from "@axe-core/playwright";
import { expect, type Page } from "@playwright/test";

import { test } from "./fixtures/origin.ts";
import { signInAsOperator } from "./fixtures/operator.ts";

/**
 * D1's gate — the screens that became REAL when Phases 13–15 shipped: the work
 * board, the closure console, the roles screen and the account screen.
 *
 * Against the live stack, for the reason `console-real.spec.ts` gives: every
 * claim here is about what a screen does with the backend's answer. Each test
 * skips loudly when there is no backend and fails when the run was promised
 * one (`NEMESIS_E2E_REQUIRE_STACK=1`), so the job cannot go green having run
 * nothing.
 *
 * **What is asserted is what F7 asserted of the fixtures, now of the real
 * thing.** The closure rule is legible before it is hit and met-ness is a
 * mark, not a colour; the concentration report blocks nothing; nothing on a
 * REAL screen says its values are invented. Data-dependent checks look at
 * whatever the city has, and say so when it has none, rather than creating
 * work orders this spec would then have to clean up.
 *
 * The password test never sends a wrong password upstream. A spec that did
 * would count toward the e2e user's own lockout, and the next run would fail
 * for a reason that has nothing to do with the screen.
 */

async function stackIsUp(page: Page): Promise<boolean> {
  try {
    return (await page.request.get("/api/realtime")).ok();
  } catch {
    return false;
  }
}

async function open(page: Page, href: string): Promise<void> {
  if (!(await stackIsUp(page))) {
    if (process.env["NEMESIS_E2E_REQUIRE_STACK"] === "1") {
      throw new Error("NEMESIS_E2E_REQUIRE_STACK=1, but the backend is not reachable.");
    }
    test.skip(true, "the backend is not reachable — run `nem up`");
  }
  await signInAsOperator(page);
  await page.goto(href);
  await expect(page.locator(".console")).toBeVisible();
}

const D1_SCREENS = ["/console/work", "/console/closure", "/console/roles", "/console/account"];

test.describe("D1 — a REAL screen draws no fixture", () => {
  for (const href of D1_SCREENS) {
    test(`${href} carries no roadmap chip and no fixture notice`, async ({ page }) => {
      await open(page, href);
      await expect(page.locator(".console__heading .not-wired")).toHaveCount(0);
      await expect(page.locator(".fixture")).toHaveCount(0);
      await expect(page.locator(".fixture__gap")).toHaveCount(0);
    });
  }

  test("every D1 screen is axe-clean", async ({ page }) => {
    for (const href of D1_SCREENS) {
      await open(page, href);
      const results = await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
        .analyze();
      const summary = results.violations.map(
        (violation) => `${href} — ${violation.id} (${String(violation.nodes.length)})`,
      );
      expect(summary, summary.join("\n")).toEqual([]);
    }
  });
});

test.describe("§E19.3 — the work board", () => {
  test("draws six columns whatever the city holds, and counts what it shows", async ({ page }) => {
    await open(page, "/console/work");
    await expect(page.locator(".work__column")).toHaveCount(6);
    await expect(page.locator(".work__count")).toContainText(/showing \d+ of \d+/i);
  });

  test("states the concentration report without blocking anything", async ({ page }) => {
    await open(page, "/console/work");
    const sheet = page.locator('[data-flag="concentration"]');
    await expect(sheet).toBeVisible();
    // A warning, a clear, or the sentence that it could not be read — never
    // a disabled control. The board's own controls stay usable beside it.
    await expect(sheet).toContainText(/%|could not be read|threshold/i);
    await expect(page.getByRole("combobox", { name: /order/i })).toBeEnabled();
  });

  test("a filter is a URL, so a view survives a reload", async ({ page }) => {
    await open(page, "/console/work");
    await page.getByRole("checkbox", { name: /overdue only/i }).check();
    await expect(page).toHaveURL(/overdue_only=true/);
    await page.reload();
    await expect(page.getByRole("checkbox", { name: /overdue only/i })).toBeChecked();
  });
});

test.describe("§E19.4 — the closure console", () => {
  test("names three lanes, and the rule is the server's", async ({ page }) => {
    await open(page, "/console/closure");
    await expect(page.locator(".closure__lane")).toHaveCount(3);
    await expect(page.getByText(/backend enforces closure/i).first()).toBeVisible();
  });

  test("met and unmet are marks, not colours", async ({ page }) => {
    await open(page, "/console/closure");
    const first = page.locator("button.closure__item").first();
    test.skip((await first.count()) === 0, "this city has no work awaiting or past closure");
    await first.click();

    const conditions = page.locator(".closure__condition");
    await expect(conditions).toHaveCount(4);
    // Survives grayscale and paper: the state is carried by the data attribute
    // and a glyph, never by ink alone.
    for (const condition of await conditions.all()) {
      await expect(condition).toHaveAttribute("data-met", /^(true|false)$/);
    }
    const marks = await page.locator(".closure__condition-mark").allInnerTexts();
    const states = await conditions.evaluateAll((nodes) =>
      nodes.map((node) => node.getAttribute("data-met")),
    );
    if (new Set(states).size > 1) {
      expect(new Set(marks.map((mark) => mark.trim())).size).toBeGreaterThan(1);
    }
    // Who closed it is always stated, including "not closed".
    await expect(page.locator(".closure__by")).toBeVisible();
  });
});

test.describe("§E19.0 — users, roles and grants", () => {
  test("every table is present or says why it is not", async ({ page }) => {
    await open(page, "/console/roles");
    for (const heading of [/^users$/i, /^roles$/i, /^grants$/i, /support sessions/i]) {
      const section = page.locator("section").filter({
        has: page.getByRole("heading", { name: heading }),
      });
      await expect(section.first()).toBeVisible();
      await expect(
        section.first().locator("table, .work__empty, .work__refused").first(),
      ).toBeVisible();
    }
  });

  test("a revocation asks for a reason before it is sent", async ({ page }) => {
    await open(page, "/console/roles");
    const revoke = page.getByRole("button", { name: /^revoke /i }).first();
    test.skip((await revoke.count()) === 0, "no live grant this session may revoke");
    await revoke.click();
    const confirm = page.getByRole("button", { name: /revoke now/i });
    await expect(confirm).toBeDisabled();
    await page.getByRole("button", { name: /^cancel$/i }).click();
    await expect(confirm).toHaveCount(0);
  });
});

test.describe("ADR-0079 — changing a password", () => {
  test("a mismatch is caught before anything is sent", async ({ page }) => {
    await open(page, "/console/account");
    let sent = false;
    page.on("request", (request) => {
      if (request.url().endsWith("/api/session/password")) sent = true;
    });
    await page.getByLabel("Current password").fill("irrelevant-current");
    await page.getByLabel("New password", { exact: true }).fill("first-new-password");
    await page.getByLabel(/new password, again/i).fill("second-new-password");
    await page.getByRole("button", { name: /change password/i }).click();
    await expect(page.getByText(/do not match/i)).toBeVisible();
    expect(sent).toBe(false);
    // Nothing went anywhere, so what was typed stays to be corrected.
    await expect(page.getByLabel("Current password")).toHaveValue("irrelevant-current");
  });

  test("the BFF refuses a new password equal to the current one, upstream untouched", async ({
    page,
  }) => {
    await open(page, "/console/account");
    const response = await page.request.post("/api/session/password", {
      data: { current_password: "same-password-1", new_password: "same-password-1" },
      headers: { Origin: new URL(page.url()).origin },
    });
    expect(response.status()).toBe(422);
    expect(JSON.stringify(await response.json())).toMatch(/same as the current/i);
  });

  test("the temporary-password banner follows the sign-in's flag", async ({ page }) => {
    await open(page, "/console/account?must=1");
    await expect(page.getByText(/your password is temporary/i)).toBeVisible();
    await page.goto("/console/account");
    await expect(page.getByText(/your password is temporary/i)).toHaveCount(0);
  });
});
