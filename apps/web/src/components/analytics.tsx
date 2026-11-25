// Site analytics (4.9): on the demo's public pages (the home page, /try, the storefronts),
// when SOLVESTAR_ANALYTICS_WEBSITE_ID is set (on AWS, and locally with Umami up); never on
// the console or sign-in. public/analytics.js loads Umami's script. With `notice`, a line
// saying so, where the page is about SolveStar (not on the storefronts).

import Script from "next/script";
import { connection } from "next/server";

export async function Analytics({ notice = false }: { notice?: boolean }) {
  // Read per request: the image is the same in every environment.
  await connection();
  const websiteId = process.env.SOLVESTAR_ANALYTICS_WEBSITE_ID;
  if (!websiteId) {
    return null;
  }
  return (
    <>
      {notice && (
        <p className="mt-12 text-xs text-muted-foreground">
          Visits to these pages are counted, without cookies or anything that identifies you.
        </p>
      )}
      <Script src="/analytics.js" data-website-id={websiteId} strategy="afterInteractive" />
    </>
  );
}
