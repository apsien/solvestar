// Runs before two kinds of page:
// - /widget: only the sites a store lists (tenant.yaml chat.allowed_origins), and this app's
//   own demo storefronts, may frame its widget, so the page gets a Content-Security-Policy
//   frame-ancestors header for its key.
// - /console: the user must be signed in (otherwise off to sign in), and an access token
//   about to expire is refreshed here, since pages can read cookies but not set them.

import { NextResponse, type NextRequest } from "next/server";

import { apiUrl, getWidget } from "@/lib/chat";
import { needsRefresh, refreshed } from "@/lib/console/oidc";
import { publicOrigin } from "@/lib/console/origin";
import {
  COOKIE_OPTIONS,
  SESSION_COOKIE,
  SESSION_MAX_AGE,
  type Session,
  seal,
  unseal,
} from "@/lib/console/session";

const CACHE_MS = 60_000;
const origins = new Map<string, { value: string[]; expires: number }>();

export async function proxy(request: NextRequest) {
  return request.nextUrl.pathname === "/widget" ? widget(request) : consolePage(request);
}

async function consolePage(request: NextRequest) {
  const login = new URL("/auth/login", publicOrigin(request));
  login.searchParams.set("returnTo", request.nextUrl.pathname + request.nextUrl.search);
  let session = unseal<Session>(request.cookies.get(SESSION_COOKIE)?.value);
  if (session && needsRefresh(session)) {
    session = await refreshed(session);
    if (session) {
      // The page reads the new token from the request; the browser keeps it from the response.
      const sealed = seal(session);
      request.cookies.set(SESSION_COOKIE, sealed);
      const response = NextResponse.next({ request: { headers: request.headers } });
      response.cookies.set(SESSION_COOKIE, sealed, { ...COOKIE_OPTIONS, maxAge: SESSION_MAX_AGE });
      return response;
    }
  }
  return session ? NextResponse.next() : NextResponse.redirect(login);
}

async function widget(request: NextRequest) {
  const key = request.nextUrl.searchParams.get("key") ?? "";
  const allowed = await allowedOrigins(key);
  const response = NextResponse.next();
  response.headers.set(
    "Content-Security-Policy",
    `frame-ancestors ${allowed.length ? ["'self'", ...allowed].join(" ") : "'none'"}`,
  );
  return response;
}

async function allowedOrigins(key: string): Promise<string[]> {
  const cached = origins.get(key);
  if (cached && cached.expires > Date.now()) {
    return cached.value;
  }
  if (!key) {
    return [];
  }
  try {
    const value = (await getWidget(apiUrl(), key)).allowed_origins;
    origins.set(key, { value, expires: Date.now() + CACHE_MS });
    return value;
  } catch {
    // Unknown key or api unreachable: nobody may frame it (the widget can't work anyway).
    // Not cached, so the widget works again as soon as the api is back.
    return [];
  }
}

export const config = { matcher: ["/widget", "/console/:path*"] };
