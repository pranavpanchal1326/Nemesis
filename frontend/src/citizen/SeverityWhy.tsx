"use client";

import { useState } from "react";

import { SeverityBadge } from "@/components/SeverityBadge";
import type { Complaint } from "@/lib/api/complaints";
import { notTranslatable, t, type Strings } from "@/lib/i18n/strings";
import { levelForEventScore } from "@/lib/severity";
import { explain, type Explanation } from "@/lib/severity-breakdown";

import "./citizen.css";

/**
 * §E17.4's `why? →` — §13.1's transparent rubric, rendered. **REAL** since D1
 * (FE-6): Phase 12 shipped `SeverityBreakdown`, and this panel renders all of
 * it.
 *
 * > The severity row carries `why? →`, which opens the **actual rubric weights,
 * > the actual contributing factors, and the rubric version**. A citizen who can
 * > see why their pothole scored below someone's collapsed drain stops believing
 * > the system is rigged, which is worth more than any amount of polish.
 *
 * **Every number here is the server's own, and so is the formula.** The
 * breakdown carries the inputs *and* the three adjustments — the category
 * multiplier, the safety floor, the cluster-density multiplier — precisely so a
 * reader can reproduce the score from it (Phase 12's gate). The panel prints
 * that working, line by line, and ends on the stored score. `explain()` does
 * the same arithmetic to check that the working arrives where the badge does;
 * if it ever does not, the panel says so instead of quietly printing a table
 * whose sum disagrees with the number above it. That is a check on the
 * payload, not a second scorer: the score shown is always the stored one.
 *
 * A factor nothing could measure is marked as having taken the rubric's
 * default. "We could not look" and "we looked and it was average" are the same
 * float and different sentences (`missing_components`).
 *
 * **`severity_policy_version` is rendered, always.** §13.1's whole argument is
 * that a score is only arguable against the exact document that produced it.
 */
export function SeverityWhy({
  complaint,
  strings,
}: {
  readonly complaint: Complaint;
  readonly strings: Strings;
}) {
  const [open, setOpen] = useState(false);

  const score = complaint.severity_score;
  const version = complaint.severity_policy_version;

  if (score === null || score === undefined) {
    return (
      <div className="severity-why" data-state="unscored">
        <span className="severity-why__label type-micro">{t(strings, "severity.label")}</span>
        <span className="severity-why__unscored type-body">{t(strings, "severity.unscored")}</span>
        <span className="severity-why__empty type-caption">
          {t(
            strings,
            complaint.degraded_stage === null || complaint.degraded_stage === undefined
              ? "severity.unscored.pending"
              : "severity.unscored.degraded",
          )}
        </span>
      </div>
    );
  }

  const explanation = explain(complaint.severity_breakdown, score);

  return (
    <div className="severity-why" data-state="scored">
      <span className="severity-why__label type-micro">{t(strings, "severity.label")}</span>
      <SeverityBadge level={levelForEventScore(score)} score={score} strings={strings} />

      <button
        type="button"
        className="severity-why__toggle type-micro"
        aria-expanded={open}
        onClick={() => {
          setOpen((current) => !current);
        }}
      >
        {t(strings, "severity.why")}
      </button>

      {open ? (
        <div className="severity-why__panel">
          {explanation === null ? (
            <p className="severity-why__empty type-caption">{t(strings, "severity.noBreakdown")}</p>
          ) : (
            <Working explanation={explanation} strings={strings} />
          )}

          <p className="severity-why__version type-caption">
            {version === null || version === undefined
              ? t(strings, "severity.noVersion")
              : t(strings, "severity.version", { version })}
          </p>
        </div>
      ) : null}
    </div>
  );
}

function Working({
  explanation,
  strings,
}: {
  readonly explanation: Explanation;
  readonly strings: Strings;
}) {
  const defaulted = explanation.rows.some((row) => row.defaulted);

  return (
    <>
      <table className="severity-why__table">
        <caption className="type-micro">{t(strings, "severity.factors")}</caption>
        <thead>
          <tr>
            <th scope="col" className="type-micro">
              {t(strings, "severity.factor")}
            </th>
            <th scope="col" className="type-micro">
              {t(strings, "severity.measured")}
            </th>
            <th scope="col" className="type-micro">
              {t(strings, "severity.weight")}
            </th>
            <th scope="col" className="type-micro">
              {t(strings, "severity.contribution")}
            </th>
          </tr>
        </thead>
        <tbody>
          {explanation.rows.map((row) => (
            <tr key={row.factor} data-defaulted={row.defaulted ? "true" : "false"}>
              {/* The factor's key, in the data face — it is the rubric's own
                  identifier and the same glyphs in every locale. */}
              <th scope="row" className="type-mono-data">
                {notTranslatable(row.factor)}
                {row.defaulted ? <span aria-hidden="true">*</span> : null}
                {row.defaulted ? (
                  <span className="sr-only">{t(strings, "severity.defaulted")}</span>
                ) : null}
              </th>
              <td className="type-mono-data">{notTranslatable(row.measured.toFixed(3))}</td>
              <td className="type-mono-data">{notTranslatable(row.weight.toFixed(3))}</td>
              <td className="type-mono-data">{notTranslatable(row.contribution.toFixed(3))}</td>
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr>
            <th scope="row" colSpan={3} className="type-caption">
              {t(strings, "severity.sum")}
            </th>
            <td className="type-mono-data">
              {notTranslatable(explanation.weightedSum.toFixed(3))}
            </td>
          </tr>
          {explanation.multiplier === null ? null : (
            <tr>
              <th scope="row" colSpan={3} className="type-caption">
                {t(strings, "severity.multiplier")}
              </th>
              <td className="type-mono-data">
                {notTranslatable(`× ${explanation.multiplier.toFixed(3)}`)}
              </td>
            </tr>
          )}
          {explanation.floor === null ? null : (
            <tr>
              <th scope="row" colSpan={3} className="type-caption">
                {t(strings, "severity.floor")}
              </th>
              <td className="type-mono-data">
                {notTranslatable(`≥ ${explanation.floor.toFixed(3)}`)}
              </td>
            </tr>
          )}
          {explanation.density === null ? null : (
            <tr>
              <th scope="row" colSpan={3} className="type-caption">
                {t(strings, "severity.density")}
              </th>
              <td className="type-mono-data">
                {notTranslatable(`× ${explanation.density.toFixed(3)}`)}
              </td>
            </tr>
          )}
          <tr>
            <th scope="row" colSpan={3} className="type-caption">
              {t(strings, "severity.total")}
            </th>
            <td className="type-mono-data">
              {notTranslatable((explanation.score ?? explanation.computed).toFixed(2))}
            </td>
          </tr>
        </tfoot>
      </table>

      {defaulted ? (
        <p className="severity-why__empty type-caption">{t(strings, "severity.defaulted.note")}</p>
      ) : null}
      {explanation.reason === "cluster_density" ? (
        <p className="severity-why__empty type-caption">{t(strings, "severity.reason.density")}</p>
      ) : null}
      {explanation.reproduces === false ? (
        <p className="severity-why__mismatch type-caption" role="note">
          {t(strings, "severity.mismatch", {
            computed: explanation.computed.toFixed(2),
            score: (explanation.score ?? 0).toFixed(2),
          })}
        </p>
      ) : null}
    </>
  );
}
