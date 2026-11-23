// The console's own address, for its redirects (sign-in, sign-out).

import type { NextRequest } from "next/server";

/** The address the browser used for this app: from the Host header, or the load balancer's
 * X-Forwarded-Host and X-Forwarded-Proto. Behind CloudFront (AWS, 4.4), the load balancer is
 * reached over plain HTTP and says so in X-Forwarded-Proto, so CloudFront's own
 * CloudFront-Forwarded-Proto comes first. Not `request.nextUrl.origin`, which in the image's
 * standalone server is the address it listens on (http://0.0.0.0:3000). A forged host can't
 * take a sign-in elsewhere: the identity provider accepts only its registered redirects. */
export function publicOrigin(request: NextRequest): string {
  return originOf(request.headers, request.nextUrl.origin);
}

/** The same from a page's request headers (next/headers); `fallback` without a host. */
export function originOf(headers: Pick<Headers, "get">, fallback: string): string {
  const host = headers.get("x-forwarded-host") ?? headers.get("host");
  if (!host) {
    return fallback;
  }
  const proto =
    headers.get("cloudfront-forwarded-proto") ??
    headers.get("x-forwarded-proto") ??
    new URL(fallback).protocol.replace(":", "");
  return `${proto.split(",")[0].trim()}://${host.split(",")[0].trim()}`;
}
