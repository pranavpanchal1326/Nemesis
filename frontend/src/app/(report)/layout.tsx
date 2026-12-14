import { CitizenShell } from "@/citizen/CitizenShell";
import { directionOf } from "@/lib/i18n/direction";
import { loadStrings, negotiateLocale, SEEDED_LOCALES } from "@/server/strings";
import { resolveTenant } from "@/server/upstream";
import { headers } from "next/headers";

/**
 * §E17 — the citizen product. PWA scope (§E21). One thumb, three screens, and
 * the app opens in the viewfinder rather than on a form.
 *
 * **The layout is a server component and it stays one.** Locale negotiation
 * happens here, on the server, for the reason `src/server/strings.ts` gives: a
 * page whose language is chosen after hydration ships the wrong `lang` to a
 * screen reader — and on a Devanagari surface the wrong `lang` means the wrong
 * per-script type scale *and* the wrong voice. `<CitizenShell>` is the client
 * boundary, and it receives resolved strings rather than fetching them.
 *
 * `<main>` is inside the shell rather than here: §E17's three screens each own
 * their own landmark, and two nested `<main>` elements is an `axe` violation on
 * the surface with the least forgiving audience.
 */
export default async function ReportLayout({ children }: { children: React.ReactNode }) {
  const requestHeaders = await headers();
  const locale = negotiateLocale({
    acceptLanguage: requestHeaders.get("accept-language"),
    available: SEEDED_LOCALES,
  });
  const strings = await loadStrings("common", locale);

  // Whether this deployment has a hub to stream from is server configuration —
  // `/api/realtime` answers it from the same `resolveTenant()` — so the answer
  // is known before the first byte. Discovering it in the browser instead put
  // the degraded banner into the page after hydration *and* a round-trip,
  // above the viewfinder: it pushed the whole screen down (CLS 0.11 against
  // §E23's 0.1) and, as the last text painted, became the route's LCP at ~3 s.
  // Only the boolean crosses the boundary; the tenant stays on the server.
  const realtimeConfigured = resolveTenant() !== undefined;

  return (
    // `dir` beside `lang`, derived from it (A11). §E22's logical properties
    // mirror the whole one-thumb layout the moment this attribute changes, and
    // until F2 nothing in the application ever set it.
    <div data-surface="report" lang={locale} dir={directionOf(locale)}>
      <CitizenShell strings={strings} realtimeConfigured={realtimeConfigured}>
        {children}
      </CitizenShell>
    </div>
  );
}
