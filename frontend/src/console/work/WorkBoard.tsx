"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useMemo, useState } from "react";

import { SeverityBadge } from "@/components/SeverityBadge";
import { WorkOrderChip } from "@/components/StatusChip";
import type { components } from "@/generated/api";
import type { WorkOrderAction } from "@/generated/enums";
import { formatLedgerTime } from "@/lib/i18n/datetime";
import { notTranslatable, t, type Strings } from "@/lib/i18n/strings";
import { realtimeStore } from "@/lib/realtime/store";
import { levelFor } from "@/lib/severity";
import { readJson, writeJson } from "@/lib/api/bff-client";

import { ConsolePrint } from "../ConsoleShell";
import {
  BOARD_LIMIT,
  boardAddress,
  boardSearch,
  columns,
  commonActions,
  deadline,
  needsReason,
  queryFromView,
  shortId,
  viewFilters,
  type BoardQuery,
  type BoardSort,
  type QueueCard,
  type QueuePage,
} from "./board";
import { WorkOrderPanel } from "./WorkOrderPanel";
import "./work.css";

/**
 * §E19.3 — the work board. **REAL** since D1: Phase 14's work orders, read and
 * moved as the signed-in user.
 *
 * A kanban of the six lifecycle statuses, because the question an officer
 * brings to this screen is "where is everything stuck", and a column is the
 * answer at a glance. Everything that changes a job goes through the upstream's
 * own vocabulary — the card's `available_actions` decide which buttons exist,
 * so the board never offers a move the state machine will refuse.
 *
 * **Live** through the realtime bridge: any envelope whose entity is a work
 * order (`work_order_created`, `_assigned`, `_transitioned`, `sla_escalated`,
 * and Phase 15's closure events, all `entity_type="work_order"`) invalidates
 * the board, which refetches. Refetching rather than patching locally: the
 * realtime payload is default-deny (ADR-0016) and most of these events carry
 * nothing but the fact that they happened, which is exactly enough to know the
 * board is stale and not enough to redraw it.
 */

type SavedViewList = components["schemas"]["SavedViewList"];
type Distribution = components["schemas"]["DistributionResponse"];
type Unrouted = components["schemas"]["UnroutedPage"];
type BulkResult = components["schemas"]["BulkTransitionResponse"];

const DEFAULT_QUERY: BoardQuery = { sort: "sla", limit: BOARD_LIMIT };

export function WorkBoard({
  strings,
  locale,
  initial,
  initialQuery = {},
}: {
  readonly strings: Strings;
  readonly locale: string;
  readonly initial: {
    readonly board: QueuePage | null;
    readonly views: SavedViewList | null;
    readonly distribution: Distribution | null;
    readonly unrouted: Unrouted | null;
  };
  /** The filters the address bar named when the page was opened. */
  readonly initialQuery?: BoardQuery;
}) {
  const id = useId();
  const queryClient = useQueryClient();
  const [query, setQuery] = useState<BoardQuery>(() => ({
    ...DEFAULT_QUERY,
    ...initialQuery,
    limit: BOARD_LIMIT,
  }));
  const [viewId, setViewId] = useState<string>("");
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [openId, setOpenId] = useState<string | null>(null);

  const isDefault = boardSearch(query) === boardSearch(DEFAULT_QUERY);
  const board = useQuery({
    queryKey: ["work", "board", boardSearch(query)],
    queryFn: () => readJson<QueuePage>(`/api/work/orders${boardSearch(query)}`),
    ...(isDefault && initial.board !== null ? { initialData: initial.board } : {}),
  });
  const views = useQuery({
    queryKey: ["work", "views"],
    queryFn: () => readJson<SavedViewList>("/api/work/views"),
    ...(initial.views === null ? {} : { initialData: initial.views }),
  });

  useLiveWorkOrders(() => {
    void queryClient.invalidateQueries({ queryKey: ["work"] });
  });

  const cards = useMemo(() => board.data?.items ?? [], [board.data]);
  // Selection is pruned to what is still on the board, so a card that moved
  // out of view under a filter cannot be bulk-moved by a checkbox nobody can
  // see any more.
  const live = useMemo(
    () => cards.filter((card) => selected.has(card.work_order_id)),
    [cards, selected],
  );

  function applyQuery(next: BoardQuery) {
    const applied = { ...next, limit: BOARD_LIMIT };
    setQuery(applied);
    setSelected(new Set());
    // §E19.3 — a filter is a URL, so a view survives a reload and can be sent
    // to a colleague. `replaceState` rather than `pushState`: ticking three
    // boxes is one decision, not three pages for Back to walk through. Next
    // folds native history calls into its router (no refetch of the page).
    window.history.replaceState(null, "", `${window.location.pathname}${boardAddress(applied)}`);
  }

  function toggle(card: QueueCard) {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(card.work_order_id)) next.delete(card.work_order_id);
      else next.add(card.work_order_id);
      return next;
    });
  }

  return (
    <div className="work">
      <ConsolePrint title={t(strings, "board.filters")}>
        <div className="work__toolbar">
          <label className="work__control type-caption">
            <span>{t(strings, "board.view")}</span>
            <select
              className="work__field type-caption"
              value={viewId}
              onChange={(event) => {
                setViewId(event.target.value);
                const view = views.data?.items.find((item) => item.id === event.target.value);
                applyQuery(view === undefined ? DEFAULT_QUERY : queryFromView(view));
              }}
            >
              <option value="">{t(strings, "board.view.none")}</option>
              {(views.data?.items ?? []).map((view) => (
                <option key={view.id} value={view.id}>
                  {notTranslatable(view.name)}
                  {view.is_shared ? ` · ${t(strings, "board.view.sharedMark")}` : ""}
                </option>
              ))}
            </select>
          </label>

          <label className="work__control type-caption">
            <span>{t(strings, "board.sort")}</span>
            <select
              className="work__field type-caption"
              value={query.sort ?? "sla"}
              onChange={(event) => {
                applyQuery({ ...query, sort: event.target.value as BoardSort });
              }}
            >
              <option value="sla">{t(strings, "board.sort.sla")}</option>
              <option value="severity">{t(strings, "board.sort.severity")}</option>
            </select>
          </label>

          {(["overdue_only", "unassigned_only", "include_closed"] as const).map((key) => (
            <label key={key} className="work__check type-caption">
              <input
                type="checkbox"
                checked={query[key] === true}
                onChange={(event) => {
                  applyQuery({ ...query, [key]: event.target.checked });
                }}
              />
              {t(strings, `board.${key}`)}
            </label>
          ))}
        </div>

        <SaveView
          strings={strings}
          query={query}
          selectedView={views.data?.items.find((item) => item.id === viewId) ?? null}
          onSaved={(saved) => {
            setViewId(saved);
            void queryClient.invalidateQueries({ queryKey: ["work", "views"] });
          }}
          onDeleted={() => {
            setViewId("");
            applyQuery(DEFAULT_QUERY);
            void queryClient.invalidateQueries({ queryKey: ["work", "views"] });
          }}
        />

        <p className="work__count type-caption" role="status" aria-live="polite">
          {board.isError
            ? t(strings, "board.unreadable")
            : board.data === undefined
              ? t(strings, "board.reading")
              : t(strings, "board.total", {
                  shown: board.data.items.length,
                  total: board.data.total,
                })}
        </p>
      </ConsolePrint>

      <BulkBar
        strings={strings}
        cards={live}
        onDone={() => {
          setSelected(new Set());
          void queryClient.invalidateQueries({ queryKey: ["work"] });
        }}
        onClear={() => {
          setSelected(new Set());
        }}
      />

      {/* Scrolls sideways when six columns do not fit, so it takes focus: a
          keyboard user has to be able to reach what is past the edge (WCAG
          2.1.1, axe's scrollable-region-focusable). A named region, since an
          aria-labelledby on a role-less div names nothing. */}
      <div
        className="work__board"
        role="region"
        aria-labelledby={`${id}-board`}
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a scroll container must be focusable; see above
        tabIndex={0}
      >
        <h2 id={`${id}-board`} className="work__hidden">
          {t(strings, "board.columns")}
        </h2>
        {columns(cards).map(({ status, cards: inColumn }) => (
          <section key={status} className="work__column" data-status={status}>
            <h3 className="work__column-title type-micro">
              <WorkOrderChip status={status} strings={strings} />
              <span className="work__column-count type-mono-data">{String(inColumn.length)}</span>
            </h3>
            {inColumn.length === 0 ? (
              <p className="work__empty type-caption">{t(strings, "board.empty")}</p>
            ) : (
              <ul className="work__cards">
                {inColumn.map((card) => (
                  <Card
                    key={card.work_order_id}
                    card={card}
                    strings={strings}
                    checked={selected.has(card.work_order_id)}
                    open={openId === card.work_order_id}
                    onToggle={() => {
                      toggle(card);
                    }}
                    onOpen={() => {
                      setOpenId(card.work_order_id);
                    }}
                  />
                ))}
              </ul>
            )}
          </section>
        ))}
      </div>

      {openId === null ? null : (
        <WorkOrderPanel
          key={openId}
          workOrderId={openId}
          strings={strings}
          locale={locale}
          onClose={() => {
            setOpenId(null);
          }}
        />
      )}

      <Concentration strings={strings} distribution={initial.distribution} />
      <UnroutedSheet strings={strings} locale={locale} unrouted={initial.unrouted} />
    </div>
  );
}

function Card({
  card,
  strings,
  checked,
  open,
  onToggle,
  onOpen,
}: {
  readonly card: QueueCard;
  readonly strings: Strings;
  readonly checked: boolean;
  readonly open: boolean;
  readonly onToggle: () => void;
  readonly onOpen: () => void;
}) {
  const label = card.category ?? t(strings, "board.card.uncategorised");
  const due = card.seconds_to_deadline === null ? null : deadline(card.seconds_to_deadline);

  return (
    <li className="work__card" data-overdue={card.overdue ? "true" : "false"} data-open={open}>
      <input
        type="checkbox"
        className="work__card-check"
        checked={checked}
        onChange={onToggle}
        aria-label={t(strings, "board.select", { id: shortId(card.work_order_id) })}
      />
      <button type="button" className="work__card-open" onClick={onOpen} aria-expanded={open}>
        <span className="work__card-title type-caption">{notTranslatable(label)}</span>
        <span className="work__card-meta type-micro">
          {notTranslatable(card.ward ?? "—")}
          {" · "}
          {t(strings, "board.card.reports", { count: card.report_count })}
        </span>
        <span className="work__card-meta type-micro">
          {due === null
            ? t(strings, "board.card.noDeadline")
            : due.overdue
              ? t(strings, "board.card.overdue", { span: due.span })
              : t(strings, "board.card.due", { span: due.span })}
        </span>
        <span className="work__card-meta type-micro">
          {card.assigned_to_type === null
            ? t(strings, "board.card.unassigned")
            : t(
                strings,
                `board.card.${card.assigned_to_type === "staff" ? "staff" : "contractor"}`,
              )}
        </span>
      </button>
      <span className="work__card-severity">
        <SeverityBadge
          level={card.severity === null ? null : levelFor(card.severity)}
          score={card.severity}
          strings={strings}
          density="dense"
        />
      </span>
    </li>
  );
}

function BulkBar({
  strings,
  cards,
  onDone,
  onClear,
}: {
  readonly strings: Strings;
  readonly cards: readonly QueueCard[];
  readonly onDone: () => void;
  readonly onClear: () => void;
}) {
  const id = useId();
  const [reason, setReason] = useState("");
  const [result, setResult] = useState<BulkResult | null>(null);
  const actions = commonActions(cards);

  const move = useMutation({
    mutationFn: (action: WorkOrderAction) =>
      writeJson<BulkResult>("/api/work/bulk", {
        work_order_ids: cards.map((card) => card.work_order_id),
        action,
        ...(reason.trim() === "" ? {} : { reason: reason.trim() }),
      }),
    onSuccess: (body) => {
      setResult(body);
      setReason("");
      onDone();
    },
  });

  if (cards.length === 0 && result === null) return null;

  return (
    <ConsolePrint title={t(strings, "board.bulk")}>
      {cards.length === 0 ? null : (
        <div className="work__bulk">
          <p className="type-caption">{t(strings, "board.selected", { count: cards.length })}</p>
          <label className="work__control type-caption" htmlFor={`${id}-reason`}>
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
          {actions.length === 0 ? (
            <p className="work__why type-caption">{t(strings, "board.bulk.none")}</p>
          ) : (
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
              <button type="button" className="work__action type-caption" onClick={onClear}>
                {t(strings, "board.clear")}
              </button>
            </div>
          )}
          <p id={`${id}-needs`} className="work__why type-caption">
            {t(strings, "board.bulk.reasonNeeded")}
          </p>
        </div>
      )}

      <div role="status" aria-live="polite">
        {move.isError ? (
          <p className="work__refused type-caption">
            {notTranslatable(move.error.message) || t(strings, "board.refused")}
          </p>
        ) : null}
        {result === null ? null : (
          <>
            <p className="type-caption">
              {t(strings, "board.bulk.result", {
                applied: result.applied,
                refused: result.refused,
              })}
            </p>
            {result.outcomes.some((outcome) => !outcome.applied) ? (
              <ul className="work__outcomes">
                {result.outcomes
                  .filter((outcome) => !outcome.applied)
                  .map((outcome) => (
                    <li key={outcome.work_order_id} className="type-caption">
                      <span className="type-mono-data">
                        {notTranslatable(shortId(outcome.work_order_id))}
                      </span>{" "}
                      {notTranslatable(outcome.error ?? "")}
                    </li>
                  ))}
              </ul>
            ) : null}
          </>
        )}
      </div>
    </ConsolePrint>
  );
}

function SaveView({
  strings,
  query,
  selectedView,
  onSaved,
  onDeleted,
}: {
  readonly strings: Strings;
  readonly query: BoardQuery;
  readonly selectedView: components["schemas"]["SavedViewResponse"] | null;
  readonly onSaved: (id: string) => void;
  readonly onDeleted: () => void;
}) {
  const id = useId();
  const [name, setName] = useState("");
  const [shared, setShared] = useState(false);

  const save = useMutation({
    mutationFn: () =>
      writeJson<components["schemas"]["SavedViewResponse"]>("/api/work/views", {
        name: name.trim(),
        filters: viewFilters(query),
        sort: query.sort ?? "sla",
        is_shared: shared,
      }),
    onSuccess: (view) => {
      setName("");
      onSaved(view.id);
    },
  });
  const remove = useMutation({
    mutationFn: (viewId: string) =>
      writeJson<null>(`/api/work/views/${viewId}`, null, { method: "DELETE" }),
    onSuccess: onDeleted,
  });

  return (
    <form
      className="work__save"
      onSubmit={(event) => {
        event.preventDefault();
        if (name.trim() !== "") save.mutate();
      }}
    >
      <label className="work__control type-caption" htmlFor={`${id}-name`}>
        {t(strings, "board.view.name")}
      </label>
      <input
        id={`${id}-name`}
        className="work__field type-caption"
        maxLength={120}
        value={name}
        onChange={(event) => {
          setName(event.target.value);
        }}
      />
      <label className="work__check type-caption">
        <input
          type="checkbox"
          checked={shared}
          onChange={(event) => {
            setShared(event.target.checked);
          }}
        />
        {t(strings, "board.view.shared")}
      </label>
      <button
        type="submit"
        className="work__action type-caption"
        disabled={name.trim() === "" || save.isPending}
      >
        {t(strings, "board.view.save")}
      </button>
      {selectedView?.is_own ? (
        <button
          type="button"
          className="work__action type-caption"
          disabled={remove.isPending}
          onClick={() => {
            remove.mutate(selectedView.id);
          }}
        >
          {t(strings, "board.view.delete", { name: selectedView.name })}
        </button>
      ) : null}
      <span className="type-caption" role="status">
        {save.isError || remove.isError
          ? notTranslatable((save.error ?? remove.error)?.message ?? "") ||
            t(strings, "board.refused")
          : null}
      </span>
    </form>
  );
}

/**
 * §15.3's concentration warning, from the real distribution.
 *
 * It blocks nothing — that is the design, stated on the screen — and it is
 * tenant-wide, which is also stated, because a reader who assumed it was
 * scoped to their own zone would misread a city-wide pattern as a local one.
 */
function Concentration({
  strings,
  distribution,
}: {
  readonly strings: Strings;
  readonly distribution: Distribution | null;
}) {
  return (
    <ConsolePrint title={t(strings, "board.concentration")}>
      {/* The flag marks the sheet in all three states — warning, clear, or
          unreadable — because the report is *always* stated; only the warning
          itself carries the signal colour. */}
      <div className="work__concentration" data-flag="concentration">
        {distribution === null ? (
          <p className="work__why type-caption">{t(strings, "board.concentration.unreadable")}</p>
        ) : (
          <>
            {distribution.concentration_warning ? (
              <p className="work__warning type-body">
                {t(strings, "board.concentration.warn", {
                  name:
                    distribution.shares[0]?.name ??
                    shortId(distribution.shares[0]?.contractor_id ?? ""),
                  share: percent(distribution.shares[0]?.share ?? 0),
                  days: distribution.window_days,
                })}
              </p>
            ) : (
              <p className="type-caption">
                {t(strings, "board.concentration.clear", {
                  threshold: percent(distribution.concentration_threshold),
                })}
              </p>
            )}
            <p className="work__why type-caption">{t(strings, "work.concentration.why")}</p>
            <p className="work__why type-caption">
              {t(strings, "board.concentration.scope", {
                days: distribution.window_days,
                total: distribution.total_assignments,
              })}
            </p>
            {distribution.shares.length === 0 ? null : (
              <table className="work__table">
                <thead>
                  <tr>
                    <th scope="col" className="type-micro">
                      {t(strings, "work.contractor")}
                    </th>
                    <th scope="col" className="type-micro">
                      {t(strings, "board.share")}
                    </th>
                    <th scope="col" className="type-micro">
                      {t(strings, "board.share.assignments")}
                    </th>
                    <th scope="col" className="type-micro">
                      {t(strings, "board.share.passedOver")}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {distribution.shares.slice(0, 8).map((share) => (
                    <tr key={share.contractor_id}>
                      <th scope="row" className="type-caption">
                        {notTranslatable(share.name ?? shortId(share.contractor_id))}
                      </th>
                      <td className="type-mono-data">{notTranslatable(percent(share.share))}</td>
                      <td className="type-mono-data">{String(share.assignments)}</td>
                      <td className="type-mono-data">
                        {String(share.times_passed_over_top_candidate)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </>
        )}
      </div>
    </ConsolePrint>
  );
}

/** Reports routing could not place in a department. Not cards — they are not
 *  work orders yet — but the board is where somebody notices them. */
function UnroutedSheet({
  strings,
  locale,
  unrouted,
}: {
  readonly strings: Strings;
  readonly locale: string;
  readonly unrouted: Unrouted | null;
}) {
  return (
    <ConsolePrint title={t(strings, "board.unrouted")}>
      <p className="work__why type-caption">{t(strings, "board.unrouted.why")}</p>
      {unrouted === null ? (
        <p className="type-caption">{t(strings, "board.unrouted.unreadable")}</p>
      ) : unrouted.total === 0 ? (
        <p className="type-caption">{t(strings, "board.unrouted.none")}</p>
      ) : (
        <>
          <p className="type-caption">
            {t(strings, "board.unrouted.count", { count: unrouted.total })}
          </p>
          <ul className="work__unrouted">
            {unrouted.items.map((item) => (
              <li key={item.complaint_id} className="type-caption">
                <span className="type-mono-data">
                  {notTranslatable(shortId(item.complaint_id))}
                </span>{" "}
                {notTranslatable(item.category ?? "—")} · {notTranslatable(item.ward ?? "—")} ·{" "}
                {formatLedgerTime(item.reported_at, locale)}
              </li>
            ))}
          </ul>
        </>
      )}
    </ConsolePrint>
  );
}

/**
 * Call `onChange` once per batch of new work-order envelopes.
 *
 * Subscribes to the vanilla store directly rather than through `useStore`, so
 * an envelope for a complaint — most of the stream — re-renders nothing here.
 * Coalesced to one invalidation per 400 ms: a bulk move of forty cards emits
 * forty `work_order_transitioned` envelopes, and forty refetches of the same
 * board would be forty reads that all return the same page.
 */
function useLiveWorkOrders(onChange: () => void): void {
  useEffect(() => {
    let pending: ReturnType<typeof setTimeout> | null = null;
    let seen = realtimeStore.getState().cursor;

    const unsubscribe = realtimeStore.subscribe((state) => {
      if (state.cursor <= seen) return;
      const fresh = state.recent.filter(
        (envelope) => envelope.cursor > seen && envelope.entity_type === "work_order",
      );
      seen = state.cursor;
      if (fresh.length === 0 || pending !== null) return;
      pending = setTimeout(() => {
        pending = null;
        onChange();
      }, 400);
    });

    return () => {
      unsubscribe();
      if (pending !== null) clearTimeout(pending);
    };
  }, [onChange]);
}

function percent(fraction: number): string {
  return `${String(Math.round(fraction * 100))}%`;
}
