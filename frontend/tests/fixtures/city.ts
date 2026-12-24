import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

/**
 * The city the browser tests run in: `nem e2e-city` provisions it and writes
 * this record.
 *
 * Not the demo city. These specs file reports and change settings, and a demo
 * somebody is about to show is the wrong place to find a hundred of them.
 */
export interface TestCity {
  readonly slug: string;
  readonly tenant: string;
  readonly identifier: string;
  readonly password: string;
}

const RECORD = fileURLToPath(new URL("../../playwright/.auth/city.json", import.meta.url));

/** `null` when nobody has run `nem e2e-city` here. */
export const TEST_CITY: TestCity | null = existsSync(RECORD)
  ? (JSON.parse(readFileSync(RECORD, "utf8")) as TestCity)
  : null;

/**
 * The slug the specs open pages under. With no record it names a city nothing
 * serves, and `needsPublishedCity` says so by name.
 */
export const CITY = TEST_CITY?.slug ?? "pune-tests";
