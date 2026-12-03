// "Try SolveStar": the guided tour of the demo (docs/TRY_SOLVESTAR.md), shown on the site.
// The guide is written with the demo's addresses; they're replaced with this environment's
// own (the site's address, the api's, the inbox's, and Grafana's), so staging and production link to
// themselves. On the demo, its published password replaces asking the host (4.11). Read at
// request time: the image carries the file next to the app.

import { readFile } from "node:fs/promises";
import path from "node:path";

import { headers } from "next/headers";
import Link from "next/link";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

import { Analytics } from "@/components/analytics";
import { apiUrl } from "@/lib/chat";
import { originOf } from "@/lib/console/origin";
import { publicPassword, withPublicPassword } from "@/lib/public-password";

export const metadata = { title: "Try SolveStar" };

const GUIDE = path.join(process.cwd(), "..", "..", "docs", "TRY_SOLVESTAR.md");
const DEMO_WEB = "https://app.solvestar.appliedaieng.com";
const DEMO_INBOX = "https://api.app.solvestar.appliedaieng.com/mailpit/";
const DEMO_GRAFANA = "https://api.app.solvestar.appliedaieng.com/grafana/";
const DEMO_API = "https://api.app.solvestar.appliedaieng.com";

const COMPONENTS: Components = {
  h1: ({ children }) => <h1 className="mb-4 text-3xl font-semibold">{children}</h1>,
  h2: ({ children }) => <h2 className="mt-10 mb-3 text-2xl font-semibold">{children}</h2>,
  h3: ({ children }) => <h3 className="mt-6 mb-2 text-lg font-semibold">{children}</h3>,
  p: ({ children }) => <p className="my-3 leading-7">{children}</p>,
  ul: ({ children }) => <ul className="my-3 list-disc space-y-1 pl-6 leading-7">{children}</ul>,
  ol: ({ children }) => (
    <ol className="my-3 list-decimal space-y-1 pl-6 leading-7">{children}</ol>
  ),
  a: ({ href, children }) => (
    // A new tab for each link: the tour's chats and console sit side by side.
    <a href={href} target="_blank" rel="noreferrer" className="underline">
      {children}
    </a>
  ),
  code: ({ children }) => (
    <code className="rounded bg-stone-100 px-1 py-0.5 text-[0.9em] break-words">{children}</code>
  ),
  table: ({ children }) => (
    <div className="my-4 overflow-x-auto">
      <table className="w-full border-collapse text-sm">{children}</table>
    </div>
  ),
  th: ({ children }) => (
    <th className="border-b px-3 py-2 text-left font-semibold">{children}</th>
  ),
  td: ({ children }) => <td className="border-b px-3 py-2 align-top">{children}</td>,
};

export default async function TrySolveStar() {
  const web = originOf(await headers(), "http://localhost:3000");
  const api = apiUrl();
  const inbox = process.env.SOLVESTAR_INBOX_URL ?? "http://localhost:8025/";
  const grafana = process.env.SOLVESTAR_GRAFANA_URL ?? "http://localhost:3001/";
  const guide = withPublicPassword(
    (await readFile(GUIDE, "utf8"))
      .replaceAll(DEMO_INBOX, inbox)
      .replaceAll(DEMO_GRAFANA, grafana)
      .replaceAll(DEMO_API, api)
      .replaceAll(DEMO_WEB, web),
    publicPassword(),
  );

  return (
    <main className="mx-auto max-w-3xl px-4 py-12">
      <p className="mb-6 text-sm">
        <Link className="underline" href="/">
          SolveStar
        </Link>
      </p>
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={COMPONENTS}>
        {guide}
      </ReactMarkdown>
      <Analytics notice />
    </main>
  );
}
