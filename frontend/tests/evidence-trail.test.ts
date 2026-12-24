import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import {
  EvidenceTrail,
  trailFromEnvelopes,
  trailFromHistory,
  type TrailEntry,
  type TrailView,
} from "@/components/EvidenceTrail";
import type { ComplaintHistoryEvent } from "@/lib/api/complaints";
import { t, type Namespace, type Strings } from "@/lib/i18n/strings";
import { loadStrings } from "@/server/strings";

/**
 * A report's own ledger says that it closed, and which closure it was.
 *
 * `complaint_closure_recorded` is the only closure fact a complaint's chain
 * carries — the photograph comparison, the question and the answer are on the
 * work order's — so on `/t/[id]` this one row is the whole of §21.2's ending.
 * One event type stands for six endings, and two of them land on the same
 * status. §44 requires those two to stay apart: a closure nobody answered is
 * not a citizen's yes, and a row that cannot tell which it was must say
 * neither.
 *
 * Asserted through the rendered component, with the bundles the pages load
 * (`common` on the tracking page, `common` + `console` in the console) and in
 * both seeded languages, because the failure this exists to catch is a
 * sentence somebody reads.
 */

const ROOT = join(fileURLToPath(new URL(".", import.meta.url)), "..");

function bundle(file: string): Readonly<Record<string, string>> {
  return JSON.parse(readFileSync(join(ROOT, "src", "i18n", "base", file), "utf8")) as Record<
    string,
    string
  >;
}

const english = bundle("common.json");
const marathi = bundle("common.mr.json");

const KEY = "event.complaint_closure_recorded";
const HASH = "c".repeat(64);

/** The two surfaces that read a complaint's history, loading what they load. */
const SURFACES: readonly {
  readonly view: TrailView;
  readonly namespaces: Namespace | readonly Namespace[];
}[] = [
  { view: "citizen", namespaces: "common" },
  { view: "officer", namespaces: ["common", "console"] },
];

const LOCALES = ["en", "mr"] as const;

/** The words a reader would take for agreement, in each seeded language. */
const AGREEMENT: Readonly<Record<(typeof LOCALES)[number], RegExp>> = {
  en: /confirm|agree/i,
  mr: /पुष्टी|मान्य/,
};

/**
 * Each ending, as `history_payload` publishes it.
 *
 * `auto_confirmed` is `null` wherever no citizen was asked — the shaper reads
 * the field for every outcome and the catalog only sets it on `confirmed` — so
 * the fixtures send it the way the wire does rather than leaving it out.
 */
const ENDINGS = [
  { ending: "verified", payload: { outcome: "verified", auto_confirmed: null, ssim_score: 0.41 } },
  {
    ending: "citizen_confirmed",
    payload: { outcome: "confirmed", auto_confirmed: false, ssim_score: 0.41 },
  },
  {
    ending: "auto_unconfirmed",
    payload: { outcome: "confirmed", auto_confirmed: true, ssim_score: 0.41 },
  },
  {
    ending: "department_closed",
    payload: { outcome: "closed_by_department", auto_confirmed: null, ssim_score: null },
  },
  { ending: "disputed", payload: { outcome: "disputed", auto_confirmed: null, ssim_score: null } },
  { ending: "reopened", payload: { outcome: "reopened", auto_confirmed: null, ssim_score: null } },
] as const;

function recorded(
  payload: Readonly<Record<string, unknown>>,
  { disclosed = true, eventType = "complaint_closure_recorded", sequence = 9 } = {},
): ComplaintHistoryEvent {
  return {
    event_type: eventType,
    occurred_at: "2026-12-20T10:00:00Z",
    sequence,
    payload: { ...payload },
    payload_disclosed: disclosed,
    event_hash: HASH,
    previous_hash: HASH,
  };
}

function render(entries: readonly TrailEntry[], view: TrailView, strings: Strings): string {
  return renderToStaticMarkup(createElement(EvidenceTrail, { entries, view, strings }));
}

/** The words on each row of a rendered trail, in order. */
function rowWords(html: string): string[] {
  return [...html.matchAll(/<span class="evidence-trail__event[^"]*">([^<]*)<\/span>/g)].map(
    (match) =>
      (match[1] ?? "")
        .replaceAll("&#x27;", "'")
        .replaceAll("&quot;", '"')
        .replaceAll("&lt;", "<")
        .replaceAll("&gt;", ">")
        .replaceAll("&amp;", "&"),
  );
}

/** The sentence one event's row says, or `undefined` if the view drops the row. */
function sentence(
  event: ComplaintHistoryEvent,
  view: TrailView,
  strings: Strings,
): string | undefined {
  return rowWords(render(trailFromHistory([event]), view, strings))[0];
}

function words(event: ComplaintHistoryEvent, view: TrailView, strings: Strings): string {
  const said = sentence(event, view, strings);
  if (said === undefined) throw new Error(`the ${view} view dropped ${event.event_type}`);
  return said;
}

describe("a report's own ledger names its closure", () => {
  for (const locale of LOCALES) {
    for (const { view, namespaces } of SURFACES) {
      it(`${view}, ${locale}: every ending has its own sentence, and none is a key`, async () => {
        const strings = await loadStrings(namespaces, locale);
        const said = ENDINGS.map(({ ending, payload }) => {
          const row = sentence(recorded(payload), view, strings);
          expect(row, `${ending} is missing from the ${view}'s ledger`).toBeDefined();
          expect(row).toBe(t(strings, `${KEY}.${ending}`));
          return row;
        });
        expect(new Set(said).size, said.join(" | ")).toBe(ENDINGS.length);
        // `t` records every key it could not resolve, so an empty set means no
        // row anywhere above rendered as `⟦…⟧`.
        expect([...strings.missing]).toEqual([]);
      });
    }

    it(`${locale}: a closure nobody answered never reads as agreement`, async () => {
      const strings = await loadStrings("common", locale);
      const nobody = words(recorded(ENDINGS[2].payload), "citizen", strings);
      const somebody = words(recorded(ENDINGS[1].payload), "citizen", strings);
      expect(somebody).toMatch(AGREEMENT[locale]);
      // Not "auto-confirmed", and not "confirmed" with a qualifier a skim can
      // miss: the word for agreement is not in the sentence at all.
      expect(nobody).not.toMatch(AGREEMENT[locale]);
      expect(nobody).not.toBe(somebody);
    });

    it(`${locale}: a confirmed closure with no readable flag claims neither ending`, async () => {
      const strings = await loadStrings("common", locale);
      const citizen = words(recorded(ENDINGS[1].payload), "citizen", strings);
      const silence = words(recorded(ENDINGS[2].payload), "citizen", strings);
      const flags: readonly Readonly<Record<string, unknown>>[] = [
        { outcome: "confirmed", ssim_score: 0.41 },
        { outcome: "confirmed", auto_confirmed: null, ssim_score: 0.41 },
        { outcome: "confirmed", auto_confirmed: "true", ssim_score: 0.41 },
        { outcome: "confirmed", auto_confirmed: 0, ssim_score: 0.41 },
      ];
      for (const payload of flags) {
        const said = words(recorded(payload), "citizen", strings);
        expect(said, JSON.stringify(payload)).toBe(t(strings, `${KEY}.unattributed`));
        expect(said).not.toBe(citizen);
        expect(said).not.toBe(silence);
        expect(said).not.toContain(citizen);
        expect(said).not.toContain(silence);
      }
    });

    it(`${locale}: a withheld payload, an unknown outcome and a live row say only that a step was recorded`, async () => {
      const strings = await loadStrings("common", locale);
      const bare = t(strings, KEY);

      const withheld = render(
        trailFromHistory([recorded({}, { disclosed: false })]),
        "citizen",
        strings,
      );
      expect(rowWords(withheld)).toEqual([bare]);
      // The omission is shown, not filled in: §E3.3, and ADR-0043's marker.
      expect(withheld).toContain(t(strings, "evidence.withheld"));

      expect(words(recorded({ outcome: "superseded" }), "citizen", strings)).toBe(bare);

      // The broadcast publishes `auto_confirmed` for this type and not
      // `outcome` (ADR-0081). A null flag is one of four different steps, so a
      // row that arrives over the socket cannot say which — and must not guess.
      const live = trailFromEnvelopes([
        {
          event_type: "complaint_closure_recorded",
          entity_type: "complaint",
          entity_id: "c1",
          sequence: 9,
          timestamp: "2026-12-20T10:00:00Z",
          cursor: 9,
          payload: { auto_confirmed: null },
        },
      ]);
      expect(rowWords(render(live, "citizen", strings))).toEqual([bare]);

      for (const ending of ENDINGS) {
        expect(bare).not.toBe(t(strings, `${KEY}.${ending.ending}`));
      }
    });
  }

  it("every closure sentence has its Marathi counterpart beside it", () => {
    const keys = Object.keys(english).filter((key) => key === KEY || key.startsWith(`${KEY}.`));
    // Six endings, the confirmed closure that cannot say which, and the row
    // that knows only its type.
    expect(keys.sort()).toEqual(
      [KEY, `${KEY}.unattributed`, ...ENDINGS.map(({ ending }) => `${KEY}.${ending}`)].sort(),
    );
    for (const key of keys) {
      expect(marathi[key], `${key} has no Marathi`).toBeTypeOf("string");
      expect(marathi[key], `${key} is English in the Marathi bundle`).not.toBe(english[key]);
    }
  });
});

describe("no event a complaint's chain can carry renders as a key", () => {
  const catalog = readFileSync(
    join(ROOT, "..", "backend", "nemesis", "events", "catalog.py"),
    "utf8",
  );

  /**
   * Every type registered against the complaint entity. A chain is one
   * entity's log, so these are the only types `GET /complaints/{id}/events`
   * can return — read from the catalog rather than listed here, so a type
   * added there is a type this test asks about.
   */
  const chain = [
    ...new Set(
      [
        ...catalog.matchAll(
          /@register_event\(\s*"([a-z0-9_]+)"[^)]*?entity_type=EntityType\.([A-Z_]+)/g,
        ),
      ]
        .filter((match) => match[2] === "COMPLAINT")
        .map((match) => match[1] ?? ""),
    ),
  ];

  it("reads the complaint chain from the catalog", () => {
    expect(chain).toContain("complaint_submitted");
    expect(chain).toContain("complaint_closure_recorded");
    expect(chain.length).toBeGreaterThanOrEqual(14);
  });

  for (const locale of LOCALES) {
    it(`${locale}: the officer's trail, which shows every row, has words for every one`, async () => {
      const strings = await loadStrings(["common", "console"], locale);
      const html = render(
        trailFromHistory(
          chain.map((eventType, index) => recorded({}, { eventType, sequence: index + 1 })),
        ),
        "officer",
        strings,
      );
      expect(rowWords(html)).toHaveLength(chain.length);
      expect([...strings.missing]).toEqual([]);
    });
  }

  it("every one of them has a Marathi label of its own", () => {
    // The case above cannot see this: an untranslated key falls through to
    // English and resolves, so a half-English ledger has nothing missing.
    const untranslated = chain.filter((eventType) => {
      const key = `event.${eventType}`;
      return !marathi[key]?.trim() || marathi[key] === english[key];
    });
    expect(untranslated).toEqual([]);
  });

  it("a row that says only its type does not claim how the check came out", () => {
    // Each is recorded whatever was found: a photo with no metadata or the
    // wrong place, a photo with no face in it, a report that matched nothing.
    const overclaims: Readonly<Record<string, RegExp>> = {
      exif_check_completed: /taken (here|now)|intact|match/i,
      media_redacted: /blurred/i,
      complaint_clustered: /existing|added|match|nearby/i,
    };
    for (const [eventType, claim] of Object.entries(overclaims)) {
      expect(chain).toContain(eventType);
      expect.soft(english[`event.${eventType}`], eventType).not.toMatch(claim);
    }
  });
});
