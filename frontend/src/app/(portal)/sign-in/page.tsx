import type { Metadata } from "next";
import { headers } from "next/headers";
import { redirect } from "next/navigation";

import { t } from "@/lib/i18n/strings";
import "@/portal/portal.css";
import { consoleAuthConfig, readConsoleOperator } from "@/server/console-session";
import { signInProviders } from "@/server/sso";
import { loadStrings, negotiateLocale, SEEDED_LOCALES } from "@/server/strings";

/**
 * The console's door — ADR-0079, superseding ADR-0062.
 *
 * **In the `(portal)` group, which is a design decision and not a convenience.**
 * That layout's own words are *"an officer arriving at a door has not started a
 * shift yet"*, which is exactly what signing in is, so this page grounds on
 * paper like the other two doors rather than on §E9.3's light table. The console
 * is dark the moment they are inside it.
 *
 * It also has to live outside `(console)`, because `(console)/layout.tsx` is
 * what redirects here — a sign-in page behind its own gate is a loop.
 *
 * **A server component with a plain form.** No client bundle, no `useState`, no
 * fetch: the form posts to `/api/session` and the browser follows the `303`.
 * §E2 requires the public doors to work with JavaScript disabled, and a sign-in
 * page has less excuse than any of them — it is the surface most likely to be
 * opened on a locked-down municipal desktop.
 *
 * **It says what signing in now means.** Under ADR-0062 this page told an
 * officer that their decisions were *not* attributed to them, because there
 * were no accounts. There are now, and the honest sentence is the opposite one:
 * what they decide inside carries their name.
 */
export const metadata: Metadata = {
  title: "Sign in",
  description: "The municipal console.",
  // A sign-in form is the single most attractive thing on this host to a
  // credential-stuffing crawler.
  robots: { index: false, follow: false },
};

/** Why the last attempt did not get in, from the `303` that brought them
 *  back. Anything else in the query string is ignored rather than echoed. */
const REFUSALS = ["refused", "throttled", "unavailable", "unconfigured", "sso"] as const;
type Refusal = (typeof REFUSALS)[number];

function readRefusal(value: string | undefined): Refusal | undefined {
  return REFUSALS.find((reason) => reason === value);
}

export default async function SignIn({
  searchParams,
}: {
  searchParams: Promise<{
    readonly refused?: string;
    readonly signedOut?: string;
    readonly to?: string;
  }>;
}) {
  // Already signed in? Then this page has nothing to ask. Asked of the API
  // rather than read off the cookie: a session revoked elsewhere still has a
  // cookie that opens, and trusting it here would bounce between this page
  // and the console's gate forever.
  const session = await readConsoleOperator();
  const params = await searchParams;
  // One other place to go, named and never read as a path: a crew signing in
  // from the field app goes back to it (ADR-0083).
  const toField = params.to === "field";
  if (session.kind === "signed-in") redirect(toField ? "/field" : "/console");

  const refused = readRefusal(params.refused);
  const signedOut = params.signedOut !== undefined && refused === undefined;
  const config = consoleAuthConfig();
  const providers = config.kind === "configured" ? await signInProviders() : [];
  const requestHeaders = await headers();
  const locale = negotiateLocale({
    acceptLanguage: requestHeaders.get("accept-language"),
    available: SEEDED_LOCALES,
  });
  const strings = await loadStrings(["common", "console"], locale);

  return (
    <main className="portal portal--sign-in" id="main">
      <header className="portal__masthead">
        <div className="portal__masthead-copy">
          <h1 className="portal__title type-display-1">{t(strings, "signIn.title")}</h1>
          <p className="portal__standfirst type-body">{t(strings, "signIn.lede")}</p>
        </div>
      </header>

      {config.kind === "unconfigured" ? (
        /*
         * Not a 404 and not a silent failure. A deployment with no sealing
         * secret or no tenant has a closed console *by design* (fail closed, in
         * `console-session.ts`). The variable names go to the deployer through
         * the 503 from `/api/session`, not to whoever is standing at the door.
         */
        <section className="sign-in__notice" role="status">
          <p className="type-body">{t(strings, "signIn.unconfigured")}</p>
          <p className="sign-in__hint type-caption">{t(strings, "signIn.unconfigured.hint")}</p>
        </section>
      ) : (
        <form className="sign-in" method="post" action="/api/session">
          {refused === undefined ? null : (
            /*
             * `role="alert"` so a screen reader hears the refusal on the
             * reload rather than discovering it by exploring the form.
             */
            <p className="sign-in__refused type-body" id="refused" role="alert">
              {t(strings, `signIn.${refused}`)}
            </p>
          )}
          {signedOut ? (
            <p className="sign-in__hint type-body" role="status">
              {t(strings, "signIn.signedOut")}
            </p>
          ) : null}

          {toField ? <input type="hidden" name="to" value="field" /> : null}

          <label className="sign-in__label type-micro" htmlFor="identifier">
            {t(strings, "signIn.identifier")}
          </label>
          <input
            className="sign-in__input type-mono-data"
            id="identifier"
            name="identifier"
            type="email"
            autoComplete="username"
            inputMode="email"
            spellCheck={false}
            // No `autoFocus`: moving focus on load skips the heading and the
            // lede, which `jsx-a11y` rightly refuses (§E22).
            required
            maxLength={320}
            aria-describedby={refused === undefined ? undefined : "refused"}
          />

          <label className="sign-in__label type-micro" htmlFor="password">
            {t(strings, "signIn.password")}
          </label>
          <input
            className="sign-in__input type-mono-data"
            id="password"
            name="password"
            type="password"
            autoComplete="current-password"
            required
            maxLength={1024}
            aria-describedby={refused === undefined ? undefined : "refused"}
          />

          <button className="sign-in__submit type-micro" type="submit">
            {t(strings, "signIn.submit")}
          </button>

          <p className="sign-in__shared type-caption">{t(strings, "signIn.named")}</p>
        </form>
      )}

      {providers.length === 0 ? null : (
        /*
         * A form each rather than a link each: leaving for the provider starts
         * a flow, and a state change is a POST (ADR-0082). The name is the
         * city's own word for its provider, printed as it was registered.
         */
        <section className="sign-in" aria-labelledby="sso-title">
          <h2 className="sign-in__label type-micro" id="sso-title">
            {t(strings, "signIn.sso.title")}
          </h2>
          {providers.map((provider) => (
            <form key={provider.slug} method="post" action="/api/session/sso">
              <input type="hidden" name="provider" value={provider.slug} />
              <button className="sign-in__submit type-micro" type="submit">
                {t(strings, "signIn.sso.submit", { provider: provider.name })}
              </button>
            </form>
          ))}
        </section>
      )}
    </main>
  );
}
