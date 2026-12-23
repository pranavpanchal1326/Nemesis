import { ConsoleShell } from "@/console/ConsoleShell";
import { RoadmapFooter } from "@/console/roadmap/RoadmapFooter";
import { screenById } from "@/console/screens";
import { devOnly } from "@/lib/dev-only";
import { consoleContext } from "@/server/console-context";
import { publishedTenant } from "@/server/public-data";
import { AreaView } from "@/console/roadmap/AreaView";

/**
 * §E19.2 — ROADMAP (Phase 12, 23).
 *
 * `devOnly()` first, before anything else runs. §E24: a screen whose contract
 * returns nulls today **cannot be routed to a public URL**, and that is a
 * property of the route rather than of the navigation — in a production build
 * this is a 404, and the rail's link to it is not rendered either.
 */
export default async function Page() {
  devOnly();
  const { strings, locale, city, operator } = await consoleContext();
  const screen = screenById("area");
  if (screen === undefined) throw new Error("unknown console screen: area");

  return (
    <ConsoleShell strings={strings} locale={locale} city={city} screen={screen} operator={operator}>
      <AreaView strings={strings} locale={locale} />
      <RoadmapFooter screenId="area" strings={strings} tenant={publishedTenant() ?? null} />
    </ConsoleShell>
  );
}
