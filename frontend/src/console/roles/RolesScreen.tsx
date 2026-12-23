import { formatLedgerTime } from "@/lib/i18n/datetime";
import { notTranslatable, plural, t, type Strings } from "@/lib/i18n/strings";
import {
  USER_LIMIT,
  type AccessSnapshot,
  type GrantRead,
  type ImpersonationRead,
  type RoleRead,
  type UserRead,
} from "@/server/access-data";

import { ConsolePrint } from "../ConsoleShell";
import { shortId } from "../work/board";
import { GrantForm } from "./GrantForm";
import { RevokeGrant } from "./RevokeGrant";
import { grantState } from "./grants";
import "../work/work.css";
import "./roles.css";

/**
 * §E19.0 — users, roles, grants, delegation and impersonation. **REAL** since
 * D1 (Phase 13).
 *
 * Rendered on the server from `fetchAccess()`; the two writes (grant or
 * delegate, and revoke) are client islands that refresh the route when they
 * land, so the tables are always the upstream's answer and never an
 * optimistic guess about it.
 *
 * Four tables, each behind its own permission and each saying so when the
 * session lacks it — the upstream narrows or refuses, and this screen reports
 * which. Two properties are deliberate:
 *
 *   · **Revoked and expired grants stay listed.** Who could do what, and
 *     until when, is an audit question; a grants table that forgets a grant
 *     when it ends cannot answer it.
 *   · **Support's impersonation sessions are shown to the tenant**, open and
 *     ended, with the justification support gave and how many decisions were
 *     taken under them. §E19.0: cross-tenant access is *"audited and visible
 *     to the tenant"*, and this table is the visible half.
 */

export function RolesScreen({
  strings,
  locale,
  initial,
  permissions,
}: {
  readonly strings: Strings;
  readonly locale: string;
  readonly initial: AccessSnapshot;
  /** The session's effective permissions — for showing the forms, never for
   *  authorising them. */
  readonly permissions: readonly string[];
}) {
  const { users, roles, permissions: vocabulary, grants, impersonations } = initial;
  const now = new Date();

  const userName = new Map<string, string>(
    (users ?? []).map((user) => [user.id, user.display_name ?? user.email ?? user.subject]),
  );
  const roleName = new Map<string, string>((roles ?? []).map((role) => [role.id, role.name]));
  const described = new Map<string, string>(
    (vocabulary ?? []).map((permission) => [permission.name, permission.description]),
  );

  const mayGrant = permissions.includes("grants:write");
  const mayDelegate = permissions.includes("grants:delegate");

  return (
    <div className="work roles">
      <ConsolePrint title={t(strings, "access.users")}>
        <Users users={users} userLimit={USER_LIMIT} strings={strings} locale={locale} />
      </ConsolePrint>

      <ConsolePrint title={t(strings, "access.roles")}>
        <Roles roles={roles} described={described} strings={strings} />
      </ConsolePrint>

      <ConsolePrint title={t(strings, "access.grants")}>
        <Grants
          grants={grants}
          userName={userName}
          roleName={roleName}
          mayRevoke={mayGrant}
          now={now}
          strings={strings}
          locale={locale}
        />
        {users !== null && roles !== null ? (
          <GrantForm
            users={users}
            roles={roles}
            mayGrant={mayGrant}
            mayDelegate={mayDelegate}
            strings={strings}
          />
        ) : null}
      </ConsolePrint>

      <ConsolePrint title={t(strings, "access.impersonation")}>
        <Impersonations
          sessions={impersonations}
          userName={userName}
          strings={strings}
          locale={locale}
        />
      </ConsolePrint>
    </div>
  );
}

/** A name the screen knows, or the id's first eight characters with the whole
 *  id as its title — never a blank cell. */
function Who({ id, names }: { readonly id: string; readonly names: ReadonlyMap<string, string> }) {
  const name = names.get(id);
  return name === undefined ? (
    <code title={id}>{notTranslatable(shortId(id))}</code>
  ) : (
    <>{notTranslatable(name)}</>
  );
}

function Unreadable({ what, strings }: { readonly what: string; readonly strings: Strings }) {
  return <p className="work__refused type-caption">{t(strings, "access.unreadable", { what })}</p>;
}

function Users({
  users,
  userLimit,
  strings,
  locale,
}: {
  readonly users: readonly UserRead[] | null;
  readonly userLimit: number;
  readonly strings: Strings;
  readonly locale: string;
}) {
  return (
    <section className="work__section" aria-labelledby="roles-users">
      <h2 id="roles-users" className="type-heading">
        {t(strings, "access.users")}
      </h2>
      {users === null ? (
        <Unreadable what={t(strings, "access.users.what")} strings={strings} />
      ) : users.length === 0 ? (
        <p className="work__empty type-caption">{t(strings, "access.users.none")}</p>
      ) : (
        <table className="work__table">
          <caption className="work__why type-caption">
            {plural(strings, "access.users.count", users.length, { count: users.length })}
            {users.length >= userLimit ? ` ${t(strings, "access.users.truncated")}` : ""}
          </caption>
          <thead>
            <tr>
              <th scope="col" className="type-micro">
                {t(strings, "access.user")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.kind")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.label")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.signIn")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.lastLogin")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.state")}
              </th>
            </tr>
          </thead>
          <tbody>
            {users.map((user) => (
              <tr key={user.id} data-cap={user.is_active ? undefined : "true"}>
                <th scope="row" className="type-caption">
                  {notTranslatable(user.display_name ?? user.subject)}
                  {user.email !== null && user.email !== user.display_name ? (
                    <span className="roles__sub">{notTranslatable(user.email)}</span>
                  ) : null}
                </th>
                <td className="type-caption">{t(strings, `access.kind.${user.kind}`)}</td>
                <td className="type-caption">
                  {user.role_label === null ? "—" : notTranslatable(user.role_label)}
                </td>
                <td className="type-caption">
                  {t(strings, user.has_password ? "access.signIn.password" : "access.signIn.sso")}
                </td>
                <td className="type-caption">
                  {user.last_login_at === null
                    ? t(strings, "access.never")
                    : formatLedgerTime(user.last_login_at, locale)}
                </td>
                <td className="type-caption">
                  {t(strings, user.is_active ? "access.active" : "access.inactive")}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

function Roles({
  roles,
  described,
  strings,
}: {
  readonly roles: readonly RoleRead[] | null;
  readonly described: ReadonlyMap<string, string>;
  readonly strings: Strings;
}) {
  return (
    <section className="work__section" aria-labelledby="roles-roles">
      <h2 id="roles-roles" className="type-heading">
        {t(strings, "access.roles")}
      </h2>
      <p className="work__why type-caption">{t(strings, "roles.why")}</p>
      {roles === null ? (
        <Unreadable what={t(strings, "access.roles.what")} strings={strings} />
      ) : roles.length === 0 ? (
        <p className="work__empty type-caption">{t(strings, "access.roles.none")}</p>
      ) : (
        <table className="work__table">
          <thead>
            <tr>
              <th scope="col" className="type-micro">
                {t(strings, "roles.role")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.permissions")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.liveGrants")}
              </th>
            </tr>
          </thead>
          <tbody>
            {roles.map((role) => (
              <tr key={role.id} data-cap={role.is_active ? undefined : "true"}>
                <th scope="row" className="type-caption">
                  {notTranslatable(role.name)}
                  <span className="roles__sub">
                    <code>{notTranslatable(role.code)}</code>
                    {role.is_system ? ` · ${t(strings, "access.system")}` : ""}
                    {role.is_active ? "" : ` · ${t(strings, "access.inactive")}`}
                  </span>
                  {role.description === null ? null : (
                    <span className="roles__sub">{notTranslatable(role.description)}</span>
                  )}
                </th>
                <td className="type-caption">
                  <details>
                    <summary>
                      {plural(strings, "access.permissions.count", role.permissions.length, {
                        count: role.permissions.length,
                      })}
                    </summary>
                    <ul className="roles__permissions">
                      {role.permissions.map((name) => (
                        <li key={name}>
                          <code>{notTranslatable(name)}</code>
                          {described.has(name) ? (
                            <span className="roles__sub">
                              {notTranslatable(described.get(name) ?? "")}
                            </span>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  </details>
                </td>
                <td className="type-caption">{role.live_grants}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

function Grants({
  grants,
  userName,
  roleName,
  mayRevoke,
  now,
  strings,
  locale,
}: {
  readonly grants: readonly GrantRead[] | null;
  readonly userName: ReadonlyMap<string, string>;
  readonly roleName: ReadonlyMap<string, string>;
  readonly mayRevoke: boolean;
  readonly now: Date;
  readonly strings: Strings;
  readonly locale: string;
}) {
  return (
    <section className="work__section" aria-labelledby="roles-grants">
      <h2 id="roles-grants" className="type-heading">
        {t(strings, "access.grants")}
      </h2>
      <p className="work__why type-caption">{t(strings, "access.grants.why")}</p>
      {grants === null ? (
        <Unreadable what={t(strings, "access.grants.what")} strings={strings} />
      ) : grants.length === 0 ? (
        <p className="work__empty type-caption">{t(strings, "access.grants.none")}</p>
      ) : (
        <table className="work__table">
          <thead>
            <tr>
              <th scope="col" className="type-micro">
                {t(strings, "access.user")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "roles.role")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.field.scope")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.window")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.field.reason")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.state")}
              </th>
              {mayRevoke ? (
                <th scope="col" className="type-micro">
                  <span className="work__hidden">{t(strings, "access.revoke")}</span>
                </th>
              ) : null}
            </tr>
          </thead>
          <tbody>
            {grants.map((grant) => {
              const state = grantState(grant, now);
              const who = userName.get(grant.user_id) ?? shortId(grant.user_id);
              return (
                <tr key={grant.id} data-cap={state === "live" ? undefined : "true"}>
                  <th scope="row" className="type-caption">
                    <Who id={grant.user_id} names={userName} />
                    {grant.delegated_by_user_id === null ? null : (
                      <span className="roles__sub">
                        {t(strings, "access.delegatedBy")}{" "}
                        <Who id={grant.delegated_by_user_id} names={userName} />
                      </span>
                    )}
                  </th>
                  <td className="type-caption">
                    {roleName.has(grant.role_id) ? (
                      notTranslatable(roleName.get(grant.role_id) ?? "")
                    ) : (
                      <code>{notTranslatable(grant.role_code)}</code>
                    )}
                  </td>
                  <td className="type-caption">
                    {t(strings, `access.scope.${grant.scope_kind}`)}
                    {grant.scope_ref === null ? null : (
                      <>
                        {" "}
                        <code title={grant.scope_ref}>
                          {notTranslatable(shortId(grant.scope_ref))}
                        </code>
                      </>
                    )}
                  </td>
                  <td className="type-caption">
                    {grant.valid_from === null
                      ? null
                      : t(strings, "access.from", {
                          time: formatLedgerTime(grant.valid_from, locale),
                        })}
                    {grant.valid_from !== null && grant.valid_until !== null ? <br /> : null}
                    {grant.valid_until === null
                      ? grant.valid_from === null
                        ? t(strings, "access.open")
                        : null
                      : t(strings, "access.until", {
                          time: formatLedgerTime(grant.valid_until, locale),
                        })}
                  </td>
                  <td className="type-caption">
                    {grant.reason === null ? "—" : notTranslatable(grant.reason)}
                  </td>
                  <td className="type-caption">
                    {state === "revoked" && grant.revoked_at !== null
                      ? t(strings, "access.state.revokedAt", {
                          time: formatLedgerTime(grant.revoked_at, locale),
                        })
                      : t(strings, `access.state.${state}`)}
                  </td>
                  {mayRevoke ? (
                    <td className="type-caption">
                      {state === "revoked" ? null : (
                        <RevokeGrant
                          grantId={grant.id}
                          label={`${grant.role_code} — ${who}`}
                          strings={strings}
                        />
                      )}
                    </td>
                  ) : null}
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}

function Impersonations({
  sessions,
  userName,
  strings,
  locale,
}: {
  readonly sessions: readonly ImpersonationRead[] | null;
  readonly userName: ReadonlyMap<string, string>;
  readonly strings: Strings;
  readonly locale: string;
}) {
  return (
    <section className="work__section" aria-labelledby="roles-impersonation">
      <h2 id="roles-impersonation" className="type-heading">
        {t(strings, "access.impersonation")}
      </h2>
      <p className="work__why type-caption">{t(strings, "access.impersonation.why")}</p>
      {sessions === null ? (
        <Unreadable what={t(strings, "access.impersonation.what")} strings={strings} />
      ) : sessions.length === 0 ? (
        <p className="work__empty type-caption">{t(strings, "access.impersonation.none")}</p>
      ) : (
        <table className="work__table">
          <thead>
            <tr>
              <th scope="col" className="type-micro">
                {t(strings, "access.impersonation.operator")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.impersonation.subject")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.window")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.impersonation.justification")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "access.impersonation.decisions")}
              </th>
            </tr>
          </thead>
          <tbody>
            {sessions.map((session) => (
              <tr key={session.id} data-cap={session.ended_at === null ? undefined : "true"}>
                <th scope="row" className="type-caption">
                  <code>{notTranslatable(session.operator_subject)}</code>
                  <span className="roles__sub">
                    {t(
                      strings,
                      session.allows_writes
                        ? "access.impersonation.writes"
                        : "access.impersonation.readOnly",
                    )}
                  </span>
                </th>
                <td className="type-caption">
                  <Who id={session.subject_user_id} names={userName} />
                </td>
                <td className="type-caption">
                  {t(strings, "access.from", {
                    time: formatLedgerTime(session.started_at, locale),
                  })}
                  <br />
                  {session.ended_at === null
                    ? t(strings, "access.impersonation.openUntil", {
                        time: formatLedgerTime(session.ends_at, locale),
                      })
                    : t(strings, "access.impersonation.ended", {
                        time: formatLedgerTime(session.ended_at, locale),
                      })}
                  {session.ended_reason === null ? null : (
                    <span className="roles__sub">{notTranslatable(session.ended_reason)}</span>
                  )}
                </td>
                <td className="type-caption">
                  {notTranslatable(session.justification)}
                  {session.ticket_ref === null ? null : (
                    <span className="roles__sub">
                      {t(strings, "access.impersonation.ticket", { ticket: session.ticket_ref })}
                    </span>
                  )}
                </td>
                <td className="type-caption">
                  {t(strings, "access.impersonation.counts", {
                    allowed: session.decisions_allowed,
                    denied: session.decisions_denied,
                  })}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
