"use client";

import { useMarkRead, useCitizenClosures, type CitizenMessage } from "@/lib/api/closures";
import { formatLedgerTime } from "@/lib/i18n/datetime";
import { plural, t, type Strings } from "@/lib/i18n/strings";

import "./citizen.css";

/**
 * The in-app inbox and the streak — §21.1, §21.3, G16, FE-3.
 *
 * **The inbox is §21.1's guaranteed last hop**: SMS and push may not reach a
 * phone, and the in-app message always exists. The backend sends a `kind` and
 * a body of ids, never a sentence (§19: the browser owns the words), so a
 * message persisted in English stays readable after the citizen switches to
 * Marathi. An unknown kind is shown with a neutral sentence rather than hidden.
 *
 * **The streak counts only closures a citizen confirmed.** Auto-confirmed
 * closures are reported beside it and do not count — the upstream's rule
 * (`StreakResponse`), stated on the screen so the number is not mistaken for
 * "jobs that closed". It is shown only once `displayable`, the threshold the
 * upstream sets so a streak of one is not presented as an achievement.
 */

const KNOWN_KINDS = new Set([
  "closure.verified",
  "closure.confirmed",
  "closure.auto_confirmed",
  "closure.disputed",
]);

export function ClosureInbox({
  strings,
  locale,
}: {
  readonly strings: Strings;
  readonly locale: string;
}) {
  const closures = useCitizenClosures();
  const markRead = useMarkRead();
  const messages = closures.data?.messages ?? null;
  const streak = closures.data?.streak ?? null;

  if (closures.data === undefined) return null;

  return (
    <section className="inbox" aria-labelledby="citizen-inbox-title">
      <h2 id="citizen-inbox-title" className="inbox__title type-micro">
        {t(strings, "inbox.title")}
        {messages !== null && messages.unread > 0 ? (
          <span className="inbox__unread type-caption">
            {" "}
            {plural(strings, "inbox.unread", messages.unread, { count: messages.unread })}
          </span>
        ) : null}
      </h2>

      {messages === null ? (
        <p className="inbox__note type-caption">{t(strings, "inbox.unreadable")}</p>
      ) : messages.messages.length === 0 ? (
        <p className="inbox__note type-caption">{t(strings, "inbox.empty")}</p>
      ) : (
        <ul className="inbox__list">
          {messages.messages.map((message) => (
            <Message
              key={message.notification_id}
              message={message}
              strings={strings}
              locale={locale}
              onRead={() => {
                markRead.mutate(message.notification_id);
              }}
              reading={markRead.isPending && markRead.variables === message.notification_id}
            />
          ))}
        </ul>
      )}

      {streak === null ? null : (
        <div className="inbox__streak">
          {streak.displayable ? (
            <p className="type-body">
              {plural(strings, "streak.count", streak.streak, { count: streak.streak })}
            </p>
          ) : null}
          {streak.auto_confirmed_closures === 0 ? null : (
            <p className="inbox__note type-caption">
              {plural(strings, "streak.auto", streak.auto_confirmed_closures, {
                count: streak.auto_confirmed_closures,
              })}
            </p>
          )}
        </div>
      )}
    </section>
  );
}

function Message({
  message,
  strings,
  locale,
  onRead,
  reading,
}: {
  readonly message: CitizenMessage;
  readonly strings: Strings;
  readonly locale: string;
  readonly onRead: () => void;
  readonly reading: boolean;
}) {
  const unread = message.read_at === null;
  const key = KNOWN_KINDS.has(message.kind) ? `inbox.kind.${message.kind}` : "inbox.kind.other";

  return (
    <li className="inbox__message" data-unread={unread ? "true" : "false"}>
      <p className="type-body">{t(strings, key)}</p>
      <p className="inbox__note type-caption">
        {formatLedgerTime(message.created_at, locale)}
        {" · "}
        {t(strings, channelKey(message.delivered_channel))}
      </p>
      {unread ? (
        <button
          type="button"
          className="confirm__button confirm__button--quiet type-caption"
          disabled={reading}
          onClick={onRead}
        >
          {t(strings, "inbox.markRead")}
        </button>
      ) : null}
    </li>
  );
}

/**
 * Which hop carried a message — `NotificationChannel`. `null` means the chain
 * has not run, which is said as that rather than implying a text message that
 * was never sent (`CitizenMessage.delivered_channel`).
 */
function channelKey(channel: string | null): string {
  if (channel === "push" || channel === "sms" || channel === "in_app") {
    return `inbox.channel.${channel}`;
  }
  return "inbox.channel.pending";
}
