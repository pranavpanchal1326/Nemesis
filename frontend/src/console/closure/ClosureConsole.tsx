"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useState } from "react";

import type { components } from "@/generated/api";
import { WORK_ORDER_ACTIONS } from "@/generated/enums";
import { readJson, writeJson } from "@/lib/api/bff-client";
import { formatLedgerTime } from "@/lib/i18n/datetime";
import { notTranslatable, plural, t, type Strings } from "@/lib/i18n/strings";
import { realtimeStore } from "@/lib/realtime/store";

import { ConsolePrint } from "../ConsoleShell";
import { shortId, type QueueCard, type QueuePage } from "../work/board";
import { Moves } from "../work/WorkOrderPanel";
import "../work/work.css";
import {
  closedBy,
  conditions,
  evidencePair,
  outcomeSpread,
  score,
  type ClosureRecord,
  type Verification,
} from "./closure";

/**
 * §E19.4 — the closure console. **REAL** since D1: Phase 15's evidence loop.
 *
 * Evidence or nothing. A job reaches this screen when its contractor submits
 * it for verification; the officer compares the before and after photographs
 * (the SSIM delta, computed in-house — ADR-0076), which opens the citizen's
 * confirmation window; and the job closes on a citizen's yes, on silence, or
 * by the department. The screen's one job beyond running that loop is to keep
 * those three endings apart, because §44 says an auto-confirmed closure must
 * never read as a citizen-confirmed one — here, in the API, or in a
 * contractor's rating.
 *
 * The backend enforces every rule shown. This screen renders the rule so it
 * is legible *before* it is hit; it is not the control.
 */

type Detail = components["schemas"]["WorkOrderDetail"];

const LANES = ["pending", "disputed", "closed"] as const;
type Lane = (typeof LANES)[number];

export function ClosureConsole({
  strings,
  locale,
  initial,
}: {
  readonly strings: Strings;
  readonly locale: string;
  readonly initial: Readonly<Record<Lane, QueuePage | null>>;
}) {
  const queryClient = useQueryClient();
  const [openId, setOpenId] = useState<string | null>(
    initial.pending?.items[0]?.work_order_id ?? null,
  );

  // The same rule the board follows: a work-order envelope means this screen
  // is stale, and the server is asked again rather than the copy patched.
  useEffect(() => {
    let seen = realtimeStore.getState().cursor;
    return realtimeStore.subscribe((state) => {
      if (state.cursor <= seen) return;
      const touched = state.recent.some(
        (envelope) => envelope.cursor > seen && envelope.entity_type === "work_order",
      );
      seen = state.cursor;
      if (touched) void queryClient.invalidateQueries({ queryKey: ["closure"] });
    });
  }, [queryClient]);

  return (
    <div className="closure">
      <p className="work__why type-caption">{t(strings, "closure.enforced")}</p>
      <div className="closure__layout">
        <nav className="closure__lanes" aria-label={t(strings, "closure.lanes")}>
          {LANES.map((lane) => (
            <LaneList
              key={lane}
              lane={lane}
              strings={strings}
              initial={initial[lane]}
              openId={openId}
              onOpen={setOpenId}
            />
          ))}
        </nav>
        {openId === null ? (
          <p className="type-caption">{t(strings, "closure.pick")}</p>
        ) : (
          <ClosureRecordView key={openId} workOrderId={openId} strings={strings} locale={locale} />
        )}
      </div>
    </div>
  );
}

function LaneList({
  lane,
  strings,
  initial,
  openId,
  onOpen,
}: {
  readonly lane: Lane;
  readonly strings: Strings;
  readonly initial: QueuePage | null;
  readonly openId: string | null;
  readonly onOpen: (id: string) => void;
}) {
  const status = lane === "pending" ? "pending_verification" : lane;
  const read = useQuery({
    queryKey: ["closure", "lane", lane],
    queryFn: () =>
      readJson<QueuePage>(
        `/api/work/orders?status=${status}&sort=sla&limit=50${lane === "closed" ? "&include_closed=true" : ""}`,
      ),
    ...(initial === null ? {} : { initialData: initial }),
  });
  const items: readonly QueueCard[] = read.data?.items ?? [];

  return (
    <section className="closure__lane">
      <h2 className="type-micro">
        {t(strings, `closure.lane.${lane}`)}{" "}
        <span className="type-mono-data">{String(read.data?.total ?? 0)}</span>
      </h2>
      {read.isError ? (
        <p className="work__refused type-caption">{t(strings, "board.unreadable")}</p>
      ) : items.length === 0 ? (
        <p className="work__empty type-caption">{t(strings, `closure.lane.${lane}.empty`)}</p>
      ) : (
        <ul className="work__cards">
          {items.map((card) => (
            <li key={card.work_order_id}>
              <button
                type="button"
                className="closure__item type-caption"
                aria-current={openId === card.work_order_id ? "true" : undefined}
                onClick={() => {
                  onOpen(card.work_order_id);
                }}
              >
                <span>
                  {notTranslatable(card.category ?? t(strings, "board.card.uncategorised"))}
                </span>
                <span className="work__card-meta type-micro">
                  {notTranslatable(`${shortId(card.work_order_id)} · ${card.ward ?? "—"}`)}
                  {" · "}
                  {t(strings, "board.card.reports", { count: card.report_count })}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function ClosureRecordView({
  workOrderId,
  strings,
  locale,
}: {
  readonly workOrderId: string;
  readonly strings: Strings;
  readonly locale: string;
}) {
  const detail = useQuery({
    queryKey: ["closure", "detail", workOrderId],
    queryFn: () => readJson<Detail>(`/api/work/orders/${workOrderId}`),
  });
  const record = useQuery({
    queryKey: ["closure", "record", workOrderId],
    queryFn: () => readJson<ClosureRecord>(`/api/work/orders/${workOrderId}/closure`),
  });

  if (detail.isError || record.isError) {
    return (
      <p className="work__refused type-caption">
        {notTranslatable((detail.error ?? record.error)?.message ?? "") ||
          t(strings, "closure.unreadable")}
      </p>
    );
  }
  if (detail.data === undefined || record.data === undefined) {
    return <p className="type-caption">{t(strings, "panel.reading")}</p>;
  }

  return <RecordBody detail={detail.data} record={record.data} strings={strings} locale={locale} />;
}

function RecordBody({
  detail,
  record,
  strings,
  locale,
}: {
  readonly detail: Detail;
  readonly record: ClosureRecord;
  readonly strings: Strings;
  readonly locale: string;
}) {
  const id = useId();
  const pair = evidencePair(detail.milestones);
  const met = conditions(record, pair);
  const by = closedBy(record);
  const card = detail.card;
  const moves = WORK_ORDER_ACTIONS.filter(
    (action) =>
      action !== "assign" &&
      action !== "submit_for_verification" &&
      card.available_actions.includes(action),
  );

  return (
    <div className="closure__record">
      <ConsolePrint title={t(strings, "closure.record", { id: shortId(card.work_order_id) })}>
        {/*
          Who closed it, first and in words. Three distinct sentences, and a
          distinct mark for each, so the difference survives a grayscale print
          and a screen reader — never one "Closed" with a footnote.
        */}
        <p className="closure__by type-body" data-closed-by={by}>
          <span aria-hidden="true" className="closure__by-mark type-mono-data">
            {BY_MARK[by]}
          </span>
          {t(strings, `closure.by.${by}`)}
        </p>
        {by === "auto_unconfirmed" ? (
          <p className="work__why type-caption">{t(strings, "closure.by.auto_unconfirmed.why")}</p>
        ) : null}

        <ul className="closure__conditions" id={`${id}-conditions`}>
          {met.map((condition) => (
            <li
              key={condition.key}
              className="closure__condition"
              data-met={condition.met ? "true" : "false"}
            >
              <span aria-hidden="true" className="closure__condition-mark type-mono-data">
                {condition.met ? "✓" : "—"}
              </span>
              <span className="type-caption">
                {t(strings, `closure.condition.${condition.key}`)}
                <span className="work__hidden">
                  {" "}
                  {t(strings, condition.met ? "closure.met" : "closure.unmetOne")}
                </span>
              </span>
            </li>
          ))}
        </ul>
        <p className="type-caption">
          {t(strings, "closure.unmet", {
            met: met.filter((condition) => condition.met).length,
            total: met.length,
          })}
        </p>
      </ConsolePrint>

      <ConsolePrint title={t(strings, "closure.evidence")}>
        <dl className="work__facts">
          <dt className="type-micro">{t(strings, "closure.before")}</dt>
          <dd className="type-mono-data">
            {pair.before === null
              ? t(strings, "closure.missing")
              : notTranslatable(`sha256 ${pair.before.slice(0, 16)}…`)}
          </dd>
          <dt className="type-micro">{t(strings, "closure.after")}</dt>
          <dd className="type-mono-data">
            {pair.after === null
              ? t(strings, "closure.missing")
              : notTranslatable(`sha256 ${pair.after.slice(0, 16)}…`)}
          </dd>
          <dt className="type-micro">{t(strings, "closure.ssim")}</dt>
          <dd className="type-mono-data">
            {record.ssim_score === null
              ? t(strings, "closure.notRun")
              : t(strings, "closure.ssim.against", {
                  score: score(record.ssim_score),
                  threshold: score(record.ssim_threshold),
                  verdict: t(
                    strings,
                    record.ssim_passed === true ? "closure.ssim.passed" : "closure.ssim.failed",
                  ),
                })}
          </dd>
          <dt className="type-micro">{t(strings, "closure.phash")}</dt>
          <dd className="type-mono-data">
            {record.perceptual_hash_distance === null
              ? "—"
              : t(strings, "closure.phash.value", {
                  distance: record.perceptual_hash_distance,
                  verdict: t(
                    strings,
                    record.perceptual_hash_matched === true
                      ? "closure.phash.matched"
                      : "closure.phash.distinct",
                  ),
                })}
          </dd>
          {record.verified_at === null ? null : (
            <>
              <dt className="type-micro">{t(strings, "closure.verifiedAt")}</dt>
              <dd className="type-caption">{formatLedgerTime(record.verified_at, locale)}</dd>
            </>
          )}
        </dl>
        <p className="work__why type-caption">{t(strings, "closure.ssim.method")}</p>

        {card.status === "pending_verification" ? (
          <Verify workOrderId={card.work_order_id} pair={pair} strings={strings} />
        ) : null}
      </ConsolePrint>

      <ConsolePrint title={t(strings, "closure.citizens")}>
        {record.confirmation_requested_at === null ? (
          <p className="type-caption">{t(strings, "closure.notAsked")}</p>
        ) : (
          <>
            <p className="type-caption">
              {t(strings, "closure.asked", {
                count: record.reporters_asked,
                time: formatLedgerTime(record.confirmation_requested_at, locale),
                hours: record.confirmation_window_hours ?? "—",
              })}
            </p>
            <table className="work__table">
              <thead>
                <tr>
                  <th scope="col" className="type-micro">
                    {t(strings, "closure.outcome")}
                  </th>
                  <th scope="col" className="type-micro">
                    {t(strings, "closure.reporters")}
                  </th>
                </tr>
              </thead>
              <tbody>
                {outcomeSpread(record).map(({ outcome, count }) => (
                  <tr key={outcome}>
                    <th scope="row" className="type-caption">
                      {t(strings, `closure.outcome.${outcome}`)}
                    </th>
                    <td className="type-mono-data">{String(count)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        )}
        {record.disputed_at === null ? null : (
          <p className="work__warning type-caption">
            {t(strings, "closure.disputed", {
              time: formatLedgerTime(record.disputed_at, locale),
              reason: record.dispute_reason ?? t(strings, "closure.noReason"),
            })}
          </p>
        )}
        {record.closed_at === null ? null : (
          <p className="type-caption">
            {t(strings, "closure.closedAt", { time: formatLedgerTime(record.closed_at, locale) })}
          </p>
        )}
      </ConsolePrint>

      {moves.length === 0 ? null : (
        <Moves workOrderId={card.work_order_id} actions={moves} strings={strings} />
      )}
    </div>
  );
}

/** One mark per ending, distinct in shape, so the three never collapse. */
const BY_MARK: Record<ReturnType<typeof closedBy>, string> = {
  citizen_confirmed: "✓",
  auto_unconfirmed: "◌",
  department_closed: "■",
  pending: "…",
  open: "—",
};

function Verify({
  workOrderId,
  pair,
  strings,
}: {
  readonly workOrderId: string;
  readonly pair: ReturnType<typeof evidencePair>;
  readonly strings: Strings;
}) {
  const id = useId();
  const queryClient = useQueryClient();
  const ready = pair.before !== null && pair.after !== null;

  const verify = useMutation({
    mutationFn: () =>
      writeJson<Verification>(`/api/work/orders/${workOrderId}/verification`, {
        before_media_sha256: pair.before,
        after_media_sha256: pair.after,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["closure"] });
      void queryClient.invalidateQueries({ queryKey: ["work"] });
    },
  });
  const result = verify.data;

  return (
    <div className="work__section">
      <button
        type="button"
        className="work__action type-caption"
        disabled={!ready || verify.isPending}
        aria-describedby={ready ? undefined : `${id}-why`}
        onClick={() => {
          verify.mutate();
        }}
      >
        {t(strings, "closure.verify")}
      </button>
      {ready ? null : (
        <p id={`${id}-why`} className="work__why type-caption">
          {t(strings, "closure.verify.needsPair")}
        </p>
      )}

      <div role="status" aria-live="polite">
        {verify.isError ? (
          <p className="work__refused type-caption">
            {notTranslatable(verify.error.message) || t(strings, "board.refused")}
          </p>
        ) : null}
        {result === undefined ? null : (
          <div className="closure__result" data-passed={result.passed ? "true" : "false"}>
            <p className="type-body">
              {t(strings, result.passed ? "closure.result.passed" : "closure.result.failed")}
            </p>
            {result.failure_reason === null ? null : (
              <p className="work__warning type-caption">
                {t(strings, `closure.failure.${result.failure_reason}`)}
              </p>
            )}
            <p className="type-mono-data">
              {t(strings, "closure.result.scores", {
                region: score(result.ssim_score),
                mean: score(result.ssim_frame_mean),
                threshold: score(result.ssim_threshold),
                regions: result.comparison_regions,
              })}
            </p>
            {result.passed ? (
              <p className="type-caption">
                {plural(strings, "closure.result.asked", result.reporters_asked, {
                  count: result.reporters_asked,
                  hours: result.confirmation_window_hours ?? "—",
                  resolved: result.resolved_complaints,
                })}
              </p>
            ) : null}
            <p className="work__why type-caption">
              {t(strings, "closure.result.policy", { version: result.policy_version })}
            </p>
          </div>
        )}
      </div>
    </div>
  );
}
