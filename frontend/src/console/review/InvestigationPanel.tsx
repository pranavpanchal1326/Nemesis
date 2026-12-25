"use client";

import { useQuery } from "@tanstack/react-query";

import { t, type Strings } from "@/lib/i18n/strings";

import { findings, headline, isUnsettled, type Investigation } from "./investigation";

/** How often to look again while the agent has not finished. Agent events are
 *  not broadcast, so nothing else would tell this panel that they landed. */
const RECHECK_MS = 10_000;

/**
 * The agent's suggestion and every check behind it (Phase 16).
 *
 * The advice line is always shown. A reviewer cannot join two groups of
 * reports today (gap G6), and a suggestion of "the same problem" beside an
 * Approve button would otherwise read as if approving did it.
 */
export function InvestigationPanel({
  itemId,
  strings,
}: {
  readonly itemId: string;
  readonly strings: Strings;
}) {
  const query = useQuery({
    queryKey: ["review", "investigation", itemId],
    queryFn: () => readInvestigation(itemId),
    refetchInterval: ({ state }) => (isUnsettled(state.data) ? RECHECK_MS : false),
  });
  const found = query.data;

  return (
    <section className="review__agent" aria-labelledby="review-agent-title">
      <h3 id="review-agent-title" className="type-micro">
        {t(strings, "agent.title")}
      </h3>
      {found === undefined ? (
        <p className="type-caption" role="status">
          {t(strings, query.isError ? "agent.unread" : "state.loading")}
        </p>
      ) : (
        <Found found={found} strings={strings} />
      )}
    </section>
  );
}

function Found({ found, strings }: { readonly found: Investigation; readonly strings: Strings }) {
  const reasons = found.reasons ?? [];
  const steps = found.steps ?? [];
  return (
    <>
      <p className="type-body" role="status">
        {headline(found, strings)}
      </p>
      {found.status !== "recommended" ? null : (
        <p className="type-caption">{t(strings, "agent.advice")}</p>
      )}
      {found.adjusted === true ? (
        <p className="type-caption">{t(strings, "agent.adjusted")}</p>
      ) : null}
      {reasons.length === 0 ? null : (
        <>
          <h4 className="type-micro">{t(strings, "agent.reasons")}</h4>
          <ul className="review__agent-list type-caption">
            {reasons.map((reason) => (
              <li key={reason}>{t(strings, `agent.reason.${reason}`)}</li>
            ))}
          </ul>
        </>
      )}
      {steps.length === 0 ? null : (
        <>
          <h4 className="type-micro">{t(strings, "agent.steps")}</h4>
          <ol className="review__agent-list type-caption">
            {steps.map((step) => (
              <li key={step.step}>
                {t(strings, `agent.action.${step.action}`)}
                <span className="review__agent-note">
                  {t(strings, `agent.chosen.${step.chosen_by}`)}
                  {step.radius_meters == null || step.window_hours == null ? null : (
                    <>
                      {". "}
                      {t(strings, "agent.looked", {
                        metres: step.radius_meters,
                        hours: step.window_hours,
                      })}
                    </>
                  )}
                </span>
                <ul className="review__agent-list">
                  {findings(step, strings).map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
              </li>
            ))}
          </ol>
        </>
      )}
      {found.model_id == null ? null : (
        <p className="review__agent-note type-caption">
          {t(strings, "agent.madeBy", {
            model: found.model_id,
            prompt: found.prompt_version ?? "",
          })}
        </p>
      )}
    </>
  );
}

async function readInvestigation(itemId: string): Promise<Investigation> {
  const response = await fetch(`/api/review/queue/${itemId}/investigation`, { cache: "no-store" });
  if (!response.ok) throw new Error("investigation");
  return (await response.json()) as Investigation;
}
