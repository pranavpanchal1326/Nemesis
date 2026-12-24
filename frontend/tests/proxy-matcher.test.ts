import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { unstable_doesMiddlewareMatch } from "next/experimental/testing/server";
import { describe, expect, it } from "vitest";

import { config } from "@/proxy";

const APP = join(fileURLToPath(new URL(".", import.meta.url)), "..", "src", "app");

/**
 * Every handler that acts as the operator is refreshed by the proxy — ADR-0079.
 *
 * `operatorHeaders()` answers `null` once the access token has expired, and only
 * `proxy.ts` can rotate it. So a handler the matcher does not name works for
 * fifteen minutes and then answers 401 to a person who is still signed in. The
 * matcher has to be a literal in `proxy.ts`, because Next reads it at build
 * time, so it cannot be derived from the routes; this holds the two together.
 */

/** Handlers left out on purpose, each with its reason. */
const EXEMPT: Readonly<Record<string, string>> = {
  "/api/field/evidence/[id]": "Next cuts a request body over 10 MB that passes through a proxy",
};

/** `src/app/api/work/orders/[id]/route.ts` → `/api/work/orders/[id]`. */
function routeOf(file: string): string {
  const segments = relative(APP, dirname(file)).split(sep);
  return `/${segments.filter((segment) => !/^\(.*\)$/.test(segment)).join("/")}`;
}

const OPERATOR_ROUTES = readdirSync(APP, { recursive: true, encoding: "utf8" })
  .map((entry) => join(APP, entry))
  .filter((file) => file.endsWith(`${sep}route.ts`))
  .filter((file) => /\boperatorHeaders\(/.test(readFileSync(file, "utf8")))
  .map(routeOf)
  .sort();

/** Next's own matcher, so the pattern means here what it means when served. */
function isProxied(route: string): boolean {
  const url = route.replace(/\[[^\]]+\]/g, "x");
  return unstable_doesMiddlewareMatch({ config, url });
}

describe("ADR-0079 — the proxy covers every handler that acts as the operator", () => {
  it("finds the handlers it is about", () => {
    // Without this, a renamed helper would leave the check below with nothing
    // to look at, and passing.
    expect(OPERATOR_ROUTES).toContain("/api/work/orders");
    expect(OPERATOR_ROUTES).toContain("/api/access/grants/[grantId]");
  });

  it.each(OPERATOR_ROUTES.filter((route) => !(route in EXEMPT)))("refreshes %s", (route) => {
    expect(
      isProxied(route),
      `${route} calls operatorHeaders() but config.matcher in src/proxy.ts does not cover it`,
    ).toBe(true);
  });

  it.each(Object.entries(EXEMPT))("leaves out %s: %s", (route) => {
    expect(OPERATOR_ROUTES).toContain(route);
    expect(isProxied(route)).toBe(false);
  });

  it.each(["/", "/report", "/api/complaints", "/api/closures", "/api/places/resolve"])(
    "stays off %s, which never sees a session",
    (path) => {
      expect(isProxied(path)).toBe(false);
    },
  );
});
