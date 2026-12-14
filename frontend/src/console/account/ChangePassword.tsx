"use client";

import { useMutation } from "@tanstack/react-query";
import { useId, useState } from "react";

import { writeJson } from "@/lib/api/bff-client";
import { notTranslatable, t, type Strings } from "@/lib/i18n/strings";

/**
 * Change your own password — ADR-0079's follow-up.
 *
 * Three fields, and the third is not ceremony: the new password is typed
 * blind, and a mismatch caught here is a lock-out that never happens. The
 * length and composition rules are **not** restated in this form; they are
 * the upstream's policy, and its refusal (a 422 whose detail is the policy
 * sentence) is shown verbatim. A copy of the rule here would be the one that
 * goes stale.
 *
 * On success the other sessions of this user are signed out by the upstream,
 * and the message says so — an officer who changed a password because a
 * phone went missing needs to know the phone is signed out, not to assume it.
 *
 * The fields are cleared after every attempt, successful or not. Nothing
 * typed here outlives the request that carried it.
 */
export function ChangePassword({
  strings,
  mustChange,
}: {
  readonly strings: Strings;
  /** The sign-in told us this account's password is temporary. */
  readonly mustChange: boolean;
}) {
  const id = useId();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [problem, setProblem] = useState<"mismatch" | "same" | "empty" | null>(null);

  const change = useMutation({
    mutationFn: (body: { current_password: string; new_password: string }) =>
      writeJson<null>("/api/session/password", body),
    onSettled: () => {
      setCurrent("");
      setNext("");
      setAgain("");
    },
  });

  function submit() {
    change.reset();
    const found =
      current === "" || next === ""
        ? "empty"
        : next !== again
          ? "mismatch"
          : next === current
            ? "same"
            : null;
    setProblem(found);
    if (found !== null) return;
    change.mutate({ current_password: current, new_password: next });
  }

  return (
    <section className="work__section" aria-labelledby={`${id}-title`}>
      <h2 id={`${id}-title`} className="type-heading">
        {t(strings, "account.password")}
      </h2>

      {mustChange && !change.isSuccess ? (
        <p className="work__warning type-caption" role="status">
          {t(strings, "account.must")}
        </p>
      ) : null}

      <p className="work__why type-caption">{t(strings, "account.password.why")}</p>

      <form
        className="account__form"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
        noValidate
      >
        <label className="work__control">
          <span className="type-micro">{t(strings, "account.current")}</span>
          <input
            type="password"
            className="work__field type-body"
            autoComplete="current-password"
            value={current}
            onChange={(event) => {
              setCurrent(event.target.value);
            }}
            maxLength={1024}
            required
          />
        </label>
        <label className="work__control">
          <span className="type-micro">{t(strings, "account.new")}</span>
          <input
            type="password"
            className="work__field type-body"
            autoComplete="new-password"
            value={next}
            onChange={(event) => {
              setNext(event.target.value);
            }}
            maxLength={1024}
            required
          />
        </label>
        <label className="work__control">
          <span className="type-micro">{t(strings, "account.again")}</span>
          <input
            type="password"
            className="work__field type-body"
            autoComplete="new-password"
            value={again}
            onChange={(event) => {
              setAgain(event.target.value);
            }}
            maxLength={1024}
            aria-invalid={problem === "mismatch" ? true : undefined}
            required
          />
        </label>
        <div className="work__actions">
          <button type="submit" className="work__action type-caption" disabled={change.isPending}>
            {t(strings, "account.submit")}
          </button>
        </div>
      </form>

      <div aria-live="polite">
        {problem === null ? null : (
          <p className="work__refused type-caption">{t(strings, `account.problem.${problem}`)}</p>
        )}
        {change.isError ? (
          <p className="work__refused type-caption">
            {notTranslatable(change.error.message) || t(strings, "account.unreachable")}
          </p>
        ) : null}
        {change.isSuccess ? <p className="type-caption">{t(strings, "account.done")}</p> : null}
      </div>
    </section>
  );
}
