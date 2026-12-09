"use client";

import { useMutation } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";

import { writeJson } from "@/lib/api/bff-client";
import { notTranslatable, t, type Strings } from "@/lib/i18n/strings";

/**
 * Revoke one grant — §18.2 (`grants:write`).
 *
 * Two steps, because a revocation takes access away from a person mid-shift
 * and is not undone by a second click: the first opens a reason field, the
 * second sends it. The reason is required here because the upstream requires
 * it, and it is written to the audit chain beside the revoking officer's
 * subject — "why was my access removed" has an answer.
 *
 * Revoking does not delete the row. After the refresh it is still in the
 * table, marked revoked, with its time.
 */
export function RevokeGrant({
  grantId,
  label,
  strings,
}: {
  readonly grantId: string;
  /** Who and what, for the accessible name: "Revoke ward-officer for Asha". */
  readonly label: string;
  readonly strings: Strings;
}) {
  const id = useId();
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");

  const revoke = useMutation({
    mutationFn: (why: string) =>
      writeJson<null>(`/api/access/grants/${grantId}?reason=${encodeURIComponent(why)}`, null, {
        method: "DELETE",
      }),
    onSuccess: () => {
      setOpen(false);
      setReason("");
      router.refresh();
    },
  });

  if (!open) {
    return (
      <button
        type="button"
        className="work__action type-caption"
        aria-label={t(strings, "access.revoke.for", { what: label })}
        onClick={() => {
          setOpen(true);
        }}
      >
        {t(strings, "access.revoke")}
      </button>
    );
  }

  function submit() {
    const why = reason.trim();
    if (why === "") return;
    revoke.mutate(why);
  }

  return (
    <form
      className="roles__revoke"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <label className="work__control">
        <span className="type-micro">{t(strings, "access.revoke.reason")}</span>
        <input
          id={`${id}-reason`}
          className="work__field type-body"
          value={reason}
          onChange={(event) => {
            setReason(event.target.value);
          }}
          maxLength={2000}
          required
          // The officer pressed Revoke a moment ago; the field they must fill
          // next is the only reason this form exists.
          // eslint-disable-next-line jsx-a11y/no-autofocus
          autoFocus
        />
      </label>
      <div className="work__actions">
        <button
          type="submit"
          className="work__action type-caption"
          disabled={revoke.isPending || reason.trim() === ""}
        >
          {t(strings, "access.revoke.confirm")}
        </button>
        <button
          type="button"
          className="work__action type-caption"
          onClick={() => {
            setOpen(false);
            revoke.reset();
          }}
        >
          {t(strings, "access.revoke.cancel")}
        </button>
      </div>
      {revoke.isError ? (
        <p className="work__refused type-caption" role="alert">
          {notTranslatable(revoke.error.message) || t(strings, "access.unreachable")}
        </p>
      ) : null}
    </form>
  );
}
