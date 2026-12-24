import type { Metadata } from "next";
import { headers } from "next/headers";

import { FieldScreen } from "@/field/FieldScreen";
import { loadStrings, negotiateLocale, SEEDED_LOCALES } from "@/server/strings";

/**
 * §E21 — three jobs, a camera, and a queue.
 *
 * A server component whose whole body is locale negotiation, exactly as
 * `/report` is. Everything below it needs a browser: a geolocation watch, a
 * camera, and IndexedDB.
 *
 * **Nothing about a person is rendered here.** The service worker keeps this
 * page for the basement, so the job list is read by the browser and kept by the
 * phone (`Jobs.tsx`), and a shared phone never opens on somebody else's work.
 */
export const metadata: Metadata = {
  title: "Field",
  description:
    "Your jobs, and their photographs, offline. They send themselves when there is signal.",
};

export default async function Field() {
  const requestHeaders = await headers();
  const locale = negotiateLocale({
    acceptLanguage: requestHeaders.get("accept-language"),
    available: SEEDED_LOCALES,
  });
  const strings = await loadStrings("common", locale);

  return <FieldScreen strings={strings} locale={locale} />;
}
