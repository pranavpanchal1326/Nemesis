"use client";

import { useId, useState } from "react";

import { useAnswer, useCitizenClosures, type PendingConfirmation } from "@/lib/api/closures";
import { formatLedgerTime } from "@/lib/i18n/datetime";
import { notTranslatable, t, type Strings } from "@/lib/i18n/strings";

import "./citizen.css";

/**
 * "Was it fixed?" — §21.2, G16, FE-3.
 *
 * The citizen half of the closure loop, and before D1 it existed only as
 * HTTP: the department verified the repair, the window opened, and the person
 * who reported the pothole was never shown the question — so almost every
 * closure auto-confirmed on silence. This is the question, on the page they
 * already open to follow their report.
 *
 * **What silence does is said before they answer**, from the window's own
 * `silence_auto_confirms`. A citizen who is not told that saying nothing
 * counts as agreement has not been asked a fair question (`closures.py`).
 *
 * A "no" asks why, and the reason is optional: somebody standing in front of
 * the same hole needs no words, and requiring them would turn a dispute into
 * a form nobody finishes.
 */
export function ClosureConfirm({
  complaintId,
  strings,
  locale,
}: {
  readonly complaintId: string;
  readonly strings: Strings;
  readonly locale: string;
}) {
  const closures = useCitizenClosures();
  const question = closures.data?.pending?.find((item) => item.complaint_id === complaintId);
  const answer = useAnswer();

  // An answered question leaves `pending` on the refetch; the answer's own
  // result is what is shown in its place, so the screen does not go quiet at
  // the moment the citizen expects to be thanked.
  if (answer.data !== undefined) {
    const sentence =
      answer.data.outcome === "disputed"
        ? "confirm.done.disputed"
        : answer.data.decided_work_order
          ? "confirm.done.closed"
          : "confirm.done.recorded";
    return (
      <section className="confirm" data-state="answered" aria-live="polite">
        <p className="confirm__done type-body">{t(strings, sentence)}</p>
      </section>
    );
  }

  if (question === undefined) return null;

  return (
    <Question
      question={question}
      strings={strings}
      locale={locale}
      sending={answer.isPending}
      refused={answer.isError ? answer.error.message : null}
      onAnswer={(confirmed, reason) => {
        answer.mutate({ confirmationId: question.confirmation_id, confirmed, reason });
      }}
    />
  );
}

function Question({
  question,
  strings,
  locale,
  sending,
  refused,
  onAnswer,
}: {
  readonly question: PendingConfirmation;
  readonly strings: Strings;
  readonly locale: string;
  readonly sending: boolean;
  readonly refused: string | null;
  readonly onAnswer: (confirmed: boolean, reason: string) => void;
}) {
  const id = useId();
  const [disputing, setDisputing] = useState(false);
  const [reason, setReason] = useState("");

  return (
    <section className="confirm" aria-labelledby={`${id}-title`} data-state="open">
      <h2 id={`${id}-title`} className="confirm__title type-heading">
        {t(strings, "confirm.title")}
      </h2>
      <p className="type-body">{t(strings, "confirm.body")}</p>
      <p className="confirm__window type-caption">
        {t(strings, "confirm.until", { time: formatLedgerTime(question.expires_at, locale) })}{" "}
        {t(
          strings,
          question.silence_auto_confirms ? "confirm.silence.closes" : "confirm.silence.open",
        )}
      </p>

      {disputing ? (
        <form
          className="confirm__dispute"
          onSubmit={(event) => {
            event.preventDefault();
            onAnswer(false, reason);
          }}
        >
          <label className="type-caption" htmlFor={`${id}-reason`}>
            {t(strings, "confirm.reason")}
          </label>
          <textarea
            id={`${id}-reason`}
            className="confirm__reason type-body"
            rows={3}
            maxLength={2000}
            value={reason}
            onChange={(event) => {
              setReason(event.target.value);
            }}
          />
          <div className="confirm__actions">
            <button type="submit" className="confirm__button type-caption" disabled={sending}>
              {t(strings, "confirm.sendNo")}
            </button>
            <button
              type="button"
              className="confirm__button confirm__button--quiet type-caption"
              disabled={sending}
              onClick={() => {
                setDisputing(false);
              }}
            >
              {t(strings, "confirm.back")}
            </button>
          </div>
        </form>
      ) : (
        <div className="confirm__actions">
          <button
            type="button"
            className="confirm__button type-caption"
            disabled={sending}
            onClick={() => {
              onAnswer(true, "");
            }}
          >
            {t(strings, "confirm.yes")}
          </button>
          <button
            type="button"
            className="confirm__button type-caption"
            disabled={sending}
            onClick={() => {
              setDisputing(true);
            }}
          >
            {t(strings, "confirm.no")}
          </button>
        </div>
      )}

      <p className="confirm__refused type-caption" role="status" aria-live="polite">
        {refused === null ? null : notTranslatable(refused) || t(strings, "confirm.refused")}
      </p>
    </section>
  );
}
