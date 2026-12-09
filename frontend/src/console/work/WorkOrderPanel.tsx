"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";

import { WorkOrderChip } from "@/components/StatusChip";
import type { components } from "@/generated/api";
import {
  WORK_ORDER_ACTIONS,
  WORK_ORDER_STATUSES,
  type WorkOrderAction,
  type WorkOrderStatus,
} from "@/generated/enums";
import { readJson, writeJson } from "@/lib/api/bff-client";
import { formatLedgerTime } from "@/lib/i18n/datetime";
import { notTranslatable, t, type Strings } from "@/lib/i18n/strings";

import { needsReason, shortId } from "./board";

/**
 * One work order, opened from the board — §E19.3.
 *
 * Four things an officer does to a job, in the order they usually happen:
 * move it, assign it, budget it, read what has happened to it. Each section
 * is shown only when the card's `available_actions` (or its state) make it
 * meaningful, and each write invalidates the board so the card moves column
 * behind the panel.
 *
 * **The candidate list is the upstream's ranking, unedited.** §15.3's argument
 * is that the assigner is shown the ranked list and the concentration pattern
 * *at the moment of the decision*, and that choosing someone other than the
 * first is allowed and recorded (`selection_rank`). So the list is in rank
 * order, every row can be chosen, and none is pre-selected.
 */

type Detail = components["schemas"]["WorkOrderDetail"];
type Candidates = components["schemas"]["CandidateList"];
type Transition = components["schemas"]["TransitionResponse"];
type Assigned = components["schemas"]["AssignResponse"];
type Budgeted = components["schemas"]["BudgetResponse"];

export function WorkOrderPanel({
  workOrderId,
  strings,
  locale,
  onClose,
}: {
  readonly workOrderId: string;
  readonly strings: Strings;
  readonly locale: string;
  readonly onClose: () => void;
}) {
  const id = useId();
  const detail = useQuery({
    queryKey: ["work", "order", workOrderId],
    queryFn: () => readJson<Detail>(`/api/work/orders/${workOrderId}`),
  });

  return (
    <aside className="work__panel" aria-labelledby={`${id}-title`}>
      <header className="work__panel-head">
        <h2 id={`${id}-title`} className="type-heading">
          {t(strings, "panel.title", { id: shortId(workOrderId) })}
        </h2>
        <button type="button" className="work__action type-caption" onClick={onClose}>
          {t(strings, "panel.close")}
        </button>
      </header>

      {detail.isError ? (
        <p className="work__refused type-caption">
          {notTranslatable(detail.error.message) || t(strings, "panel.unreadable")}
        </p>
      ) : detail.data === undefined ? (
        <p className="type-caption">{t(strings, "panel.reading")}</p>
      ) : (
        <PanelBody detail={detail.data} strings={strings} locale={locale} />
      )}
    </aside>
  );
}

function PanelBody({
  detail,
  strings,
  locale,
}: {
  readonly detail: Detail;
  readonly strings: Strings;
  readonly locale: string;
}) {
  const card = detail.card;
  const status = asStatus(card.status);
  const actions = WORK_ORDER_ACTIONS.filter(
    (action) => action !== "assign" && card.available_actions.includes(action),
  );
  const canAssign = card.available_actions.includes("assign");

  return (
    <>
      <dl className="work__facts">
        <dt className="type-micro">{t(strings, "panel.status")}</dt>
        <dd>
          <WorkOrderChip status={status} strings={strings} />
        </dd>
        <dt className="type-micro">{t(strings, "panel.category")}</dt>
        <dd className="type-caption">{notTranslatable(card.category ?? "—")}</dd>
        <dt className="type-micro">{t(strings, "panel.ward")}</dt>
        <dd className="type-caption">{notTranslatable(card.ward ?? "—")}</dd>
        <dt className="type-micro">{t(strings, "panel.department")}</dt>
        <dd className="type-mono-data">{notTranslatable(card.department_code ?? "—")}</dd>
        <dt className="type-micro">{t(strings, "panel.reports")}</dt>
        <dd className="type-mono-data">{String(card.report_count)}</dd>
        <dt className="type-micro">{t(strings, "panel.firstReported")}</dt>
        <dd className="type-caption">{formatLedgerTime(card.first_reported, locale)}</dd>
        <dt className="type-micro">{t(strings, "panel.deadline")}</dt>
        <dd className="type-caption" data-overdue={card.overdue ? "true" : "false"}>
          {card.sla_deadline === null
            ? t(strings, "board.card.noDeadline")
            : formatLedgerTime(card.sla_deadline, locale)}
          {card.overdue ? ` · ${t(strings, "panel.overdue")}` : ""}
        </dd>
        {card.sla_escalated_at === null ? null : (
          <>
            <dt className="type-micro">{t(strings, "panel.escalated")}</dt>
            <dd className="type-caption">{formatLedgerTime(card.sla_escalated_at, locale)}</dd>
          </>
        )}
        <dt className="type-micro">{t(strings, "panel.assignee")}</dt>
        <dd className="type-caption">
          {card.assigned_to_id === null
            ? t(strings, "board.card.unassigned")
            : t(strings, "panel.assignee.value", {
                kind: t(
                  strings,
                  `board.card.${card.assigned_to_type === "staff" ? "staff" : "contractor"}`,
                ),
                id: shortId(card.assigned_to_id),
              })}
        </dd>
        <dt className="type-micro">{t(strings, "panel.budgeted")}</dt>
        <dd className="type-mono-data">
          {notTranslatable(
            card.budgeted_cost === null
              ? "—"
              : `${card.budgeted_cost} ${detail.budget_currency ?? ""}`.trim(),
          )}
        </dd>
        {detail.spend_deviation_fraction === null ? null : (
          <>
            <dt className="type-micro">{t(strings, "panel.deviation")}</dt>
            <dd
              className="type-mono-data"
              data-flag={detail.spend_within_tolerance === false ? "over" : undefined}
            >
              {notTranslatable(`${(detail.spend_deviation_fraction * 100).toFixed(1)}%`)}
              {detail.spend_within_tolerance === false
                ? ` · ${t(strings, "panel.deviation.over")}`
                : ""}
            </dd>
          </>
        )}
      </dl>

      {actions.length === 0 ? null : (
        <Moves workOrderId={card.work_order_id} actions={actions} strings={strings} />
      )}
      {canAssign ? <Assign workOrderId={card.work_order_id} strings={strings} /> : null}
      {status === "closed" ? null : (
        <Budget
          workOrderId={card.work_order_id}
          strings={strings}
          rateCard={detail.rate_card_version}
        />
      )}

      <section className="work__section">
        <h3 className="type-micro">{t(strings, "panel.milestones")}</h3>
        {detail.milestones.length === 0 ? (
          <p className="type-caption">{t(strings, "panel.milestones.none")}</p>
        ) : (
          <ul className="work__trail">
            {detail.milestones.map((milestone, index) => (
              <li key={index} className="type-caption">
                <span className="type-mono-data">
                  {notTranslatable(
                    typeof milestone["stage"] === "string" ? milestone["stage"] : "—",
                  )}
                </span>{" "}
                {typeof milestone["media_sha256"] === "string"
                  ? notTranslatable(`sha256 ${milestone["media_sha256"].slice(0, 12)}…`)
                  : t(strings, "panel.milestones.noMedia")}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="work__section">
        <h3 className="type-micro">{t(strings, "panel.trail")}</h3>
        <ol className="work__trail">
          {detail.trail.map((entry) => (
            <li key={entry.sequence} className="type-caption">
              <span className="type-mono-data">{String(entry.sequence)}</span>{" "}
              {notTranslatable(entry.event_type)} · {formatLedgerTime(entry.occurred_at, locale)}
            </li>
          ))}
        </ol>
        <p className="work__why type-caption">
          {t(strings, "panel.chainHead", {
            sequence: detail.chain_sequence,
            hash: detail.chain_head_hash.slice(0, 12),
          })}
        </p>
      </section>
    </>
  );
}

export function Moves({
  workOrderId,
  actions,
  strings,
}: {
  readonly workOrderId: string;
  readonly actions: readonly WorkOrderAction[];
  readonly strings: Strings;
}) {
  const id = useId();
  const queryClient = useQueryClient();
  const [reason, setReason] = useState("");

  const move = useMutation({
    mutationFn: (action: WorkOrderAction) =>
      writeJson<Transition>(`/api/work/orders/${workOrderId}/transitions`, {
        action,
        ...(reason.trim() === "" ? {} : { reason: reason.trim() }),
      }),
    onSuccess: () => {
      setReason("");
      void queryClient.invalidateQueries({ queryKey: ["work"] });
    },
  });

  return (
    <section className="work__section">
      <h3 className="type-micro">{t(strings, "panel.move")}</h3>
      <label className="type-caption" htmlFor={`${id}-reason`}>
        {t(strings, "board.bulk.reason")}
      </label>
      <textarea
        id={`${id}-reason`}
        className="work__field type-body"
        rows={2}
        maxLength={2000}
        value={reason}
        onChange={(event) => {
          setReason(event.target.value);
        }}
      />
      <div className="work__actions">
        {actions.map((action) => {
          const blocked = needsReason(action) && reason.trim() === "";
          return (
            <button
              key={action}
              type="button"
              className="work__action type-caption"
              disabled={move.isPending || blocked}
              aria-describedby={blocked ? `${id}-needs` : undefined}
              onClick={() => {
                move.mutate(action);
              }}
            >
              {t(strings, `action.${action}`)}
            </button>
          );
        })}
      </div>
      <p id={`${id}-needs`} className="work__why type-caption">
        {t(strings, "board.bulk.reasonNeeded")}
      </p>
      <p className="type-caption" role="status" aria-live="polite">
        {move.isError
          ? notTranslatable(move.error.message) || t(strings, "board.refused")
          : move.data === undefined
            ? null
            : t(strings, "panel.moved", {
                status: t(strings, `workOrder.${move.data.to_status}`),
              })}
      </p>
    </section>
  );
}

function Assign({
  workOrderId,
  strings,
}: {
  readonly workOrderId: string;
  readonly strings: Strings;
}) {
  const queryClient = useQueryClient();
  const candidates = useQuery({
    queryKey: ["work", "candidates", workOrderId],
    queryFn: () => readJson<Candidates>(`/api/work/orders/${workOrderId}/candidates`),
  });

  const assign = useMutation({
    mutationFn: (contractorId: string) =>
      writeJson<Assigned>(`/api/work/orders/${workOrderId}/assignment`, {
        assignee_type: "contractor",
        assignee_id: contractorId,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["work"] });
    },
  });

  return (
    <section className="work__section">
      <h3 className="type-micro">{t(strings, "panel.assign")}</h3>
      <p className="work__why type-caption">{t(strings, "panel.assign.why")}</p>

      {candidates.isError ? (
        <p className="work__refused type-caption">
          {notTranslatable(candidates.error.message) || t(strings, "panel.assign.unreadable")}
        </p>
      ) : candidates.data === undefined ? (
        <p className="type-caption">{t(strings, "panel.reading")}</p>
      ) : candidates.data.items.length === 0 ? (
        <p className="type-caption">{t(strings, "panel.assign.none")}</p>
      ) : (
        <table className="work__table">
          <caption className="work__why type-caption">
            {t(strings, "panel.assign.policy", { version: candidates.data.policy_version })}
          </caption>
          <thead>
            <tr>
              <th scope="col" className="type-micro">
                {t(strings, "panel.candidate.rank")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "work.contractor")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "panel.candidate.score")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "work.contractor.workload")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "panel.candidate.rating")}
              </th>
              <th scope="col" className="type-micro">
                {t(strings, "panel.candidate.notes")}
              </th>
              <th scope="col" className="type-micro">
                <span className="work__hidden">{t(strings, "panel.assign.do")}</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {candidates.data.items.map((candidate) => (
              <tr key={candidate.contractor_id} data-cap={candidate.at_workload_cap}>
                <td className="type-mono-data">{String(candidate.rank)}</td>
                <th scope="row" className="type-caption">
                  {notTranslatable(candidate.name)}
                  {candidate.certified ? null : (
                    <span className="work__flag type-micro">
                      {" "}
                      {t(strings, "panel.candidate.uncertified")}
                    </span>
                  )}
                </th>
                <td className="type-mono-data">{notTranslatable(candidate.score.toFixed(3))}</td>
                <td className="type-mono-data">
                  {String(candidate.open_work_orders)}
                  {candidate.at_workload_cap ? ` · ${t(strings, "panel.candidate.cap")}` : ""}
                </td>
                <td className="type-mono-data">
                  {candidate.rating_available && candidate.rating !== null
                    ? notTranslatable(candidate.rating.toFixed(2))
                    : t(strings, "panel.candidate.noRating")}
                </td>
                <td className="type-caption">{notTranslatable(candidate.notes.join("; "))}</td>
                <td>
                  <button
                    type="button"
                    className="work__action type-caption"
                    disabled={assign.isPending}
                    onClick={() => {
                      assign.mutate(candidate.contractor_id);
                    }}
                  >
                    {t(strings, "panel.assign.do")}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <p className="type-caption" role="status" aria-live="polite">
        {assign.isError
          ? notTranslatable(assign.error.message) || t(strings, "board.refused")
          : assign.data === undefined
            ? null
            : t(strings, "panel.assigned", {
                rank: assign.data.selection_rank ?? "—",
                considered: assign.data.candidates_considered,
              })}
      </p>
    </section>
  );
}

interface Line {
  readonly key: number;
  readonly code: string;
  readonly quantity: string;
}

function Budget({
  workOrderId,
  strings,
  rateCard,
}: {
  readonly workOrderId: string;
  readonly strings: Strings;
  readonly rateCard: string | null;
}) {
  const id = useId();
  const queryClient = useQueryClient();
  const [lines, setLines] = useState<readonly Line[]>([{ key: 0, code: "", quantity: "" }]);
  const [source, setSource] = useState("");

  const filled = lines.filter((line) => line.code.trim() !== "" && line.quantity.trim() !== "");
  const budget = useMutation({
    mutationFn: () =>
      writeJson<Budgeted>(`/api/work/orders/${workOrderId}/budget`, {
        lines: filled.map((line) => ({
          item_code: line.code.trim(),
          quantity: line.quantity.trim(),
        })),
        ...(source.trim() === "" ? {} : { funding_source: source.trim() }),
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["work"] });
    },
  });

  function update(key: number, patch: Partial<Omit<Line, "key">>) {
    setLines((current) => current.map((line) => (line.key === key ? { ...line, ...patch } : line)));
  }

  return (
    <form
      className="work__section"
      onSubmit={(event) => {
        event.preventDefault();
        if (filled.length > 0) budget.mutate();
      }}
    >
      <h3 className="type-micro">{t(strings, "work.budget")}</h3>
      <p className="work__why type-caption">
        {rateCard === null
          ? t(strings, "panel.budget.why")
          : t(strings, "panel.budget.rateCard", { version: rateCard })}
      </p>
      {lines.map((line, index) => (
        <div key={line.key} className="work__line">
          <label className="type-caption" htmlFor={`${id}-code-${String(line.key)}`}>
            {t(strings, "panel.budget.item", { n: index + 1 })}
          </label>
          <input
            id={`${id}-code-${String(line.key)}`}
            className="work__field type-mono-data"
            maxLength={63}
            value={line.code}
            onChange={(event) => {
              update(line.key, { code: event.target.value });
            }}
          />
          <label className="type-caption" htmlFor={`${id}-qty-${String(line.key)}`}>
            {t(strings, "panel.budget.quantity")}
          </label>
          <input
            id={`${id}-qty-${String(line.key)}`}
            className="work__field type-mono-data"
            inputMode="decimal"
            maxLength={32}
            value={line.quantity}
            onChange={(event) => {
              update(line.key, { quantity: event.target.value });
            }}
          />
        </div>
      ))}
      <div className="work__actions">
        <button
          type="button"
          className="work__action type-caption"
          onClick={() => {
            setLines((current) => [
              ...current,
              { key: (current.at(-1)?.key ?? 0) + 1, code: "", quantity: "" },
            ]);
          }}
        >
          {t(strings, "panel.budget.add")}
        </button>
      </div>
      <label className="type-caption" htmlFor={`${id}-source`}>
        {t(strings, "panel.budget.source")}
      </label>
      <input
        id={`${id}-source`}
        className="work__field type-caption"
        maxLength={128}
        value={source}
        onChange={(event) => {
          setSource(event.target.value);
        }}
      />
      <button
        type="submit"
        className="work__action type-caption"
        disabled={filled.length === 0 || budget.isPending}
      >
        {t(strings, "panel.budget.submit")}
      </button>
      <p className="type-caption" role="status" aria-live="polite">
        {budget.isError
          ? notTranslatable(budget.error.message) || t(strings, "board.refused")
          : budget.data === undefined
            ? null
            : t(strings, "panel.budget.done", {
                total: budget.data.total,
                currency: budget.data.currency,
                version: budget.data.rate_card_version,
              })}
      </p>
    </form>
  );
}

function asStatus(value: string): WorkOrderStatus {
  return (WORK_ORDER_STATUSES as readonly string[]).includes(value)
    ? (value as WorkOrderStatus)
    : "created";
}
