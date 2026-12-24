"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "@/lib/api/complaints";
import { EVIDENCE_STAGES, fetchFieldJobs, type FieldJob, type FieldJobs } from "@/lib/api/field";
import { formatLedgerTime } from "@/lib/i18n/datetime";
import { notTranslatable, plural, t, type Strings } from "@/lib/i18n/strings";
import { drain, evidenceOf, subscribeToQueue, type QueuedSubmission } from "@/lib/offline/queue";

import type { Here } from "./here";
import { JobPhoto } from "./JobPhoto";
import { metresBetween, photoState, savedJobs, saveJobs, stillChecking } from "./job-list";

/**
 * The job list — §E21, ADR-0083.
 *
 * > **Three jobs on a list**, a large camera button, offline queue with visible
 * > per-item state. … Field staff **never see a kanban**.
 *
 * **Three, and never a board.** It is a design decision rather than a screen
 * size: a kanban asks somebody to *manage* their work, and a person standing in
 * a back lane with one glove off needs to be told what to do next. The server
 * chooses the three and their order, and says how many more there are.
 *
 * **Each job takes its own photographs**, so nobody has to say afterwards which
 * job a picture was of. What a stage says is never more than is true: on this
 * phone, being checked, or on the job.
 *
 * **It opens in a basement.** The last list is kept on the phone and shown with
 * its age, and a photograph taken against it waits in the outbox. Nothing here
 * is rendered by the server, because the service worker caches that page.
 */

/** How often a list with a photograph still being checked is read again. */
const CHECKING_MS = 5_000;

type Trouble =
  | { readonly kind: "signed-out" }
  | { readonly kind: "refused"; readonly sentence: string }
  | { readonly kind: "unreachable" };

export function Jobs({
  strings,
  locale,
  here,
}: {
  readonly strings: Strings;
  readonly locale: string;
  readonly here: Here | null;
}) {
  const [online, setOnline] = useState(true);
  const [jobs, setJobs] = useState<FieldJobs | null>(null);
  const [trouble, setTrouble] = useState<Trouble | null>(null);
  const [rows, setRows] = useState<readonly QueuedSubmission[]>([]);

  const read = useCallback(async () => {
    try {
      const fresh = await fetchFieldJobs();
      saveJobs(fresh);
      setJobs(fresh);
      setTrouble(null);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        saveJobs(null);
        setJobs(null);
        setTrouble({ kind: "signed-out" });
      } else if (error instanceof ApiError && !error.retriable) {
        saveJobs(null);
        setJobs(null);
        setTrouble({ kind: "refused", sentence: error.message });
      } else {
        // No signal, or the city's service is down. Neither says anything
        // about the list, so the one this phone has stays up.
        setJobs((shown) => shown ?? savedJobs());
        setTrouble({ kind: "unreachable" });
      }
    }
  }, []);

  useEffect(() => {
    const look = (): void => {
      setOnline(navigator.onLine);
      if (document.visibilityState === "visible") void read();
    };
    look();
    window.addEventListener("online", look);
    window.addEventListener("offline", look);
    document.addEventListener("visibilitychange", look);
    return () => {
      window.removeEventListener("online", look);
      window.removeEventListener("offline", look);
      document.removeEventListener("visibilitychange", look);
    };
  }, [read]);

  useEffect(() => subscribeToQueue(setRows), []);

  // A photograph that has just gone changes what the list says about its job.
  const sent = rows.filter((row) => row.state === "sent" && evidenceOf(row) !== null).length;
  const seen = useRef(0);
  useEffect(() => {
    if (sent > seen.current) void read();
    seen.current = sent;
  }, [sent, read]);

  // Somebody signed in: what was waiting for them can go.
  const person = jobs?.crew_member_id ?? null;
  const signedIn = trouble === null && person !== null;
  useEffect(() => {
    if (signedIn) void drain();
  }, [signedIn, person]);

  const checking = stillChecking(jobs, rows);
  useEffect(() => {
    if (!checking) return;
    const timer = setInterval(() => {
      if (document.visibilityState === "visible") void read();
    }, CHECKING_MS);
    return () => {
      clearInterval(timer);
    };
  }, [checking, read]);

  const more = jobs === null ? 0 : jobs.total - jobs.items.length;

  return (
    <section className="jobs" aria-labelledby="field-jobs">
      <h2 id="field-jobs" className="type-title">
        {t(strings, "field.jobs.title")}
      </h2>

      {/* The connection, stated. Not a toast and not an error: §E17.1's
          *"offline is not an error state"* applies with more force here, where
          being offline is the expected condition rather than the exception. */}
      <p className="jobs__link type-caption" data-online={String(online)}>
        {t(strings, online ? "field.online" : "field.offline")}
      </p>

      {trouble?.kind === "signed-out" ? (
        <div className="jobs__notice">
          <p className="type-body">{t(strings, "field.jobs.signedOut")}</p>
          <Link className="jobs__sign-in type-heading" href="/sign-in?to=field" prefetch={false}>
            {t(strings, "field.jobs.signIn")}
          </Link>
        </div>
      ) : null}

      {trouble?.kind === "refused" ? (
        <p className="jobs__notice type-body">{notTranslatable(trouble.sentence)}</p>
      ) : null}

      {trouble?.kind === "unreachable" ? (
        <p className="jobs__notice type-body">
          {jobs === null
            ? t(strings, "field.jobs.unreachable")
            : t(strings, "field.jobs.saved", { when: formatLedgerTime(jobs.as_of, locale) })}
        </p>
      ) : null}

      {jobs === null && trouble === null ? (
        <p className="type-body">{t(strings, "field.jobs.loading")}</p>
      ) : null}

      {jobs !== null && jobs.items.length === 0 ? (
        <p className="type-body">{t(strings, "field.jobs.none")}</p>
      ) : null}

      {jobs === null || jobs.items.length === 0 ? null : (
        <ol className="jobs__list">
          {jobs.items.map((job) => (
            <Job
              key={job.work_order_id}
              job={job}
              takenBy={jobs.crew_member_id}
              rows={rows}
              here={here}
              strings={strings}
              locale={locale}
            />
          ))}
        </ol>
      )}

      {more > 0 ? (
        <p className="type-caption">{plural(strings, "field.jobs.more", more, { count: more })}</p>
      ) : null}
    </section>
  );
}

function Job({
  job,
  takenBy,
  rows,
  here,
  strings,
  locale,
}: {
  readonly job: FieldJob;
  readonly takenBy: string;
  readonly rows: readonly QueuedSubmission[];
  readonly here: Here | null;
  readonly strings: Strings;
  readonly locale: string;
}) {
  const heading = `field-job-${job.work_order_id}`;
  return (
    <li className="jobs__job" data-overdue={String(job.overdue)}>
      <h3 id={heading} className="type-heading">
        {job.category === null
          ? t(strings, "field.jobs.uncategorised")
          : notTranslatable(job.category)}
        {job.ward === null ? null : <> · {notTranslatable(job.ward)}</>}
      </h3>

      {/* The number somebody reads out on the phone to the office. */}
      <p className="jobs__facts type-mono-data">{notTranslatable(job.work_order_id.slice(0, 8))}</p>
      {here === null ? null : (
        <p className="jobs__facts type-body">{distance(metresBetween(here, job), strings)}</p>
      )}
      {job.sla_deadline === null ? null : (
        <p className="jobs__due type-body">
          {t(strings, job.overdue ? "field.jobs.overdue" : "field.jobs.due", {
            when: formatLedgerTime(job.sla_deadline, locale),
          })}
        </p>
      )}

      {EVIDENCE_STAGES.map((stage) => (
        <JobPhoto
          key={stage}
          workOrderId={job.work_order_id}
          stage={stage}
          takenBy={takenBy}
          state={photoState(job, stage, rows)}
          describedBy={heading}
          strings={strings}
        />
      ))}
    </li>
  );
}

function distance(metres: number, strings: Strings) {
  return metres < 1_000
    ? t(strings, "field.jobs.metres", { metres: Math.round(metres / 10) * 10 })
    : t(strings, "field.jobs.kilometres", { kilometres: (metres / 1_000).toFixed(1) });
}
