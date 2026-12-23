import { ClayScene } from "@/clay/ClayScene";
import type { ClayWorld } from "@/server/clay-data";
import Link from "next/link";

import { InkFigure } from "@/ink/InkFigure";
import { plural, t, type Strings } from "@/lib/i18n/strings";

import { ConsolePrint } from "./ConsoleShell";
import { reasonKey, summarise, type QueuePage } from "./review/queue";
import type { BreachSummary } from "./work/board";
import "./console.css";

/**
 * §E19.1 — the command view. The split, the strip, and the queue.
 *
 * > Above it, one strip, and it is *not* vanity metrics …
 * > **7 breach in the next 24 hours.** 2 unassigned. 1 has no contractor
 * > certified for this category.
 * >
 * > A dashboard should tell you what to do before it tells you how you are
 * > doing.
 *
 * **The breach line is counted, not estimated** (D1). Overdue work, work
 * breaching in the next 24 hours, and how many of those have nobody assigned
 * are read from live work orders by `breachSummary` — one SLA-sorted page, so
 * the cards nearest their deadline are the ones counted, and the line says when
 * the city has more live work than that page rather than presenting a partial
 * count as the whole. When the work orders cannot be read the line says so: an
 * unreadable deadline is a different fact from nothing breaching, and the
 * strip on the one screen whose job is to say what to do first must not blur
 * them.
 *
 * The blueprint's third clause — *no contractor certified for this category* —
 * is not on the queue card, and is not drawn. It is stated per work order, in
 * the candidate list on the work board, where the decision it informs is made.
 *
 * **The left half of the split is the clay engine, and it landed at M8.** The
 * panel holds `<ClayScene>` — the §E26 A7 contract — which brings its own
 * accessible peer list with it. That list is why the panel is worth its space
 * even on the day a tenant has published no coordinates at all: with no origin
 * there is no canvas, and what remains is a list of the same places with the
 * same figures, which is content rather than a placeholder.
 *
 * **The map shows the city's *published* places** (`server/clay-data.ts`), not
 * a console-only view of them. An officer and a citizen looking at the same
 * ward see the same number, which is the property that makes a conversation
 * about that number possible.
 */
export function CommandView({
  strings,
  page,
  world,
  city,
  breach,
  children,
}: {
  readonly strings: Strings;
  /** §E19.1's breach counts — `fetchBreachSummary()` — or `null` when they
   *  could not be read. */
  readonly breach: BreachSummary | null;
  /** The queue, as the server read it, or `null` when that read failed. */
  readonly page: QueuePage | null;
  /** The places, the frame's origin and the season — `fetchClayWorld()`. */
  readonly world: ClayWorld;
  /** The city's own name, for the sentence naming what the model models. */
  readonly city: string;
  /** The queue itself, rendered by the caller so this component stays a
   *  server component and the client boundary stays where §E14.1 put it. */
  readonly children: React.ReactNode;
}) {
  const summary = summarise(page?.items ?? []);

  return (
    <div className="command">
      <ConsolePrint title={t(strings, "strip.title")}>
        {page === null ? (
          <p className="console__note type-caption">{t(strings, "queue.unavailable")}</p>
        ) : (
          <>
            <p className="type-body">
              {plural(strings, "queue.count", summary.open, { count: summary.open })}
            </p>
            {/*
              §E8.2 puts the Officer in *"console empty states, onboarding,
              'nothing breaches today'"* — and an empty queue is the one state
              this screen reaches that is genuinely good news. `live`, so the
              figure straightens up when a citizen confirms a repair while
              somebody is looking at a quiet queue: the only figure in the
              product that answers to the whole stream rather than to one
              report, because on this screen any confirmation is the officer's.
              A closure nobody answered is not one, and moves nobody (§44).
            */}
            {summary.open === 0 ? (
              <div className="command__quiet">
                <InkFigure
                  strings={strings}
                  figure="officer"
                  className="ink--inline"
                  live
                  fill={0.9}
                />
                <p className="type-caption">{t(strings, "queue.quiet")}</p>
              </div>
            ) : null}
            <ul className="command__reasons">
              {summary.byReason.map(({ reason, count }) => (
                <li key={reason} className="command__reason type-caption">
                  <span className="command__reason-count type-mono-data">{String(count)}</span>
                  {t(strings, reasonKey(reason))}
                </li>
              ))}
            </ul>
          </>
        )}

        {/*
          The line §E19.1 actually quotes. Phase 12 landed the deadline and
          Phase 14 the assignment, so it is now a count — of work orders, read
          as this officer, because a deadline belongs to a job and not to a
          report. `null` (the session cannot read work, or the API did not
          answer) is said as that rather than as "nothing breaches". The
          certified-contractor clause is not counted: no read carries it yet,
          and the sentence is left out rather than estimated.
        */}
        <div className="command__breach type-caption">
          {breach === null ? (
            <p>{t(strings, "strip.breachUnavailable")}</p>
          ) : (
            <>
              <p>
                {breach.soon === 0 && breach.overdue === 0
                  ? t(strings, "strip.clear")
                  : plural(strings, "strip.breach", breach.soon, { count: breach.soon })}{" "}
                {breach.soonUnassigned === 0
                  ? null
                  : t(strings, "strip.unassigned", { count: breach.soonUnassigned })}
              </p>
              {breach.overdue === 0 ? null : (
                <p>
                  <Link href="/console/work">
                    {plural(strings, "strip.overdue", breach.overdue, { count: breach.overdue })}
                  </Link>
                </p>
              )}
              {breach.truncated ? <p>{t(strings, "strip.truncated")}</p> : null}
            </>
          )}
        </div>
      </ConsolePrint>

      <ConsolePrint title={t(strings, "map.title")}>
        {world.origin === null && world.entities.length === 0 ? (
          <p className="console__note type-caption">{t(strings, "map.empty")}</p>
        ) : null}
        <ClayScene
          entities={world.entities}
          strings={strings}
          city={city}
          origin={world.origin}
          weather={world.weather}
          // §E9.3's light table. The console is the one surface whose ground is
          // the room rather than the paper, and the press the clay is printed
          // through has to be the same press the rest of the screen runs.
          surface="console-night"
          headingId="command-map-peers"
        />
      </ConsolePrint>

      <ConsolePrint title={t(strings, "queue.title")}>{children}</ConsolePrint>
    </div>
  );
}
