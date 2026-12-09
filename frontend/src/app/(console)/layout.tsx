import { headers } from "next/headers";
import { redirect } from "next/navigation";

import { directionOf } from "@/lib/i18n/direction";
import { readConsoleOperator } from "@/server/console-session";
import { negotiateLocale, SEEDED_LOCALES } from "@/server/strings";

/**
 * §E19 — "The Light Table". Dark-first, keyboard-first, dense, printable.
 *
 * **The layout carries the surface and nothing else.** `data-surface="console"`
 * is what switches the semantic role tokens to the dark ground (§E9.3), and
 * `lang` / `dir` have to sit on one element so the two cannot disagree (A11).
 * Everything with an opinion about the *screen* — the rail's current item, the
 * heading, the chip, the line the printed sheet carries — lives in
 * `<ConsoleShell>`, which each page renders itself.
 *
 * That split is forced by Next rather than chosen: a layout does not know which
 * page is below it, and a shell that guessed from `usePathname()` would be a
 * client component wrapping every server-rendered screen in the console. The
 * cost is one `<ConsoleShell>` line per page; the alternative was the whole
 * console on the client.
 *
 * **The density control moved.** F2 mounted it here temporarily, at the top of
 * the surface, with a comment saying F3 owned putting it in the §E19 chrome
 * beside the palette. It is there now — see `<ConsoleShell>`'s masthead.
 */
export default async function ConsoleLayout({ children }: { children: React.ReactNode }) {
  /**
   * **The gate — ADR-0079, superseding ADR-0062.** Before anything else,
   * because everything after it reads or renders operator-only material: the
   * review queue carries redacted citizen photographs and the evidence behind
   * each stopped gate, which §25 treats as a disclosure surface.
   *
   * It asks the API who is signed in (`GET /auth/session`) rather than trusting
   * the cookie alone, so a session revoked elsewhere — signed out on another
   * device, a deactivated user, a password reset — closes the console on the
   * next navigation, not when the refresh token happens to expire. The answer
   * is cached for the request, so the page and the shell below reuse it.
   *
   * In the layout rather than in `proxy.ts`, for ADR-0062's reason: a layout
   * cannot be forgotten by a new screen. The proxy only keeps the token fresh.
   *
   * `redirect()` throws, so nothing below runs for an unauthenticated request.
   * An API that is not answering is sent to the door with that reason rather
   * than treated as signed out — the cookie survives the outage.
   */
  const session = await readConsoleOperator();
  if (session.kind === "signed-out") redirect("/sign-in");
  if (session.kind === "unavailable") redirect("/sign-in?refused=unavailable");

  const requestHeaders = await headers();
  const locale = negotiateLocale({
    acceptLanguage: requestHeaders.get("accept-language"),
    available: SEEDED_LOCALES,
  });

  return (
    <div data-surface="console" lang={locale} dir={directionOf(locale)}>
      {children}
    </div>
  );
}
