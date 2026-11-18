// Only the sites a store lists (tenant.yaml chat.allowed_origins) may frame its widget: the
// widget page gets a Content-Security-Policy frame-ancestors header for its widget key.

import { NextResponse, type NextRequest } from "next/server";

import { getWidget } from "@/lib/chat";

const CACHE_MS = 60_000;
const origins = new Map<string, { value: string[]; expires: number }>();

export async function proxy(request: NextRequest) {
  const key = request.nextUrl.searchParams.get("key") ?? "";
  const allowed = await allowedOrigins(key);
  const response = NextResponse.next();
  response.headers.set(
    "Content-Security-Policy",
    `frame-ancestors ${allowed.length ? allowed.join(" ") : "'none'"}`,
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
    const value = (await getWidget(key)).allowed_origins;
    origins.set(key, { value, expires: Date.now() + CACHE_MS });
    return value;
  } catch {
    // Unknown key or api unreachable: nobody may frame it (the widget can't work anyway).
    // Not cached, so the widget works again as soon as the api is back.
    return [];
  }
}

export const config = { matcher: "/widget" };
