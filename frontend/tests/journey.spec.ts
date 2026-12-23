import { execFile } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

import { expect, test, type Browser, type BrowserContext, type Page } from "@playwright/test";

/**
 * D1's gate — one report, from a resident's phone to the public record, across
 * the hands of three people with three different roles.
 *
 *   submit → classify → cluster → score → route → assign → execute →
 *   SSIM verify → citizen confirm → public record
 *
 * **Nothing here is staged.** The models classify the photograph, the pipeline
 * raises the work order, the server compares the two pictures. The test clicks
 * what a person would click and reads what the screens then say.
 *
 * **One step is not driven through the UI, because there is no UI for it.** The
 * crew photographs the repair at `/field`, here, for real. Nothing on that screen
 * can say which job the photograph is evidence for, because it cannot list
 * anybody's jobs yet, so `scripts/field_evidence.py` makes that link over HTTP
 * with the crew member's own token. The gate's words are "entirely through the
 * UI": until that screen exists, it is met but for this.
 *
 * It needs the pipeline's workers and a city with routing rules, so it is not in
 * CI's `e2e-live` job, which boots no models. Run it with `nem journey`, which
 * provisions a city, points this front end at it, and runs this file.
 */

const ROOT = fileURLToPath(new URL("../..", import.meta.url));
const CITY = fileURLToPath(new URL("../playwright/.auth/journey.json", import.meta.url));
const media = (name: string): string =>
  fileURLToPath(new URL(`./fixtures/media/${name}`, import.meta.url));

/** The first report after a restart waits for the models to load. */
const PIPELINE_MS = 120_000;

interface Person {
  readonly identifier: string;
  readonly password: string;
  readonly role: string;
}
interface City {
  readonly slug: string;
  readonly tenant: string;
  readonly people: Readonly<Record<"head" | "crew" | "officer", Person>>;
}

async function signIn(browser: Browser, person: Person): Promise<Page> {
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.goto("/sign-in");
  await page.locator("#identifier").fill(person.identifier);
  await page.locator("#password").fill(person.password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.locator(".console"), `${person.role} could not sign in`).toBeVisible();
  return page;
}

async function openJob(page: Page): Promise<void> {
  await page.goto("/console/work");
  const cards = page.locator(".work__card-open");
  // A new city, so the one job on its board is this one.
  await expect(cards).toHaveCount(1);
  await cards.first().click();
  await expect(page.getByRole("heading", { name: /^work order /i })).toBeVisible();
}

async function link(workOrder: string, stage: "start" | "complete", report: string) {
  const python = process.env["NEMESIS_PYTHON"] ?? "python";
  const args = ["--work-order", workOrder, "--stage", stage, "--complaint", report];
  await promisify(execFile)(python, ["scripts/field_evidence.py", ...args], { cwd: ROOT });
}

test.describe("D1 — the loop, end to end, by the people who run it", () => {
  test.skip(
    process.env["NEMESIS_JOURNEY"] !== "1" || !existsSync(CITY),
    "no journey city — run `nem journey` with the whole stack up",
  );

  test("a pothole is reported, repaired, verified and confirmed", async ({ browser }) => {
    test.setTimeout(420_000);
    const city = JSON.parse(readFileSync(CITY, "utf8")) as City;
    const contexts: BrowserContext[] = [];

    // ── The resident ────────────────────────────────────────────────────────
    const phone = await browser.newContext({
      permissions: ["geolocation"],
      geolocation: { latitude: 18.5074, longitude: 73.8077 },
    });
    contexts.push(phone);
    const resident = await phone.newPage();
    let complaintId = "";

    await test.step("submit", async () => {
      await resident.goto("/report");
      await resident.setInputFiles('input[type="file"]', media("pothole.jpg"));
      await resident
        .getByRole("textbox")
        .fill("a deep pothole in the road surface outside the school gate");
      await resident.getByRole("button", { name: /^send$/i }).click();
      await expect(resident.getByRole("heading", { name: "Where", exact: true })).toBeVisible();
      const send = resident.getByRole("button", { name: /^send$/i });
      await expect(send).toBeEnabled({ timeout: 15_000 });
      await send.click();
      const follow = resident.getByRole("link", { name: /follow what happens/i });
      await expect(follow).toBeVisible({ timeout: 20_000 });
      complaintId = ((await follow.getAttribute("href")) ?? "").replace("/t/", "");
      expect(complaintId).toMatch(/^[0-9a-f-]{36}$/);
    });

    let workOrderId = "";
    await test.step("classify → cluster → score → route", async () => {
      await expect
        .poll(
          async () => {
            const response = await resident.request.get(`/api/complaints/${complaintId}`);
            const report = (await response.json()) as Record<string, unknown>;
            // Named, so a report that parked says so instead of timing out.
            expect(report["degraded_stage"] ?? null, "the pipeline parked the report").toBeNull();
            workOrderId =
              typeof report["work_order_id"] === "string" ? report["work_order_id"] : "";
            return workOrderId;
          },
          { timeout: PIPELINE_MS, intervals: [2_000] },
        )
        .not.toBe("");

      const events = await resident.request.get(`/api/complaints/${complaintId}/events`);
      const ledger = await events.text();
      for (const event of ["classification_scored", "complaint_clustered", "severity_scored"]) {
        expect(ledger, `the ledger has no ${event}`).toContain(event);
      }
    });

    // ── The department head ─────────────────────────────────────────────────
    const head = await signIn(browser, city.people.head);
    contexts.push(head.context());
    await test.step("assign", async () => {
      await openJob(head);
      await head.getByRole("button", { name: "Assign", exact: true }).first().click();
      await expect(head.locator(".work__facts")).toContainText(/contractor/i);
    });

    // ── The zone officer, and the crew ──────────────────────────────────────
    const officer = await signIn(browser, city.people.officer);
    contexts.push(officer.context());
    await test.step("execute", async () => {
      await openJob(officer);
      await officer.getByRole("button", { name: "Start work" }).click();
      await expect(officer.getByRole("button", { name: "Submit for verification" })).toBeVisible();

      // The crew photographs the finished repair. A few streets off, because
      // the field app files a photograph as a report of its own, and one from
      // the same spot could join the incident and be asked to confirm it.
      const crew = await signIn(browser, city.people.crew);
      contexts.push(crew.context());
      await crew.context().grantPermissions(["geolocation"]);
      await crew.context().setGeolocation({ latitude: 18.559, longitude: 73.8077 });
      await crew.goto("/field");
      const camera = crew.locator(".capture__input");
      await expect(camera).toBeEnabled({ timeout: 15_000 });
      await camera.setInputFiles(media("pothole-repaired.jpg"));
      const filed = crew.getByText(/^[0-9a-f]{8}-[0-9a-f-]{27}$/);
      await expect(filed).toBeVisible({ timeout: 30_000 });
      const repairId = (await filed.innerText()).trim();

      // Not through a screen: see the note at the top of this file.
      await link(workOrderId, "start", complaintId);
      await link(workOrderId, "complete", repairId);

      // Their evidence is on the job, and moving the job on is not theirs.
      await openJob(crew);
      await expect(crew.locator(".work__trail").first()).toContainText(/sha256/);
      const refused = await crew.request.post(`/api/work/orders/${workOrderId}/transitions`, {
        data: { action: "submit_for_verification" },
      });
      expect(refused.status()).toBe(403);

      await officer.getByRole("button", { name: "Submit for verification" }).click();
      await expect(officer.getByText(/moved to/i)).toBeVisible();
    });

    await test.step("SSIM verify", async () => {
      await officer.goto("/console/closure");
      await officer.locator("button.closure__item").first().click();
      await officer.getByRole("button", { name: "Run verification" }).click();
      await expect(officer.getByText("Verification passed.")).toBeVisible({ timeout: 30_000 });
    });

    // ── The resident again ──────────────────────────────────────────────────
    await test.step("citizen confirm", async () => {
      await resident.goto(`/t/${complaintId}`);
      await resident.getByRole("button", { name: "Yes, it is fixed" }).click();
      await expect(
        resident.getByText("Thank you. Your report is closed, confirmed by you."),
      ).toBeVisible();
    });

    await test.step("the department sees who closed it", async () => {
      await officer.goto("/console/closure");
      await officer.locator("button.closure__item").first().click();
      await expect(officer.locator(".closure__by")).toHaveAttribute(
        "data-closed-by",
        "citizen_confirmed",
      );
    });

    // ── Anybody ─────────────────────────────────────────────────────────────
    await test.step("public record", async () => {
      const stranger = await browser.newContext();
      contexts.push(stranger);
      const page = await stranger.newPage();
      await page.goto(`/t/${complaintId}`);
      await expect(page.locator(".track__status")).toContainText(/closed|resolved|confirmed/i);
      await expect(page.locator(".receipt__hash")).toBeVisible();
      await page.goto(`/${city.slug}`);
      await expect(page.locator(".place-index__item").first()).toBeVisible();
    });

    for (const context of contexts) await context.close();
  });
});
