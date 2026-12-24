import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Single sign-on at the console's door — ADR-0082.
 *
 * The backend's half of the flow is tested where it lives
 * (`backend/tests/`). These are the console's: that it leaves for the
 * provider only from its own form, that it acts on a return only in the browser
 * that left, and that it never draws a button that cannot work.
 */

const jar = vi.hoisted(() => ({
  values: new Map<string, string>(),
  set: vi.fn(),
  delete: vi.fn(),
}));
const api = vi.hoisted(() => ({ GET: vi.fn(), POST: vi.fn() }));

vi.mock("next/headers", () => ({
  cookies: () =>
    Promise.resolve({
      get: (name: string) => {
        const value = jar.values.get(name);
        return value === undefined ? undefined : { name, value };
      },
      set: jar.set,
      delete: jar.delete,
    }),
  headers: () => Promise.resolve(new Headers()),
}));
vi.mock("@/server/upstream", () => ({ upstream: api }));

import { POST as signIn } from "@/app/api/session/route";
import { GET as comeBack } from "@/app/api/session/sso/callback/route";
import { POST as leave } from "@/app/api/session/sso/route";
import { returnedCode, signInProviders, ssoCookieOptions } from "@/server/sso";

const HERE = "https://console.example.org";
const RETURN_TO = `${HERE}/api/session/sso/callback`;
const STATE = "state-this-browser-left-with";

beforeEach(() => {
  vi.stubEnv("NEMESIS_CONSOLE_SECRET", "test-secret-not-the-deployment-one");
  vi.stubEnv("NEMESIS_TENANT_ID", "00000000-0000-0000-0000-000000000001");
  vi.stubEnv("NEMESIS_OIDC_REDIRECT_URI", RETURN_TO);
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetAllMocks();
  jar.values.clear();
});

function form(fields: Record<string, string>, origin = HERE): Request {
  return new Request(`${HERE}/api/session/sso`, {
    method: "POST",
    headers: { origin, host: "console.example.org" },
    body: new URLSearchParams(fields),
  });
}

const back = (query: string): Request => new Request(`${RETURN_TO}?${query}`);
const location = (response: Response): string | null => response.headers.get("location");

describe("the door offers only what can work", () => {
  it("lists the city's providers by the names it registered", async () => {
    api.GET.mockResolvedValue({ data: [{ slug: "pmc", display_name: "PMC Staff" }] });
    expect(await signInProviders()).toEqual([{ slug: "pmc", name: "PMC Staff" }]);
  });

  it("offers nothing, and asks nothing, without a return address", async () => {
    vi.stubEnv("NEMESIS_OIDC_REDIRECT_URI", "");
    expect(await signInProviders()).toEqual([]);
    expect(api.GET).not.toHaveBeenCalled();
  });

  it("falls back to the password form when the API does not answer", async () => {
    api.GET.mockResolvedValue({ error: { status: 503 } });
    expect(await signInProviders()).toEqual([]);
  });
});

describe("leaving for the provider", () => {
  it("sends the browser there, and remembers which flow it started", async () => {
    api.POST.mockResolvedValue({
      data: { authorization_url: "https://idp.example.org/authorize?x=1", state: STATE },
    });
    const response = await leave(form({ provider: "pmc" }));

    expect(response.status).toBe(303);
    expect(location(response)).toBe("https://idp.example.org/authorize?x=1");
    expect(api.POST).toHaveBeenCalledWith(
      "/api/v1/auth/oidc/start",
      expect.objectContaining({ body: { provider: "pmc", redirect_uri: RETURN_TO } }),
    );
    expect(jar.set).toHaveBeenCalledWith("nemesis_sso", STATE, ssoCookieOptions());
  });

  it("refuses a form on another site", async () => {
    const response = await leave(form({ provider: "pmc" }, "https://evil.example.com"));
    expect(response.status).toBe(403);
    expect(api.POST).not.toHaveBeenCalled();
  });

  it("returns to the door when the backend will not start the flow", async () => {
    api.POST.mockResolvedValue({ error: { status: 404 } });
    expect(location(await leave(form({ provider: "gone" })))).toBe("/sign-in?refused=sso");
    expect(jar.set).not.toHaveBeenCalled();
  });

  it("keeps its cookie out of script, on two routes, for five minutes", () => {
    expect(ssoCookieOptions()).toMatchObject({
      httpOnly: true,
      sameSite: "lax",
      path: "/api/session/sso",
      maxAge: 300,
    });
  });
});

describe("coming back", () => {
  it("exchanges the code, seals the session, and lands on a page of ours", async () => {
    jar.values.set("nemesis_sso", STATE);
    api.POST.mockResolvedValue({
      data: {
        access_token: "access",
        expires_in: 900,
        refresh_token: "refresh",
        refresh_expires_in: 3600,
      },
    });
    const response = await comeBack(back(`state=${STATE}&code=abc`));

    expect(api.POST).toHaveBeenCalledWith(
      "/api/v1/auth/oidc/callback",
      expect.objectContaining({ body: { state: STATE, code: "abc" } }),
    );
    // Not /console: a strict cookie is withheld for the rest of this chain.
    expect(location(response)).toBe("/sign-in/welcome");
    expect(jar.set).toHaveBeenCalledWith(
      "nemesis_console",
      expect.not.stringContaining("refresh"),
      expect.objectContaining({ httpOnly: true, sameSite: "strict" }),
    );
  });

  it.each([
    ["a browser that never left (login CSRF)", undefined, `state=${STATE}&code=abc`],
    ["another flow's state", "some-other-state", `state=${STATE}&code=abc`],
    ["a refusal from the provider", STATE, `state=${STATE}&error=access_denied`],
    ["no state at all", STATE, "code=abc"],
  ])("exchanges nothing for %s", async (_name, cookie, query) => {
    if (cookie !== undefined) jar.values.set("nemesis_sso", cookie);
    const response = await comeBack(back(query));
    expect(location(response)).toBe("/sign-in?refused=sso");
    expect(api.POST).not.toHaveBeenCalled();
    expect(jar.set).not.toHaveBeenCalled();
  });

  it("spends the flow's cookie even when the exchange is refused", async () => {
    jar.values.set("nemesis_sso", STATE);
    api.POST.mockResolvedValue({ error: { status: 401 } });
    expect(location(await comeBack(back(`state=${STATE}&code=abc`)))).toBe("/sign-in?refused=sso");
    expect(jar.delete).toHaveBeenCalledWith({ name: "nemesis_sso", path: "/api/session/sso" });
    expect(jar.set).not.toHaveBeenCalled();
  });

  it("refuses a code longer than the backend accepts", () => {
    const params = new URLSearchParams({ state: STATE, code: "x".repeat(4097) });
    expect(returnedCode(params, STATE)).toBeNull();
  });
});

describe("where a password sign-in lands (ADR-0083)", () => {
  const door = async (to?: string) =>
    (
      await signIn(
        form({ identifier: "a@example.org", password: "p", ...(to === undefined ? {} : { to }) }),
      )
    ).headers.get("Location");
  const tokens = {
    access_token: "access",
    expires_in: 900,
    refresh_token: "refresh",
    refresh_expires_in: 3600,
  };

  it("is the console, or the field app for a crew that came from it", async () => {
    api.POST.mockResolvedValue({ data: tokens });
    expect(await door()).toBe("/console");
    expect(await door("field")).toBe("/field");
  });

  it("is a flag and never an address, so it cannot send anybody elsewhere", async () => {
    api.POST.mockResolvedValue({ data: tokens });
    expect(await door("https://evil.example")).toBe("/console");
    expect(await door("//evil.example")).toBe("/console");
  });

  it("is still the field app after a password was mistyped", async () => {
    api.POST.mockResolvedValue({ response: new Response(null, { status: 401 }) });
    expect(await door("field")).toBe("/sign-in?refused=refused&to=field");
  });
});
