import { ConsoleShell } from "@/console/ConsoleShell";
import { RolesScreen } from "@/console/roles/RolesScreen";
import { screenById } from "@/console/screens";
import { fetchAccess } from "@/server/access-data";
import { consoleContext } from "@/server/console-context";

/**
 * §E19.0 — users, roles, scoped grants, delegation, and the impersonation
 * sessions visible to the tenant. **REAL** since D1 (Phase 13).
 *
 * No `devOnly()`: every row is read from `/api/v1/access/*` as the signed-in
 * user, and each table says so when the session lacks the permission behind
 * it rather than the screen failing whole.
 */
export default async function Page() {
  const { strings, locale, city, operator } = await consoleContext();
  const screen = screenById("roles");
  if (screen === undefined) throw new Error("unknown console screen: roles");

  const initial = await fetchAccess();

  return (
    <ConsoleShell strings={strings} locale={locale} city={city} screen={screen} operator={operator}>
      <RolesScreen
        strings={strings}
        locale={locale}
        initial={initial}
        permissions={operator.permissions}
      />
    </ConsoleShell>
  );
}
