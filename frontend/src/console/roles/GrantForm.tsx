"use client";

import { useMutation } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";

import { writeJson } from "@/lib/api/bff-client";
import { notTranslatable, t, type Strings } from "@/lib/i18n/strings";
import type { RoleRead, UserRead } from "@/server/access-data";

import {
  DELEGATION_MAX_DAYS,
  DELEGATION_REASON_MIN,
  SCOPE_KINDS,
  readDelegation,
  readGrant,
  scopeNeedsRef,
  type ScopeKind,
} from "./grants";

/**
 * Grant a role, or delegate one — §18.2, Phase 13.
 *
 * One form with two modes because the two writes differ in exactly two
 * fields: a delegation **must** end (within ninety days) and **must** say why
 * (in at least ten characters), and it is recorded against the delegating
 * officer's own grants rather than as an administrator's act. The form shows
 * only the modes the session holds the permission for; the upstream refuses
 * the rest regardless.
 *
 * The body is checked by the same `readGrant` / `readDelegation` the BFF uses
 * before it is sent, so an incomplete form is answered here in a sentence and
 * not by a 422 round trip. Everything else — whether the role may be
 * delegated, whether the scope reference names something real, whether this
 * officer holds what they are delegating — is the upstream's to decide, and
 * its refusal is what the officer reads.
 */

type Mode = "grant" | "delegate";

export function GrantForm({
  users,
  roles,
  mayGrant,
  mayDelegate,
  strings,
}: {
  readonly users: readonly UserRead[];
  readonly roles: readonly RoleRead[];
  readonly mayGrant: boolean;
  readonly mayDelegate: boolean;
  readonly strings: Strings;
}) {
  const id = useId();
  const router = useRouter();
  const [mode, setMode] = useState<Mode>(mayGrant ? "grant" : "delegate");
  const [userId, setUserId] = useState("");
  const [roleId, setRoleId] = useState("");
  const [scopeKind, setScopeKind] = useState<ScopeKind>("tenant");
  const [scopeRef, setScopeRef] = useState("");
  const [validUntil, setValidUntil] = useState("");
  const [reason, setReason] = useState("");
  const [incomplete, setIncomplete] = useState(false);
  // The latest end date a delegation may have, fixed when the form mounts: a
  // render must not read the clock, and a form left open past midnight is
  // still checked by `readDelegation` and then by the upstream.
  const [latest] = useState(() =>
    new Date(Date.now() + DELEGATION_MAX_DAYS * 86_400_000).toISOString().slice(0, 10),
  );

  const send = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      writeJson<unknown>(
        mode === "grant" ? "/api/access/grants" : "/api/access/grants/delegate",
        body,
      ),
    onSuccess: () => {
      setUserId("");
      setScopeRef("");
      setValidUntil("");
      setReason("");
      router.refresh();
    },
  });

  if (!mayGrant && !mayDelegate) return null;

  const activeUsers = users.filter((user) => user.is_active);
  const liveRoles = roles.filter((role) => role.is_active);

  function submit() {
    const body: Record<string, unknown> = {
      [mode === "grant" ? "user_id" : "to_user_id"]: userId,
      role_id: roleId,
      scope_kind: scopeKind,
      ...(scopeNeedsRef(scopeKind) ? { scope_ref: scopeRef.trim() } : {}),
      ...(validUntil === "" ? {} : { valid_until: validUntil }),
      ...(reason.trim() === "" ? {} : { reason: reason.trim() }),
    };
    const parsed = mode === "grant" ? readGrant(body) : readDelegation(body, new Date());
    setIncomplete(parsed === null);
    if (parsed === null) return;
    send.mutate(body);
  }

  return (
    <section className="work__section" aria-labelledby={`${id}-title`}>
      <h2 id={`${id}-title`} className="type-heading">
        {t(strings, mode === "grant" ? "access.grant.title" : "access.delegate.title")}
      </h2>

      {mayGrant && mayDelegate ? (
        <fieldset className="roles__modes">
          <legend className="work__hidden">{t(strings, "access.mode")}</legend>
          {(["grant", "delegate"] as const).map((value) => (
            <label key={value} className="work__check type-caption">
              <input
                type="radio"
                name={`${id}-mode`}
                value={value}
                checked={mode === value}
                onChange={() => {
                  setMode(value);
                  setIncomplete(false);
                  send.reset();
                }}
              />
              {t(strings, `access.mode.${value}`)}
            </label>
          ))}
        </fieldset>
      ) : null}

      <p className="work__why type-caption">
        {mode === "grant"
          ? t(strings, "access.grant.why")
          : t(strings, "access.delegate.why", {
              days: DELEGATION_MAX_DAYS,
              min: DELEGATION_REASON_MIN,
            })}
      </p>

      <form
        className="roles__form"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
        noValidate
      >
        <label className="work__control">
          <span className="type-micro">{t(strings, "access.field.user")}</span>
          <select
            className="work__field type-body"
            value={userId}
            onChange={(event) => {
              setUserId(event.target.value);
            }}
            required
          >
            <option value="">{t(strings, "access.field.choose")}</option>
            {activeUsers.map((user) => (
              <option key={user.id} value={user.id}>
                {user.display_name ?? user.email ?? user.subject}
              </option>
            ))}
          </select>
        </label>

        <label className="work__control">
          <span className="type-micro">{t(strings, "access.field.role")}</span>
          <select
            className="work__field type-body"
            value={roleId}
            onChange={(event) => {
              setRoleId(event.target.value);
            }}
            required
          >
            <option value="">{t(strings, "access.field.choose")}</option>
            {liveRoles.map((role) => (
              <option key={role.id} value={role.id}>
                {role.name}
              </option>
            ))}
          </select>
        </label>

        <label className="work__control">
          <span className="type-micro">{t(strings, "access.field.scope")}</span>
          <select
            className="work__field type-body"
            value={scopeKind}
            onChange={(event) => {
              setScopeKind(event.target.value as ScopeKind);
            }}
          >
            {SCOPE_KINDS.map((kind) => (
              <option key={kind} value={kind}>
                {t(strings, `access.scope.${kind}`)}
              </option>
            ))}
          </select>
        </label>

        {scopeNeedsRef(scopeKind) ? (
          <label className="work__control">
            <span className="type-micro">{t(strings, "access.field.scopeRef")}</span>
            <input
              className="work__field type-body"
              value={scopeRef}
              onChange={(event) => {
                setScopeRef(event.target.value);
              }}
              spellCheck={false}
              autoComplete="off"
              required
            />
          </label>
        ) : null}

        <label className="work__control">
          <span className="type-micro">
            {t(strings, mode === "grant" ? "access.field.until" : "access.field.untilRequired")}
          </span>
          <input
            type="date"
            className="work__field type-body"
            value={validUntil}
            onChange={(event) => {
              setValidUntil(event.target.value);
            }}
            {...(mode === "delegate" ? { max: latest, required: true } : {})}
          />
        </label>

        <label className="work__control roles__reason">
          <span className="type-micro">
            {t(strings, mode === "grant" ? "access.field.reason" : "access.field.reasonRequired")}
          </span>
          <textarea
            className="work__field type-body"
            rows={2}
            maxLength={2000}
            value={reason}
            onChange={(event) => {
              setReason(event.target.value);
            }}
            {...(mode === "delegate" ? { minLength: DELEGATION_REASON_MIN, required: true } : {})}
          />
        </label>

        <div className="work__actions">
          <button type="submit" className="work__action type-caption" disabled={send.isPending}>
            {t(strings, mode === "grant" ? "access.grant.submit" : "access.delegate.submit")}
          </button>
        </div>
      </form>

      <div aria-live="polite">
        {incomplete ? (
          <p className="work__refused type-caption">
            {t(
              strings,
              mode === "grant" ? "access.grant.incomplete" : "access.delegate.incomplete",
            )}
          </p>
        ) : null}
        {send.isError ? (
          <p className="work__refused type-caption">
            {notTranslatable(send.error.message) || t(strings, "access.unreachable")}
          </p>
        ) : null}
        {send.isSuccess ? (
          <p className="type-caption">
            {t(strings, mode === "grant" ? "access.grant.done" : "access.delegate.done")}
          </p>
        ) : null}
      </div>
    </section>
  );
}
