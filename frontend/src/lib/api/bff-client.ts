"use client";

/**
 * The browser's side of the D1 routes — `fetch` to this application's own BFF,
 * never to the API (§E14.1, ADR-0040).
 *
 * Two functions because every D1 screen does exactly two things: read a JSON
 * document, and send a write that either succeeds with a body or is refused
 * with a sentence. A refusal throws an `Error` whose message is the problem
 * document's `detail` (or `title`), which `server/bff.ts` has already reduced
 * to what is safe to show. An empty message means there was no sentence — a
 * network failure — and the caller renders its own.
 */

export function detailOf(body: unknown): string | null {
  if (typeof body !== "object" || body === null) return null;
  const document = body as Record<string, unknown>;
  for (const field of ["detail", "title"] as const) {
    const value = document[field];
    if (typeof value === "string" && value !== "") return value;
  }
  return null;
}

export async function readJson<T>(path: string, headers?: HeadersInit): Promise<T> {
  const response = await fetch(path, { cache: "no-store", ...(headers ? { headers } : {}) });
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(detailOf(body) ?? "");
  return body as T;
}

export async function writeJson<T>(
  path: string,
  body: unknown,
  options: { readonly method?: "POST" | "DELETE"; readonly headers?: HeadersInit } = {},
): Promise<T> {
  const headers = new Headers(options.headers);
  if (body !== null) headers.set("Content-Type", "application/json");
  const response = await fetch(path, {
    method: options.method ?? "POST",
    headers,
    ...(body === null ? {} : { body: JSON.stringify(body) }),
  });
  const parsed: unknown = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) throw new Error(detailOf(parsed) ?? "");
  return parsed as T;
}
