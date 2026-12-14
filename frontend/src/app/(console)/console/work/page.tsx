import { ConsoleShell } from "@/console/ConsoleShell";
import { screenById } from "@/console/screens";
import { parseBoardQuery } from "@/console/work/board";
import { WorkBoard } from "@/console/work/WorkBoard";
import { consoleContext } from "@/server/console-context";
import { fetchWorkBoard } from "@/server/work-data";

/**
 * §E19.3 — the work board. **REAL** since D1 (Phase 14, FE-2).
 *
 * No `devOnly()`: every value on this screen is read from `/api/v1/work-orders`
 * as the signed-in user, and the screen is reachable in production for the
 * people it is for. The first board, the saved views, the concentration report
 * and the unrouted list are read here on the server so the screen is present
 * before hydration; `<WorkBoard>` owns it afterwards.
 */
export default async function Page({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { strings, locale, city, operator } = await consoleContext();
  const screen = screenById("work");
  if (screen === undefined) throw new Error("unknown console screen: work");

  // "A filter is a URL": the board opens on whatever the address names, read
  // through the same parser the BFF uses, so a malformed parameter is dropped
  // here exactly as it would be there. A repeated key keeps its first value.
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(await searchParams)) {
    const first = Array.isArray(value) ? value[0] : value;
    if (first !== undefined) params.set(key, first);
  }
  const initialQuery = parseBoardQuery(params);

  const initial = await fetchWorkBoard();

  return (
    <ConsoleShell strings={strings} locale={locale} city={city} screen={screen} operator={operator}>
      <WorkBoard strings={strings} locale={locale} initial={initial} initialQuery={initialQuery} />
    </ConsoleShell>
  );
}
