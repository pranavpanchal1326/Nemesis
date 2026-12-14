/**
 * The roles screen's pure half — §18.2, Phase 13.
 *
 * One reader for a grant or a delegation, used by both BFF routes and by the
 * form that produces them, so "what a well-formed grant is" is written once.
 * The upstream still validates everything — role existence, scope reference,
 * the ninety-day cap on a delegation — and its refusal is what the officer
 * reads. This exists so a malformed body is refused before the round trip.
 */

/** `nemesis.identity.permissions.SCOPE_KINDS`, in the order a form offers them:
 *  widest first, so the default is the one most grants use. */
export const SCOPE_KINDS = [
  "tenant",
  "department",
  "zone",
  "taxonomy_node",
  "contractor_org",
  "self",
] as const;
export type ScopeKind = (typeof SCOPE_KINDS)[number];

/** Scopes that are about something, and so need a reference to it. */
export function scopeNeedsRef(kind: ScopeKind): boolean {
  return kind !== "tenant" && kind !== "self";
}

/** `DelegationSpec.reason` has `min_length=10`; mirrored so the form can say
 *  so before the upstream does. */
export const DELEGATION_REASON_MIN = 10;

/** `identity.roles.delegate` caps a delegation at ninety days. */
export const DELEGATION_MAX_DAYS = 90;

export interface GrantInput {
  readonly userId: string;
  readonly roleId: string;
  readonly scopeKind: ScopeKind;
  readonly scopeRef: string | null;
  readonly validUntil: string | null;
  readonly reason: string | null;
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function uuid(value: unknown): string | null {
  return typeof value === "string" && UUID.test(value) ? value : null;
}

function bounded(value: unknown, max: number): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed === "" || trimmed.length > max ? null : trimmed;
}

/** An ISO-8601 instant, re-serialised, or `null`. A date-only value from an
 *  `<input type="date">` is read as the **end** of that day in UTC, because
 *  "valid until the 14th" means through the 14th, not until it starts. */
export function instant(value: unknown): string | null {
  if (typeof value !== "string" || value.trim() === "") return null;
  const raw = /^\d{4}-\d{2}-\d{2}$/.test(value) ? `${value}T23:59:59Z` : value;
  const parsed = new Date(raw);
  return Number.isNaN(parsed.getTime()) ? null : parsed.toISOString();
}

/**
 * Read a grant (or a delegation — the same fields, with `to_user_id`).
 *
 * Returns `null` for anything structurally wrong: a missing user or role, an
 * unknown scope, a scoped kind with no reference, an unparseable date. The
 * delegation's own extra requirements are `readDelegation`'s.
 */
export function readGrant(body: Record<string, unknown>): GrantInput | null {
  const userId = uuid(body["user_id"] ?? body["to_user_id"]);
  const roleId = uuid(body["role_id"]);
  const kind = body["scope_kind"] ?? "tenant";
  if (userId === null || roleId === null) return null;
  if (typeof kind !== "string" || !(SCOPE_KINDS as readonly string[]).includes(kind)) return null;

  const scopeKind = kind as ScopeKind;
  const scopeRef = uuid(body["scope_ref"]);
  if (scopeNeedsRef(scopeKind) && scopeRef === null) return null;

  const rawUntil = body["valid_until"];
  const validUntil = instant(rawUntil);
  if (rawUntil !== undefined && rawUntil !== null && rawUntil !== "" && validUntil === null) {
    return null;
  }

  return {
    userId,
    roleId,
    scopeKind,
    scopeRef: scopeNeedsRef(scopeKind) ? scopeRef : null,
    validUntil,
    reason: bounded(body["reason"], 2000),
  };
}

/**
 * A delegation: a grant that **must** end, within ninety days of `now`, and
 * must say why in at least ten characters. `now` is a parameter so the cap is
 * testable without a clock.
 */
export function readDelegation(
  body: Record<string, unknown>,
  now: Date,
): (GrantInput & { readonly validUntil: string; readonly reason: string }) | null {
  const grant = readGrant(body);
  if (grant?.validUntil == null || grant.reason === null) return null;
  if (grant.reason.length < DELEGATION_REASON_MIN) return null;

  const until = new Date(grant.validUntil).getTime();
  if (until <= now.getTime()) return null;
  if (until - now.getTime() > DELEGATION_MAX_DAYS * 86_400_000) return null;

  return { ...grant, validUntil: grant.validUntil, reason: grant.reason };
}

/** Where a grant stands at `now`: what the grants table says in its state
 *  column. Revocation wins over every date, because a revoked grant that was
 *  also due to expire was still ended by someone, and that is the fact. */
export type GrantState = "live" | "scheduled" | "expired" | "revoked";

export function grantState(
  grant: {
    readonly revoked_at: string | null;
    readonly valid_from: string | null;
    readonly valid_until: string | null;
  },
  now: Date,
): GrantState {
  if (grant.revoked_at !== null) return "revoked";
  const at = now.getTime();
  if (grant.valid_until !== null && Date.parse(grant.valid_until) <= at) return "expired";
  if (grant.valid_from !== null && Date.parse(grant.valid_from) > at) return "scheduled";
  return "live";
}
