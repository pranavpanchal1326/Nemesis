import "server-only";

import type { components } from "@/generated/api";
import { operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * The roles screen's reads — §E19.0, §18.2, Phase 13.
 *
 * Five independent reads behind four different permissions (`users:read`,
 * `roles:read`, `grants:write` for the grant list, `impersonation:read`), so
 * each is nullable on its own. An officer who may read roles but not users
 * sees the roles table and a sentence where the users would be, rather than a
 * screen that fails whole because one of its five answers was a 403.
 *
 * Revoked grants and ended impersonation sessions are asked for on purpose.
 * Who held access, and who was looked at by support, is a question about the
 * past as much as the present, and a screen that only lists what is live
 * answers half of it.
 */

export type UserRead = components["schemas"]["UserResponse"];
export type RoleRead = components["schemas"]["RoleResponse"];
export type PermissionRead = components["schemas"]["PermissionResponse"];
export type GrantRead = components["schemas"]["nemesis__api__v1__access__GrantResponse"];
export type ImpersonationRead = components["schemas"]["ImpersonationResponse"];

export interface AccessSnapshot {
  readonly users: readonly UserRead[] | null;
  readonly roles: readonly RoleRead[] | null;
  readonly permissions: readonly PermissionRead[] | null;
  readonly grants: readonly GrantRead[] | null;
  readonly impersonations: readonly ImpersonationRead[] | null;
}

const EMPTY: AccessSnapshot = {
  users: null,
  roles: null,
  permissions: null,
  grants: null,
  impersonations: null,
};

/** The most users the screen lists. The upstream's own ceiling (`MAX_PAGE`); a tenant past
 *  it is told so by the count line rather than shown a silently short list. */
export const USER_LIMIT = 200;

export async function fetchAccess(): Promise<AccessSnapshot> {
  const headers = await operatorHeaders();
  if (headers === null) return EMPTY;

  const [users, roles, permissions, grants, impersonations] = await Promise.all([
    upstream.GET("/api/v1/access/users", {
      headers,
      params: { query: { include_inactive: true, limit: USER_LIMIT } },
      cache: "no-store",
    }),
    upstream.GET("/api/v1/access/roles", { headers, cache: "no-store" }),
    upstream.GET("/api/v1/access/permissions", { headers, cache: "no-store" }),
    upstream.GET("/api/v1/access/grants", {
      headers,
      params: { query: { include_revoked: true } },
      cache: "no-store",
    }),
    upstream.GET("/api/v1/access/impersonation", {
      headers,
      params: { query: { only_open: false, limit: 100 } },
      cache: "no-store",
    }),
  ]);

  return {
    users: users.data ?? null,
    roles: roles.data ?? null,
    permissions: permissions.data ?? null,
    grants: grants.data ?? null,
    impersonations: impersonations.data ?? null,
  };
}
