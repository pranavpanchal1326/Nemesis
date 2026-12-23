import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";

/**
 * §E17.1 — a voice note ends where the server stops listening, and nothing said
 * into it goes missing.
 *
 * The browser's recorder is replaced and the clock is driven, because the real
 * ones take thirty seconds to show the same thing. The rest is the product: the
 * screen, the countdown, and the form, which is read on its way out. So none of
 * this needs a backend.
 */

const PHOTO = join(
  fileURLToPath(new URL(".", import.meta.url)),
  "fixtures",
  "media",
  "pothole.jpg",
);

const SAID = "what they said";

test.use({
  permissions: ["geolocation"],
  geolocation: { latitude: 18.5074, longitude: 73.8077 },
});

/** `/report` with a photograph taken, a microphone to speak into, and the clock held. */
async function readyToSpeak(page: Page): Promise<void> {
  await page.clock.install();
  await page.addInitScript((said) => {
    // Looked up each time: when this runs the page has no root element yet.
    const mark = (name: string, value: string): void => {
      document.documentElement.dataset[name] = value;
    };

    class Recorder {
      state = "inactive";
      mimeType = "audio/webm";
      ondataavailable: ((event: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      start(): void {
        this.state = "recording";
      }
      stop(): void {
        this.state = "inactive";
        // After the caller has returned, as the real one does.
        queueMicrotask(() => {
          this.ondataavailable?.({ data: new Blob([said]) });
          this.onstop?.();
        });
      }
    }
    const track = {
      stop: () => {
        mark("microphone", "closed");
      },
    };
    Object.defineProperty(window, "MediaRecorder", { value: Recorder });
    Object.defineProperty(navigator, "mediaDevices", {
      value: {
        getUserMedia: (wanted: MediaStreamConstraints) =>
          wanted.audio === true
            ? Promise.resolve({ getTracks: () => [track] })
            : Promise.reject(new Error("there is no camera here")),
      },
    });

    const send = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      if (!(init?.body instanceof FormData)) return send(input, init);
      const note = init.body.get("audio");
      mark("sent", note instanceof Blob ? await note.text() : "no voice note");
      return new Response("{}", { status: 503 });
    };
  }, SAID);

  await page.goto("/report");
  await page.setInputFiles('input[type="file"]', PHOTO);
  await expect(page.getByRole("button", { name: /undo/i })).toBeVisible();
  await page.clock.pauseAt(Date.now() + 60_000);
}

test("it stops by itself, says so, and keeps what was said", async ({ page }) => {
  await readyToSpeak(page);

  const speak = page.getByRole("button", { name: /say what's wrong/i });
  await expect(speak).toHaveAccessibleDescription("Up to 30 seconds.");
  await speak.click();

  const stop = page.getByRole("button", { name: /stop recording/i });
  await expect(stop).toContainText("30s");
  // Seen and not heard: the count is no part of what a screen reader announces.
  await expect(stop).toHaveAccessibleName("Stop recording");

  await page.clock.runFor(20_000);
  await expect(stop).toContainText("10s");

  await page.clock.runFor(10_000);
  await expect(page.getByText(/voice note attached\. it stopped at 30 seconds/i)).toBeVisible();
  await expect(stop).toBeHidden();
  await expect(page.locator("html")).toHaveAttribute("data-microphone", "closed");
});

test("stopping it early says only that it is attached", async ({ page }) => {
  await readyToSpeak(page);
  await page.getByRole("button", { name: /say what's wrong/i }).click();
  await page.clock.runFor(5_000);
  await page.getByRole("button", { name: /stop recording/i }).click();
  await expect(page.getByText("Voice note attached.", { exact: true })).toBeVisible();
});

test("pressing Send mid-sentence sends the note as well", async ({ page }) => {
  await readyToSpeak(page);
  await page.getByRole("button", { name: /say what's wrong/i }).click();
  await page.clock.runFor(3_000);
  await expect(page.getByRole("button", { name: /stop recording/i })).toBeVisible();

  const send = page.getByRole("button", { name: /^send$/i });
  await send.click();
  await expect(page.getByRole("heading", { name: "Where", exact: true })).toBeVisible();
  await expect(send).toBeEnabled();
  await send.click();

  await expect(page.locator("html")).toHaveAttribute("data-sent", SAID);
});

test("leaving the screen closes the microphone", async ({ page }) => {
  await readyToSpeak(page);
  await page.getByRole("button", { name: /say what's wrong/i }).click();
  await expect(page.getByRole("button", { name: /stop recording/i })).toBeVisible();

  await page.locator('a[href="/citizen"]').first().click();
  await expect(page.locator("html")).toHaveAttribute("data-microphone", "closed");
});
