import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { mayOpen, SCREENS } from "@/console/screens";
import type { components } from "@/generated/api";
import { consoleAuthConfig, toOperator } from "@/server/console-session";
import { refreshTokens, resetRefreshFlights, ROTATION_GRACE_MS } from "@/server/session-refresh";
import { sameOrigin } from "@/server/session-route";
import {
  needsRefresh,
  openTokens,
  REFRESH_LEEWAY_SECONDS,
  sealTokens,
  sessionCookieOptions,
  tokensFromResponse,
  type ConsoleTokens,
} from "@/server/session-seal";

/**
 * ADR-0079 — the console signs a *person* in, through Phase 13.
 *
 * **What this file is for, and what it deliberately cannot test.** The gate —
 * a layout redirect after `GET /auth/session`, and a refusal inside
 * `operatorHeaders()` — needs a request and a live API, and it is asserted in
 * `tests/console-gate.spec.ts` against a real browser. What lives here is the
 * half that has no request: the sealed cookie's security properties, the
 * single-flight refresh that stops a page load from tripping the backend's
 * reuse detection, and the rendering decisions made from the permission set.
 * Each case is a specific way the session could be forged, leak, outlive its
 * welcome, or sign somebody out by accident.
 */

const SECRET = "test-secret-not-the-deployment-one";
const NOW = 1_800_000_000;

const TOKENS: ConsoleTokens = {
  accessToken: "access.jwt.value",
  accessExpiresAt: NOW + 900,
  refreshToken: "refresh-token-value",
  refreshExpiresAt: NOW + 1_209_600,
};

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("the sealed cookie keeps the tokens secret and unforgeable", () => {
  it("opens what it sealed", () => {
    expect(openTokens(SECRET, sealTokens(SECRET, TOKENS), NOW)).toEqual(TOKENS);
  });

  it("does not carry the tokens in readable form", () => {
    // The reason this is encrypted rather than signed: a cookie that leaks to
    // a proxy log or a HAR file must not leak a bearer token with it.
    const sealed = sealTokens(SECRET, TOKENS);
    expect(sealed).not.toContain(TOKENS.accessToken);
    expect(sealed).not.toContain(TOKENS.refreshToken);
    expect(Buffer.from(sealed.split(".")[2] ?? "", "base64url").toString("latin1")).not.toContain(
      "refresh-token-value",
    );
  });

  it("refuses a cookie sealed with a different key", () => {
    expect(openTokens(SECRET, sealTokens("someone-elses-secret", TOKENS), NOW)).toBeNull();
  });

  it("refuses a cookie with a single altered byte", () => {
    const [scheme, iv, body] = sealTokens(SECRET, TOKENS).split(".");
    const bytes = Buffer.from(body ?? "", "base64url");
    bytes[0] = (bytes[0] ?? 0) ^ 0x01;
    const tampered = `${scheme ?? ""}.${iv ?? ""}.${bytes.toString("base64url")}`;
    expect(openTokens(SECRET, tampered, NOW)).toBeNull();
  });

  it("refuses an ADR-0062 cookie, so the migration reads as signed out", () => {
    expect(openTokens(SECRET, "v1.eyJpYXQiOjF9.c2lnbmF0dXJl", NOW)).toBeNull();
  });

  it("answers garbage with null rather than throwing", () => {
    // A throw here would be a 500 anybody could trigger with a cookie header.
    for (const value of ["", "x", "v2..", "v2.AAAA.AAAA", "v2.!!!.???", "a.b.c.d", undefined]) {
      expect(openTokens(SECRET, value, NOW)).toBeNull();
    }
  });

  it("still opens with an expired access token — that is when a refresh is due", () => {
    const sealed = sealTokens(SECRET, TOKENS);
    expect(openTokens(SECRET, sealed, TOKENS.accessExpiresAt + 10)).not.toBeNull();
  });

  it("is no session once the refresh token has expired", () => {
    const sealed = sealTokens(SECRET, TOKENS);
    expect(openTokens(SECRET, sealed, TOKENS.refreshExpiresAt)).toBeNull();
  });
});

describe("expiry is computed from the backend's relative seconds", () => {
  it("adds expires_in to the moment the response arrived", () => {
    const body: components["schemas"]["TokenResponse"] = {
      access_token: "a",
      expires_in: 900,
      refresh_token: "r",
      refresh_expires_in: 3600,
    };
    expect(tokensFromResponse(body, NOW)).toEqual({
      accessToken: "a",
      accessExpiresAt: NOW + 900,
      refreshToken: "r",
      refreshExpiresAt: NOW + 3600,
    });
  });

  it("refreshes ahead of expiry, not after it", () => {
    expect(needsRefresh(TOKENS, TOKENS.accessExpiresAt - REFRESH_LEEWAY_SECONDS - 1)).toBe(false);
    expect(needsRefresh(TOKENS, TOKENS.accessExpiresAt - REFRESH_LEEWAY_SECONDS)).toBe(true);
    expect(needsRefresh(TOKENS, TOKENS.accessExpiresAt + 1)).toBe(true);
  });
});

describe("a page load refreshes once, not once per request", () => {
  beforeEach(() => {
    resetRefreshFlights();
  });

  function rotatedResponse(): Response {
    return Response.json({
      access_token: "new-access",
      expires_in: 900,
      refresh_token: "new-refresh",
      refresh_expires_in: 1_209_600,
    });
  }

  it("shares one rotation between concurrent requests holding the same token", async () => {
    // The failure this prevents: the backend treats a refresh token presented
    // twice as theft and revokes the whole family, so five parallel requests
    // at minute fifteen would sign the officer out everywhere.
    const fetchImpl = vi.fn(() => Promise.resolve(rotatedResponse()));
    const options = { baseUrl: "http://api.test", fetchImpl };

    const outcomes = await Promise.all(
      Array.from({ length: 5 }, () => refreshTokens("old-refresh", options)),
    );

    expect(fetchImpl).toHaveBeenCalledTimes(1);
    for (const outcome of outcomes) {
      expect(outcome.kind === "rotated" && outcome.tokens.refreshToken).toBe("new-refresh");
    }
  });

  it("hands a late request the pair the first one got, within the grace window", async () => {
    let now = 1_000;
    const fetchImpl = vi.fn(() => Promise.resolve(rotatedResponse()));
    const options = { baseUrl: "http://api.test", fetchImpl, nowMs: () => now };

    await refreshTokens("old-refresh", options);
    now += ROTATION_GRACE_MS - 1;
    const late = await refreshTokens("old-refresh", options);

    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(late.kind).toBe("rotated");
  });

  it("forgets a rotation once the grace window has passed", async () => {
    let now = 1_000;
    const fetchImpl = vi.fn(() => Promise.resolve(rotatedResponse()));
    const options = { baseUrl: "http://api.test", fetchImpl, nowMs: () => now };

    await refreshTokens("old-refresh", options);
    now += ROTATION_GRACE_MS + 1;
    await refreshTokens("old-refresh", options);

    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });

  it("reads a 401 as rejected, so the cookie is dropped", async () => {
    const fetchImpl = vi.fn(() => Promise.resolve(new Response(null, { status: 401 })));
    const outcome = await refreshTokens("revoked", { baseUrl: "http://api.test", fetchImpl });
    expect(outcome.kind).toBe("rejected");
  });

  it("does not remember an outage, so the next request tries again", async () => {
    const fetchImpl = vi
      .fn<() => Promise<Response>>()
      .mockRejectedValueOnce(new TypeError("fetch failed"))
      .mockResolvedValueOnce(rotatedResponse());
    const options = { baseUrl: "http://api.test", fetchImpl };

    expect((await refreshTokens("old-refresh", options)).kind).toBe("unavailable");
    expect((await refreshTokens("old-refresh", options)).kind).toBe("rotated");
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });
});

describe("the deployment fails closed", () => {
  it("names both missing variables", () => {
    vi.stubEnv("NEMESIS_CONSOLE_SECRET", undefined);
    vi.stubEnv("NEMESIS_TENANT_ID", undefined);
    const config = consoleAuthConfig();
    expect(config.kind === "unconfigured" && config.missing).toEqual([
      "NEMESIS_CONSOLE_SECRET",
      "NEMESIS_TENANT_ID",
    ]);
  });

  it("treats an empty secret as absent", () => {
    // The failure this prevents: `NEMESIS_CONSOLE_SECRET=` in a .env file
    // would otherwise seal every cookie under the empty key.
    vi.stubEnv("NEMESIS_CONSOLE_SECRET", "");
    vi.stubEnv("NEMESIS_TENANT_ID", "00000000-0000-0000-0000-000000000001");
    const config = consoleAuthConfig();
    expect(config.kind === "unconfigured" && config.missing).toEqual(["NEMESIS_CONSOLE_SECRET"]);
  });

  it("is configured when both are set", () => {
    vi.stubEnv("NEMESIS_CONSOLE_SECRET", SECRET);
    vi.stubEnv("NEMESIS_TENANT_ID", "00000000-0000-0000-0000-000000000001");
    expect(consoleAuthConfig().kind).toBe("configured");
  });
});

describe("the cookie cannot be read by script or sent cross-site", () => {
  it("is httpOnly, strictly same-site, and lives as long as the refresh token", () => {
    const options = sessionCookieOptions(3600);
    expect(options.httpOnly).toBe(true);
    expect(options.sameSite).toBe("strict");
    expect(options.path).toBe("/");
    expect(options.maxAge).toBe(3600);
  });

  it("is Secure in production", () => {
    vi.stubEnv("NODE_ENV", "production");
    expect(sessionCookieOptions(3600).secure).toBe(true);
  });
});

describe("sign-in and sign-out refuse a cross-site form", () => {
  function post(headers: Record<string, string>): Request {
    return new Request("http://console.test/api/session", { method: "POST", headers });
  }

  it("accepts the same origin", () => {
    expect(sameOrigin(post({ origin: "http://console.test", host: "console.test" }))).toBe(true);
  });

  it("refuses another origin — login CSRF", () => {
    expect(sameOrigin(post({ origin: "https://evil.example", host: "console.test" }))).toBe(false);
  });

  it("accepts a client that sends no Origin, which a browser never omits on a cross-site POST", () => {
    expect(sameOrigin(post({ host: "console.test" }))).toBe(true);
  });
});

describe("the console renders what the person holds, and says who is watching", () => {
  const base: components["schemas"]["SessionResponse"] = {
    user_id: "00000000-0000-0000-0000-000000000001",
    tenant_id: "00000000-0000-0000-0000-000000000002",
    subject: "local:abc",
    display_name: "Asha Kulkarni",
    kind: "operator",
    email: "asha@example.org",
    department_id: null,
    contractor_id: null,
    is_platform: false,
    permissions: ["review:read", "review:decide", "complaints:read"],
    grants: [],
  };

  it("names the person, not the subject", () => {
    expect(toOperator(base).name).toBe("Asha Kulkarni");
    expect(toOperator({ ...base, display_name: null }).name).toBe("asha@example.org");
  });

  it("carries no impersonation on an ordinary session", () => {
    expect(toOperator(base).impersonation).toBeNull();
  });

  it("carries the impersonator, so the banner can name them (G10)", () => {
    const operator = toOperator({
      ...base,
      impersonated_by: "support@nemesis.example",
      impersonation_ends_at: "2026-12-09T12:00:00Z",
      impersonation_allows_writes: false,
    });
    expect(operator.impersonation).toEqual({
      by: "support@nemesis.example",
      endsAt: "2026-12-09T12:00:00Z",
      allowsWrites: false,
    });
  });

  it("shows a reviewer the review queue and not the policy studio", () => {
    const permissions = toOperator(base).permissions;
    const open = SCREENS.filter((screen) => mayOpen(screen, permissions)).map((s) => s.id);
    expect(open).toContain("command");
    expect(open).toContain("review");
    expect(open).not.toContain("policy");
    expect(open).not.toContain("developers");
  });

  it("declares a permission, or deliberately none, for every screen", () => {
    // A new screen added without thinking about who it is for must fail here,
    // not ship visible to everybody by default.
    for (const screen of SCREENS) {
      expect(screen.permission === null || /^[a-z_]+:[a-z_]+$/.test(screen.permission)).toBe(true);
    }
    // `account` is open to everyone on purpose: it reads only the session the
    // shell already holds, and its one write is the user's own password.
    expect(SCREENS.filter((screen) => screen.permission === null).map((s) => s.id)).toEqual([
      "command",
      "account",
    ]);
  });
});
