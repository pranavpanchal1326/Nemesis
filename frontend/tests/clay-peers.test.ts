import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import commonMarathi from "../src/i18n/base/common.mr.json";
import type { ClayEntity, PinState } from "../src/clay/entities.ts";
import { PeerList } from "../src/clay/PeerList.tsx";
import { shippedStrings } from "../src/lib/i18n/bundles.ts";
import { t } from "../src/lib/i18n/strings.ts";

/**
 * The place list says who closed it — §44, §E22, G18.
 *
 * The canvas is hidden from assistive technology on the promise that the list
 * beside it carries everything the canvas shows. So the two endings of a
 * closure have to be two sentences here, not one sentence and a colour on a
 * canvas nobody using a screen reader can see.
 *
 * Rendered rather than looked up, because the row builds its key from the
 * pin's state at run time: a state with no words compiles, and prints
 * `⟦clay.state.…⟧` at a resident.
 */

/** Every state a pin can be in. A `Record`, so adding one to `PinState` without
 *  adding it here is a type error. */
const STATES: Readonly<Record<PinState, true>> = {
  settling: true,
  resting: true,
  merging: true,
  flagged: true,
  resolved: true,
  auto_unconfirmed: true,
};

const CONFIRMED = "closure.by.citizen_confirmed";
const UNANSWERED = "closure.by.auto_unconfirmed";

function place(state: PinState): ClayEntity {
  return {
    id: state,
    kind: "cluster",
    label: "18.520, 73.857",
    point: { lat: 18.5204, lng: 73.8567 },
    severityScore: 95,
    state,
    reports: { kind: "known", value: 2 },
    arrivedAtStep: null,
    href: null,
  };
}

/** One place, as the list prints it: the words a person reads or hears. */
function row(state: PinState, locale: string): string {
  const strings = shippedStrings(["common", "public"], locale);
  const html = renderToStaticMarkup(
    createElement(PeerList, {
      entities: [place(state)],
      strings,
      tier: "D",
      headingId: "peers",
    }),
  );
  expect([...strings.missing], `${state} in ${locale}`).toEqual([]);
  return /<li[\s\S]*<\/li>/.exec(html)?.[0].replace(/<[^>]+>/g, " ") ?? "";
}

describe("the list says who closed it, in the closure console's own words", () => {
  const consoleStrings = shippedStrings("console", "en");

  it("says a citizen confirmed it only when one did", () => {
    expect(row("resolved", "en")).toContain(t(consoleStrings, CONFIRMED));
    expect(row("resolved", "en")).not.toContain(t(consoleStrings, UNANSWERED));
  });

  it("says the citizen did not answer, and never that it was resolved", () => {
    const silent = row("auto_unconfirmed", "en");
    expect(silent).toContain(t(consoleStrings, UNANSWERED));
    expect(silent).not.toContain(t(consoleStrings, CONFIRMED));
    expect(silent).not.toContain(t(shippedStrings("common", "en"), "severity.resolved"));
    // The badge still prints what the report was scored, which silence did not
    // change.
    expect(silent).toContain(t(shippedStrings("common", "en"), "severity.critical"));
  });

  it("keeps the two apart in Marathi as well", () => {
    const agreed = row("resolved", "mr");
    const silent = row("auto_unconfirmed", "mr");
    expect(agreed).toContain(commonMarathi["clay.state.resolved"]);
    expect(silent).toContain(commonMarathi["clay.state.auto_unconfirmed"]);
    expect(silent).not.toContain(commonMarathi["clay.state.resolved"]);
    expect(silent).not.toContain(commonMarathi["severity.resolved"]);
  });
});

describe("every state a pin can be in has words, in both shipped languages", () => {
  it.each(Object.keys(STATES))("%s", (state) => {
    const key = `clay.state.${state}`;
    expect(t(shippedStrings("common", "en"), key)).not.toContain("⟦");
    // Read from the seed itself: the merged bundle falls back to English, so it
    // could not tell a missing translation from a present one.
    expect((commonMarathi as Record<string, string>)[key], `${key} in Marathi`).toMatch(
      /\p{Script=Devanagari}/u,
    );
  });
});
