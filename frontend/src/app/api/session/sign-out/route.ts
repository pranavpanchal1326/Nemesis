import { problem, sameOrigin, seeOther, signOut } from "@/server/session-route";

/**
 * Sign out, for the console's button — ADR-0079.
 *
 * A separate path rather than `DELETE /api/session` because an HTML form can
 * only `GET` or `POST`, and the button works with JavaScript disabled like the
 * door it pairs with. Not `GET`: signing somebody out is a state change, and a
 * `GET` would let any page on the internet sign a console user out with an
 * `<img>` tag. The same-origin check covers the cross-site form.
 */
export async function POST(request: Request): Promise<Response> {
  if (!sameOrigin(request)) return problem(403, "That request was refused.");
  await signOut();
  return seeOther("/sign-in?signedOut=1");
}
