import Link from "next/link";

import { t, type Strings } from "@/lib/i18n/strings";

import "./story.css";

/**
 * The two front doors, on every rung of the landing — ADR-0059.
 *
 * §E16's film is an argument, not a menu, and until ADR-0059 that was the whole
 * problem: the landing argued beautifully and then left a visitor to guess a
 * URL. These are the two ways in.
 *
 * **A component because it used to be markup inside the film.** The storyboard
 * never had it, so a reader who had asked for less motion, a browser with no
 * WebGL and every deployment that has published no city got nine prints and no
 * way into the product. §E13 says the tiers carry the same copy, and this is
 * the one line of it somebody came here to use.
 *
 * Where it sits is the tier's business, so the class is the caller's: fixed over
 * the film, which has no margin to give it, and in the flow above the prints,
 * which are a page.
 */
export function Ways({
  strings,
  className,
}: {
  readonly strings: Strings;
  readonly className: "walk__ways" | "storyboard__ways";
}) {
  return (
    <nav className={`${className} type-micro`} aria-label={t(strings, "story.ways")}>
      <Link href="/citizen">{t(strings, "portal.citizen.title")}</Link>
      <Link href="/staff">{t(strings, "portal.staff.title")}</Link>
    </nav>
  );
}
