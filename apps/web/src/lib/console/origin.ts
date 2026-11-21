// The console's own address, for its redirects (sign-in, sign-out).

import type { NextRequest } from "next/server";

/** The address the browser used for this app: from the Host header, or the load balancer's
 * X-Forwarded-Host and X-Forwarded-Proto. Not `request.nextUrl.origin`, which in the image's
 * standalone server is the address it listens on (http://0.0.0.0:3000). A forged host can't
 * take a sign-in elsewhere: the identity provider accepts only its registered redirects. */
export function publicOrigin(request: NextRequest): string {
  const host = request.headers.get("x-forwarded-host") ?? request.headers.get("host");
  if (!host) {
    return request.nextUrl.origin;
  }
  const proto = request.headers.get("x-forwarded-proto") ?? request.nextUrl.protocol.replace(":", "");
  return `${proto.split(",")[0].trim()}://${host.split(",")[0].trim()}`;
}
