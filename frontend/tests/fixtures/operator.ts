import { mkdir, readFile, stat } from "node:fs/promises";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";

import type { BrowserContext, Page } from "@playwright/test";

import { TEST_CITY } from "./city.ts";

/**
 * Sign a browser context in as a named console user — ADR-0079.
 *
 * Every console spec needs this, because `(console)/layout.tsx` asks the API
 * who is signed in and redirects to `/sign-in` when nobody is.
 *
 * **Through the real endpoint, not by minting a cookie.** A helper that sealed
 * its own cookie would pass while `/api/session` was broken, and the thing these
 * specs exist to prove is that an officer can get in. This posts the
 * credentials exactly as the form does, so the whole path — the BFF, the
 * backend's `POST /auth/token`, the sealed cookie — runs once per spec file as
 * a side effect of the suite running at all.
 *
 * **The credentials come from `nem e2e-city`'s record or the environment, and
 * there is no default.**
 * ADR-0062's fixture carried the local passphrase as a literal because the
 * passphrase was a published development value. A user's password is not: it
 * is generated when the account is made, and a literal here
 * would be a known password shipped in the repository — the exact defect
 * `identity/bootstrap.py` refuses to create. The account needs `tenant_admin`
 * and `reviewer` (the script's defaults) for the console specs to see every
 * screen they assert on.
 *
 *   nem e2e-city                       # the city and its user, into a gitignored file
 *   export NEMESIS_E2E_EMAIL=… NEMESIS_E2E_PASSWORD=…     # or somebody else's
 */
export function operatorCredentials(): { readonly identifier: string; readonly password: string } {
  const identifier = process.env["NEMESIS_E2E_EMAIL"] ?? TEST_CITY?.identifier;
  const password = process.env["NEMESIS_E2E_PASSWORD"] ?? TEST_CITY?.password;
  if (identifier === undefined || identifier === "" || password === undefined || password === "") {
    throw new Error(
      "Console specs need a real user, and `nem e2e-city` makes one. To use another, set " +
        "NEMESIS_E2E_EMAIL and NEMESIS_E2E_PASSWORD. See tests/fixtures/operator.ts and ADR-0079.",
    );
  }
  return { identifier, password };
}

/**
 * Where the signed-in session is kept between tests. Gitignored: the cookie
 * inside is a live credential for the e2e user.
 */
const OPERATOR_STATE = fileURLToPath(
  new URL("../../playwright/.auth/operator.json", import.meta.url),
);

/**
 * How old a cached session may be before the next test signs in again.
 *
 * Below the backend's 900-second access-token lifetime on purpose. Past it the
 * BFF would refresh, the backend would rotate the refresh token, and every
 * later test would present the *old* one from this file, which the backend
 * reads as token theft and answers by revoking the whole family (reuse
 * detection, `identity/sessions.py`).
 */
const OPERATOR_STATE_MAX_AGE_MS = 10 * 60 * 1000;

type Cookies = Parameters<BrowserContext["addCookies"]>[0];

/**
 * A console session for a spec that is testing the console rather than the
 * door: one real sign-in, reused.
 *
 * **Why not sign in per test.** `POST /auth/token` is rate limited per caller
 * (`SIGN_IN_TIER`: a burst of 10, 60 an hour). The console suites have about
 * forty tests, so signing in for each one ran into the limit and every test
 * after the tenth failed with a 429. That limit is right and stays. The specs
 * that are *about* signing in (`console-gate.spec.ts`) still use
 * {@link signInFresh}, so the real path is exercised on every run.
 */
export async function signInAsOperator(page: Page): Promise<void> {
  const cached = await readCachedCookies();
  if (cached !== null) {
    await page.context().addCookies(cached);
    return;
  }
  await signInFresh(page);
  await mkdir(dirname(OPERATOR_STATE), { recursive: true });
  await page.context().storageState({ path: OPERATOR_STATE });
}

async function readCachedCookies(): Promise<Cookies | null> {
  try {
    const { mtimeMs } = await stat(OPERATOR_STATE);
    if (Date.now() - mtimeMs > OPERATOR_STATE_MAX_AGE_MS) return null;
    const state = JSON.parse(await readFile(OPERATOR_STATE, "utf8")) as { cookies: Cookies };
    return state.cookies.length > 0 ? state.cookies : null;
  } catch {
    // No cache yet, or an unreadable one: sign in for real.
    return null;
  }
}

/**
 * Sign in through the real endpoint, with a session of this test's own.
 *
 * For tests that sign out (which revokes the session they used) or that are
 * asserting on sign-in itself.
 */
export async function signInFresh(page: Page): Promise<void> {
  const response = await page.request.post("/api/session", { data: operatorCredentials() });

  if (!response.ok()) {
    // Named rather than left as a bare assertion failure in the first console
    // test that happens to run.
    throw new Error(
      `sign-in failed with ${String(response.status())}. ` +
        "A 401 means the credentials do not match a user in NEMESIS_TENANT_ID; " +
        "a 503 means the deployment has no NEMESIS_CONSOLE_SECRET or NEMESIS_TENANT_ID, " +
        "or the API is down. See ADR-0079.",
    );
  }
}
