// Signs out of the console and of the identity provider, then back to the home page.

import { NextResponse, type NextRequest } from "next/server";

import { signOutUrl } from "@/lib/console/oidc";
import { publicOrigin } from "@/lib/console/origin";
import { ID_COOKIE, SESSION_COOKIE, unseal } from "@/lib/console/session";

export async function POST(request: NextRequest) {
  const home = new URL("/", publicOrigin(request));
  const idToken = unseal<string>(request.cookies.get(ID_COOKIE)?.value) ?? undefined;
  // Without the identity provider, at least the console's own session ends.
  const url = await signOutUrl(idToken, home.href).catch(() => null);
  const response = NextResponse.redirect(url ?? home, 303);
  response.cookies.delete(SESSION_COOKIE);
  response.cookies.delete(ID_COOKIE);
  return response;
}
