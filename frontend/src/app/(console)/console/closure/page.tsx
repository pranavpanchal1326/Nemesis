import { ClosureConsole } from "@/console/closure/ClosureConsole";
import { ConsoleShell } from "@/console/ConsoleShell";
import { screenById } from "@/console/screens";
import { consoleContext } from "@/server/console-context";
import { fetchClosureLanes } from "@/server/work-data";

/**
 * §E19.4 — the closure console. **REAL** since D1 (Phase 15, FE-5).
 *
 * No `devOnly()`: the lanes, the closure record and the verification are all
 * read from `/api/v1/work-orders` as the signed-in user. The three lanes are
 * read here so the screen is present before hydration.
 */
export default async function Page() {
  const { strings, locale, city, operator } = await consoleContext();
  const screen = screenById("closure");
  if (screen === undefined) throw new Error("unknown console screen: closure");

  const lanes = await fetchClosureLanes();

  return (
    <ConsoleShell strings={strings} locale={locale} city={city} screen={screen} operator={operator}>
      <ClosureConsole strings={strings} locale={locale} initial={lanes} />
    </ConsoleShell>
  );
}
