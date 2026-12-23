import { crossSite, noContent, problem, readObject, refusal, sameOrigin } from "@/server/bff";
import { noOperatorSession, operatorHeaders } from "@/server/console-session";
import { upstream } from "@/server/upstream";

/**
 * Change the signed-in user's own password — ADR-0079's follow-up, Phase 13.
 *
 * The current password is required even though the caller holds a session
 * (`auth.change_password`): a session is a bearer credential that might be
 * stolen, and the first thing an attacker does with one is lock the owner out.
 * On success the upstream revokes every **other** session of this user and
 * keeps this one, so the officer who changed it stays signed in and a
 * terminal they walked away from does not.
 *
 * **The passwords are never logged, echoed or forwarded anywhere else.** The
 * body is read, bounded, and handed to the one upstream call. A refusal is
 * reported by its status and the upstream's own sentence — which for a 422 is
 * the password policy ("at least 12 characters"), written for this person —
 * and never by repeating what was typed.
 */

/** `ChangePasswordRequest` bounds both fields at 1024. */
const MAX = 1024;

export async function POST(request: Request): Promise<Response> {
  if (!sameOrigin(request)) return crossSite();
  const headers = await operatorHeaders();
  if (headers === null) return noOperatorSession();

  const body = await readObject(request);
  const current = body?.["current_password"];
  const next = body?.["new_password"];
  if (
    typeof current !== "string" ||
    typeof next !== "string" ||
    current === "" ||
    next === "" ||
    current.length > MAX ||
    next.length > MAX
  ) {
    return problem(422, "Both the current and the new password are needed.");
  }
  if (current === next) {
    return problem(422, "The new password is the same as the current one.");
  }

  const { error, response } = await upstream.POST("/api/v1/auth/password", {
    headers,
    body: { current_password: current, new_password: next },
    cache: "no-store",
  });

  if (response.status === 401) {
    // Almost always the *current password* was wrong: the session cookie was
    // just read and is refreshed by the proxy before it lapses. The other
    // cause — the session revoked in the last few seconds — is named in the
    // detail rather than guessed at, so the sentence is true either way.
    return problem(
      401,
      "The current password was not accepted.",
      "If you were signed out elsewhere just now, sign in again and retry.",
    );
  }
  if (!response.ok) return refusal(response, error, "The password was not changed.");
  return noContent();
}
