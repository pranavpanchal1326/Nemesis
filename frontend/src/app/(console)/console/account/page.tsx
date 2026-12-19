import { ChangePassword } from "@/console/account/ChangePassword";
import { ConsoleShell } from "@/console/ConsoleShell";
import { screenById } from "@/console/screens";
import { consoleContext } from "@/server/console-context";
import { notTranslatable, t } from "@/lib/i18n/strings";
import "@/console/work/work.css";
import "@/console/account/account.css";

/**
 * Your account — who the console thinks you are, and changing your password.
 * **REAL** (ADR-0079 follow-up).
 *
 * Every signed-in person may open it: it reads nothing but the session the
 * shell already holds, and its one write is to the signed-in user's own
 * password. `?must=1` is set by the sign-in route when the upstream says the
 * password is temporary; it only changes the banner, never what is allowed.
 */
export default async function Page({ searchParams }: { searchParams: Promise<{ must?: string }> }) {
  const { strings, locale, city, operator } = await consoleContext();
  const screen = screenById("account");
  if (screen === undefined) throw new Error("unknown console screen: account");
  const { must } = await searchParams;

  return (
    <ConsoleShell strings={strings} locale={locale} city={city} screen={screen} operator={operator}>
      <div className="work">
        <section className="work__section" aria-labelledby="account-who">
          <h2 id="account-who" className="type-heading">
            {t(strings, "account.who")}
          </h2>
          <dl className="work__facts">
            <dt className="type-micro">{t(strings, "account.name")}</dt>
            <dd className="type-caption">{notTranslatable(operator.name)}</dd>
            <dt className="type-micro">{t(strings, "account.email")}</dt>
            <dd className="type-caption">
              {operator.email === null ? "—" : notTranslatable(operator.email)}
            </dd>
            <dt className="type-micro">{t(strings, "account.subject")}</dt>
            <dd className="type-caption">
              <code>{notTranslatable(operator.subject)}</code>
            </dd>
            <dt className="type-micro">{t(strings, "access.permissions")}</dt>
            <dd className="type-caption">
              {operator.permissions.length === 0
                ? t(strings, "account.noPermissions")
                : notTranslatable(operator.permissions.join(", "))}
            </dd>
          </dl>
        </section>
        <ChangePassword strings={strings} mustChange={must === "1"} />
      </div>
    </ConsoleShell>
  );
}
