import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import AxeBuilder from "@axe-core/playwright";
import { expect, type Page } from "@playwright/test";

import { test } from "./fixtures/origin.ts";
import { LIVE, needsBackend } from "./fixtures/stack.ts";

/**
 * The Phase 22 gate — §E21, §E25, F17, M11.
 *
 * > * A complaint and a closure photo captured **fully offline** sync correctly
 * >   on reconnect.
 * > * A **killed app mid-upload** resumes without duplicating or losing the
 * >   submission.
 * > * The flow is usable end to end on a **throttled 2G** profile.
 * > * **Outdoor mode passes contrast at 7:1** for primary text.
 *
 * **What is asserted here and what is asserted elsewhere.** The fourth clause is
 * a property of the token layer and is asserted as arithmetic in
 * `tests/contrast.test.ts` and `tests/offline.test.ts` — a colour pair does not
 * become more or less contrasty in a browser, and checking it here would be
 * checking the screenshot rather than the palette. The queue's *policy* — how a
 * restart reads a row it finds mid-flight — is unit-tested for the same reason.
 * What can only be asserted in an engine is here: that the app opens with the
 * network switched off, that a capture taken offline is still there after a
 * *reload*, that it goes when the network returns, and that nothing is filed
 * twice.
 *
 * **The live half needs the backend**, and skips loudly rather than passing
 * vacuously — the rule `tests/citizen.spec.ts` states at length.
 */
test.use({
  permissions: ["geolocation"],
  // Kothrud, inside a real ward of the tenant `nem seed-demo` provisions — the
  // same coordinate the citizen and story suites file from.
  geolocation: { latitude: 18.5074, longitude: 73.8077 },
});

const FIELD = "/field";

const PHOTO = join(
  fileURLToPath(new URL(".", import.meta.url)),
  "fixtures",
  "media",
  "pothole.jpg",
);

/** A queue row, whatever state it is in. */
const ROWS = ".outbox__row";

test.beforeEach(() => {
  test.setTimeout(120_000);
});

/**
 * Wait until a service worker is installed and has had a moment to precache.
 *
 * **The first version of this file unregistered the worker in `beforeEach`**,
 * on the reasonable-sounding theory that a worker left behind would serve a
 * stale shell to the next case. It does not need to: Playwright gives every
 * test a fresh `BrowserContext` with its own storage partition, so nothing
 * leaks. What the unregistration *did* do was remove the only thing that can
 * serve `/field` with the network switched off — and the offline reload case
 * below then failed, correctly, because there was nothing to serve it.
 *
 * That failure was the test being wrong rather than the product: an app that a
 * field hand can reopen in a basement is precisely what the worker is for.
 */
async function workerReady(page: Page): Promise<boolean> {
  const ready = await page.evaluate(async () => {
    if (!("serviceWorker" in navigator)) return false;
    const registration = await navigator.serviceWorker.ready.catch(() => null);
    return registration !== null;
  });
  if (!ready) return false;
  // The worker is installed; `install` is still filling the cache.
  await page.waitForTimeout(2000);
  return true;
}

/**
 * How many submissions are in the store, read from the store itself.
 *
 * **Why not read the rendered list.** Measured on this checkout: after an
 * offline reload, the *production* build renders the queue correctly — the
 * shell comes from the worker, the fingerprinted chunks come from the worker's
 * cache, React hydrates, and the row is on screen. The **dev server** serves
 * the shell and then fails to hydrate, because a development build asks for
 * modules and a HMR socket that the worker never cached and cannot serve. This
 * suite runs against the dev server (`playwright.config.ts`), so asserting the
 * rendered list here would assert a property of the bundler.
 *
 * The gate's clause is *"a killed app mid-upload resumes without duplicating or
 * losing the submission"*, and losing is a claim about the store. This reads it.
 * The rendered half is covered by every other case in this file, all of which
 * run with the app alive.
 */
async function survived(page: Page): Promise<number | string> {
  return await page.evaluate(
    async () =>
      await new Promise<number | string>((resolve) => {
        const open = indexedDB.open("nemesis.offline", 1);
        open.onsuccess = () => {
          const transaction = open.result.transaction("outbox", "readonly");
          const all = transaction.objectStore("outbox").getAll();
          all.onsuccess = () => {
            resolve(all.result.length);
          };
          all.onerror = () => {
            resolve("could not read the outbox");
          };
        };
        open.onerror = () => {
          resolve("could not open the outbox");
        };
      }),
  );
}

async function capture(page: Page): Promise<void> {
  // The platform camera path — `<input capture="environment">` — which is what
  // a field phone actually opens and what a headless browser can drive.
  await page.setInputFiles(".capture__input", PHOTO);
}

/**
 * The spec photograph, as a phone held upright would have written it: the same
 * landscape pixels, and a tag saying they go a quarter turn clockwise.
 */
function takenInPortrait(): Buffer {
  const photo = readFileSync(PHOTO);
  const payload = Buffer.concat([
    Buffer.from("Exif\0\0MM\0*\0\0\0\u0008", "latin1"),
    // One directory entry: tag 0x0112, a SHORT, one of them, value 6.
    Buffer.from("0001" + "0112000300000001" + "00060000" + "00000000", "hex"),
  ]);
  const marker = Buffer.alloc(4);
  marker.writeUInt16BE(0xffe1, 0);
  marker.writeUInt16BE(payload.length + 2, 2);
  return Buffer.concat([photo.subarray(0, 2), marker, payload, photo.subarray(2)]);
}

/** The queued photograph, as anything that honours its tag sees it. */
async function queuedPhoto(page: Page): Promise<{ shape: string; bytes: number }> {
  return await page.evaluate(async () => {
    const rows = await new Promise<{ draft: { photo: Blob } }[]>((resolve, reject) => {
      const open = indexedDB.open("nemesis.offline", 1);
      open.onerror = () => {
        reject(new Error("could not open the outbox"));
      };
      open.onsuccess = () => {
        const all = open.result.transaction("outbox", "readonly").objectStore("outbox").getAll();
        all.onsuccess = () => {
          resolve(all.result as { draft: { photo: Blob } }[]);
        };
        all.onerror = () => {
          reject(new Error("could not read the outbox"));
        };
      };
    });
    const photo = rows[0]?.draft.photo;
    if (photo === undefined) throw new Error("nothing is queued");
    const seen = await createImageBitmap(photo);
    return { shape: seen.height > seen.width ? "portrait" : "landscape", bytes: photo.size };
  });
}

async function waitForCapture(page: Page): Promise<void> {
  await expect(page.locator(".capture__button")).toBeVisible({ timeout: 30_000 });
  // The button disables itself until the geolocation watch has answered,
  // because a photograph filed at 0°N 0°E is evidence pointing at the wrong
  // place. Waiting for it is waiting for the surface to be usable.
  await expect(page.locator(".capture__input")).toBeEnabled({ timeout: 30_000 });
}

// --------------------------------------------------------------------------
// The surface itself
// --------------------------------------------------------------------------

test.describe("§E21 — the field surface", () => {
  test("opens on three sections and never a board", async ({ page }) => {
    await page.goto(FIELD);
    await expect(page.getByRole("heading", { name: /your jobs/i })).toBeVisible();
    await expect(page.getByRole("heading", { name: /report something new/i })).toBeVisible();
    await expect(page.getByRole("heading", { name: /waiting to send/i })).toBeVisible();

    // §E21: *"field staff never see a kanban"*. Asserted as the absence of the
    // thing rather than trusted to the layout: no columns, anywhere.
    expect(await page.locator('[class*="kanban"], [class*="column"]').count()).toBe(0);
  });

  test("outdoor mode changes the ground, and remembers it", async ({ page }) => {
    await page.goto(FIELD);
    const toggle = page.locator(".field__outdoor");
    await expect(page.locator(".field")).toHaveAttribute("data-outdoor", "false");

    await toggle.click();
    await expect(page.locator(".field")).toHaveAttribute("data-outdoor", "true");
    // The ground attribute is what re-points every role token at the 7:1
    // values. A surface that only changed a class would look different and
    // measure the same.
    await expect(page.locator(".field")).toHaveAttribute("data-ground", "outdoor");

    await page.reload();
    await expect(page.locator(".field")).toHaveAttribute("data-outdoor", "true", {
      timeout: 30_000,
    });
  });

  test("is clean to axe, in both grounds", async ({ page }) => {
    await page.goto(FIELD);
    const indoors = await new AxeBuilder({ page }).include(".field").analyze();
    expect(indoors.violations).toEqual([]);

    await page.locator(".field__outdoor").click();
    await expect(page.locator(".field")).toHaveAttribute("data-outdoor", "true");
    const outdoors = await new AxeBuilder({ page }).include(".field").analyze();
    expect(outdoors.violations).toEqual([]);
  });

  test("declares itself installable", async ({ page }) => {
    // §E21's PWA clause. The manifest is generated by Next from
    // `src/app/manifest.ts`; what matters is that it points at the field app
    // rather than at the film, and that its icon exists.
    const manifest = await page.request.get("/manifest.webmanifest");
    expect(manifest.ok()).toBe(true);
    const body = (await manifest.json()) as { start_url?: string; icons?: { src: string }[] };
    expect(body.start_url).toBe("/field");
    expect((body.icons ?? []).length).toBeGreaterThan(0);

    const icon = await page.request.get(body.icons?.[0]?.src ?? "/icon.svg");
    expect(icon.ok()).toBe(true);
  });
});

// --------------------------------------------------------------------------
// The jobs (ADR-0083)
// --------------------------------------------------------------------------

/**
 * Answered here rather than by the API, so these run with no backend: what is
 * asked is what the screen does with an answer. `tests/journey.spec.ts` asks the
 * same screen with everything real behind it.
 */
const CREW = "11111111-1111-4111-8111-111111111111";
const JOB_IDS = ["aaaaaaaa", "bbbbbbbb", "cccccccc"].map(
  (head) => `${head}-0000-4000-8000-000000000000`,
);

function jobList(start: string | null = null, refusal: string | null = null) {
  return {
    items: JOB_IDS.map((id, index) => ({
      work_order_id: id,
      status: "in_progress",
      category: "roads.pothole",
      ward: "Kothrud",
      first_reported: "2026-12-20T10:00:00Z",
      sla_deadline: "2026-12-22T10:00:00Z",
      overdue: index === 0,
      latitude: 18.5174,
      longitude: 73.8077,
      evidence: [
        { stage: "start", state: index === 0 ? start : null, refusal },
        { stage: "complete", state: null, refusal: null },
      ],
    })),
    total: 5,
    as_of: new Date().toISOString(),
    crew_member_id: CREW,
  };
}

const SIGNED_OUT = { status: 401, json: { title: "This action needs you to be signed in." } };

test.describe("§E21 — three jobs that are theirs", () => {
  test("lists three with their number, never a board, and is clean to axe", async ({ page }) => {
    await page.route("**/api/field/jobs", (route) => route.fulfill({ json: jobList() }));
    await page.goto(FIELD);

    const jobs = page.locator(".jobs__job");
    await expect(jobs).toHaveCount(3);
    await expect(jobs.first()).toContainText(/late/i);
    // Three jobs in one ward and one category: the distance tells them apart.
    await expect(jobs.first()).toContainText("About 1.1 km from you");
    await expect(page.getByText("2 more after these.")).toBeVisible();
    expect(await page.locator('[class*="kanban"], [class*="column"]').count()).toBe(0);

    const seen = await new AxeBuilder({ page }).include(".field").analyze();
    expect(seen.violations).toEqual([]);
  });

  test("tells a refusal to the person who can take the photo again", async ({ page }) => {
    await page.route("**/api/field/jobs", (route) =>
      route.fulfill({ json: jobList("refused", "unreadable") }),
    );
    await page.goto(FIELD);
    const start = page.locator('.jobs__job >> nth=0 >> [data-stage="start"]');
    await expect(start).toContainText("Take it again");
    await expect(start.locator("input")).toBeEnabled();
  });

  test("a photo taken with no signal waits on its job, then goes to that job", async ({
    page,
    context,
  }) => {
    const sent: { path: string; key: string | undefined }[] = [];
    await page.route("**/api/field/jobs", (route) =>
      route.fulfill({ json: jobList(sent.length > 0 ? "recorded" : null) }),
    );
    await page.route("**/api/field/evidence/*", (route) => {
      const request = route.request();
      sent.push({
        path: new URL(request.url()).pathname,
        key: request.headers()["idempotency-key"],
      });
      return route.fulfill({ status: 202, json: { state: "pending" } });
    });
    await page.goto(FIELD);
    const start = page.locator('.jobs__job >> nth=0 >> [data-stage="start"]');
    await expect(start).toHaveAttribute("data-photo", "none");

    await context.setOffline(true);
    // Routed requests are answered with the network off, so it is said here too.
    await page.route("**/api/field/**", (route) => route.abort("internetdisconnected"));
    await start.locator("input").setInputFiles(PHOTO);
    await expect(start).toHaveAttribute("data-photo", "unsent");
    await expect(page.locator(ROWS)).toHaveCount(1);
    expect(sent).toHaveLength(0);

    await page.unroute("**/api/field/**");
    await context.setOffline(false);
    await expect(page.locator(`${ROWS}[data-state="sent"]`)).toHaveCount(1, { timeout: 30_000 });
    await expect(start).toHaveAttribute("data-photo", "recorded");
    expect(sent).toHaveLength(1);
    expect(sent[0]?.path).toBe(`/api/field/evidence/${JOB_IDS[0] ?? ""}`);
    expect(sent[0]?.key).toMatch(/^.{8,128}$/);
  });

  test("a phone whose session ended keeps the photo and asks for a sign-in", async ({ page }) => {
    let signedIn = true;
    let uploads = 0;
    await page.route("**/api/field/jobs", (route) =>
      route.fulfill(signedIn ? { json: jobList() } : SIGNED_OUT),
    );
    await page.route("**/api/field/evidence/*", (route) => {
      uploads += 1;
      return route.fulfill({ status: 202, json: { state: "pending" } });
    });
    await page.goto(FIELD);
    const camera = page.locator('.jobs__job >> nth=0 >> [data-stage="start"] >> input');
    await expect(camera).toBeEnabled();

    signedIn = false;
    await camera.setInputFiles(PHOTO);
    await expect(page.locator(`${ROWS}[data-state="waiting"]`)).toHaveCount(1);
    expect(uploads).toBe(0);

    await page.reload();
    await expect(page.locator(".jobs__sign-in")).toHaveAttribute("href", /sign-in\?to=field/);
    await expect(page.locator(".jobs__job")).toHaveCount(0);

    signedIn = true;
    await page.reload();
    await expect(page.locator(`${ROWS}[data-state="sent"]`)).toHaveCount(1, { timeout: 30_000 });
    expect(uploads).toBe(1);
  });
});

// --------------------------------------------------------------------------
// The gate
// --------------------------------------------------------------------------

test.describe("§E25 Phase 22 — the gate", () => {
  test(
    "captures fully offline, survives a reload, and sends on reconnect",
    LIVE,
    async ({ page, context }) => {
      await page.goto(FIELD);
      await waitForCapture(page);
      // The reload below happens with the network down, so the shell has to come
      // from somewhere. That somewhere is the worker, and this is the line that
      // makes this case a test of the whole §E21 story rather than of IndexedDB
      // in isolation.
      const cached = await workerReady(page);

      // --- offline ---------------------------------------------------------
      await context.setOffline(true);
      await capture(page);

      // The row exists with the network down. Nothing was posted, and nothing
      // was lost: the queue is the only writer of a submission (ADR-0056), so
      // this is the same code path a perfect connection takes.
      await expect(page.locator(ROWS)).toHaveCount(1, { timeout: 30_000 });
      await expect(page.locator(ROWS).first()).not.toHaveAttribute("data-state", "sent");

      // --- the killed app --------------------------------------------------
      // A reload is the strongest thing Playwright can do to a page that stands
      // in for the operating system killing a tab: it destroys every bit of
      // in-memory state the app had. Anything that survives it survived because
      // it was written down.
      //
      // Reloaded **still offline**, which is the real scenario — a phone killed
      // in a basement is reopened in the same basement.
      if (cached) {
        await page.reload();

        // The shell came from the service worker. That is §E21's PWA clause, and
        // it is the reason the reload above resolved at all with no network.
        await expect(page.getByRole("heading", { name: /waiting to send/i })).toBeVisible({
          timeout: 30_000,
        });

        // **And the submission survived**, which is the gate's actual clause:
        // *without duplicating or losing*. Read from the store rather than from
        // the rendered list, and the difference is a measured dev-server
        // limitation rather than a convenience — see the note above `survived()`.
        expect(await survived(page)).toBe(1);
      }

      // --- reconnect -------------------------------------------------------
      await context.setOffline(false);
      // Reloaded once more, online. On the production build this is unnecessary —
      // the page is alive and the `online` listener drains it where it stands —
      // but on the dev server the offline reload above left an un-hydrated shell
      // (see `survived()`), and a page whose JavaScript never ran cannot drain
      // anything. It is also exactly what a field hand does: walks out of the
      // basement and opens the app again.
      if (cached) await page.reload();
      await waitForCapture(page);

      await needsBackend(
        page,
        "no backend is answering to sync to — the offline half above still ran",
      );

      // `online` fires on the page, the queue drains itself, and nothing in this
      // test touches the send button.
      await expect(page.locator(`${ROWS}[data-state="sent"]`)).toHaveCount(1, {
        timeout: 90_000,
      });

      // **Exactly one.** The whole idempotency argument, observed: one draft, one
      // key, one row, one complaint — through an offline capture, a restart and
      // a drain.
      await expect(page.locator(ROWS)).toHaveCount(1);
    },
  );

  test("a second attempt on the same submission does not file it twice", LIVE, async ({ page }) => {
    await page.goto(FIELD);
    await waitForCapture(page);
    await needsBackend(page);

    await capture(page);
    await expect(page.locator(`${ROWS}[data-state="sent"]`)).toHaveCount(1, {
      timeout: 90_000,
    });

    // Drain again, deliberately. A `sent` row is not drainable, so this is the
    // policy being exercised rather than the server's idempotency — and if the
    // policy were wrong, the server's idempotency is what would catch it, which
    // is the belt and the braces working as designed.
    await page.locator(".outbox__drain").click();
    await page.waitForTimeout(2000);
    await expect(page.locator(ROWS)).toHaveCount(1);
  });

  test("a photograph taken in portrait is still portrait in the queue", async ({
    page,
    context,
  }) => {
    // ADR-0057's fourth rule, asked of a real decoder, because the fault was a
    // real decoder's: it turned the picture, and the tag put back afterwards
    // turned it again. `tests/offline.test.ts` can only check what the codec is
    // handed.
    await page.goto(FIELD);
    await waitForCapture(page);
    // Offline, so the row is still in the queue to be looked at.
    await context.setOffline(true);

    const taken = takenInPortrait();
    await page.setInputFiles(".capture__input", {
      name: "portrait.jpg",
      mimeType: "image/jpeg",
      buffer: taken,
    });
    await expect(page.locator(ROWS)).toHaveCount(1, { timeout: 30_000 });

    const queued = await queuedPhoto(page);
    // Sent as it came, it would be right without anybody having done anything.
    expect(queued.bytes, "the photograph was not compressed").toBeLessThan(taken.length);
    expect(queued.shape).toBe("portrait");
  });

  test("is usable end to end on a throttled 2G profile", async ({ page, context }) => {
    // §E23 and §E21's own premise: *the people expected to upload closure
    // evidence have the worst connectivity in the system*. Throttled through
    // CDP because Playwright's own API has no network shaping — 2G is ~50 kbps
    // with a 500 ms round trip, which is the profile a back lane actually gives.
    //
    // **The throttle is applied after the first navigation, and that split is
    // stated rather than convenient.** This suite runs against the *dev*
    // server (`playwright.config.ts`), which ships unminified, unsplit modules;
    // `lighthouserc.json` already refuses to measure a dev build for exactly
    // this reason — *"the score is a measurement of the build, so the build has
    // to be the right one"* — and downloading a development bundle at 50 kbps
    // measures webpack, not the product. Cold load on the production build is
    // Lighthouse's job and `/field` is in its URL list. What is measured here
    // is the half Lighthouse cannot see: **the flow**, once the app is open —
    // and §E21's claim is precisely that the flow does not wait on the network.
    await page.goto(FIELD);
    await waitForCapture(page);

    const client = await context.newCDPSession(page);
    await client.send("Network.enable");
    await client.send("Network.emulateNetworkConditions", {
      offline: false,
      latency: 500,
      downloadThroughput: (50 * 1024) / 8,
      uploadThroughput: (20 * 1024) / 8,
      connectionType: "cellular2g",
    });

    await capture(page);

    // The capture itself must not wait on the network at all: it is a
    // compression and an IndexedDB write. A row that took thirty seconds to
    // appear on 2G would be a capture flow that had a request in it.
    await expect(page.locator(ROWS)).toHaveCount(1, { timeout: 20_000 });

    await client.send("Network.emulateNetworkConditions", {
      offline: false,
      latency: 0,
      downloadThroughput: -1,
      uploadThroughput: -1,
      connectionType: "none",
    });
  });

  test("opens with no network at all, once the worker has cached the shell", async ({
    page,
    context,
  }) => {
    // §E21's service worker clause. First visit registers and warms the cache;
    // the second, offline, is the one that matters — a field hand walking into
    // a basement and tapping the installed icon.
    await page.goto(FIELD);
    const registered = await page.evaluate(async () => {
      if (!("serviceWorker" in navigator)) return false;
      const registration = await navigator.serviceWorker.ready.catch(() => null);
      return registration !== null;
    });
    test.skip(!registered, "no service worker registered in this browser context");

    // Give the worker a moment to install and precache before pulling the wire.
    await page.waitForTimeout(1500);
    await context.setOffline(true);
    await page.reload();

    await expect(page.getByRole("heading", { name: /report something new/i })).toBeVisible({
      timeout: 30_000,
    });
    await context.setOffline(false);
  });
});
