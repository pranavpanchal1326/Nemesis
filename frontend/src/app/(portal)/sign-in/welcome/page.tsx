import type { Metadata } from "next";
import { headers } from "next/headers";
import Link from "next/link";

import { t } from "@/lib/i18n/strings";
import "@/portal/portal.css";
import { loadStrings, negotiateLocale, SEEDED_LOCALES } from "@/server/strings";

/**
 * The step between the identity provider and the console — ADR-0082.
 *
 * It exists for the browser rather than for the person. A `SameSite=strict`
 * cookie is not sent while a redirect chain begun by another site is still
 * running, so the console cannot see the session until the browser has stopped
 * on a page of ours and left it again. The refresh does that at once, without
 * JavaScript, and the link is there for a browser that ignores it.
 *
 * It says nothing about whether anybody is signed in, because it cannot know:
 * the cookie is exactly what this request does not carry. The console decides.
 */
export const metadata: Metadata = {
  title: "Opening the console",
  robots: { index: false, follow: false },
};

export default async function Welcome() {
  const requestHeaders = await headers();
  const locale = negotiateLocale({
    acceptLanguage: requestHeaders.get("accept-language"),
    available: SEEDED_LOCALES,
  });
  const strings = await loadStrings(["common", "console"], locale);

  return (
    <main className="portal portal--sign-in" id="main">
      <meta httpEquiv="refresh" content="0;url=/console" />
      <header className="portal__masthead">
        <div className="portal__masthead-copy">
          <h1 className="portal__title type-display-1">{t(strings, "signIn.opening")}</h1>
          <p className="portal__standfirst type-body">
            <Link href="/console" prefetch={false}>
              {t(strings, "signIn.opening.link")}
            </Link>
          </p>
        </div>
      </header>
    </main>
  );
}
