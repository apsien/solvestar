import Link from "next/link";
import { connection } from "next/server";

import { Analytics } from "@/components/analytics";
import { DEMO_STORES } from "@/lib/demo-stores";
import { publicPassword, STAFF_PHRASE } from "@/lib/public-password";

const VIDEO = "https://youtu.be/Qm2rES4doyc"; // the walkthrough, unlisted on YouTube

const DOES = [
  "Answers customers' queries (returns, refunds, etc.)",
  "Processes customer requests within the store's rules",
  "Hands over to the support team when required",
];

export default async function Home() {
  await connection(); // the password is the running environment's, not the build's
  const password = publicPassword();
  return (
    <main className="mx-auto max-w-3xl px-4 py-16">
      <header className="mb-14 text-center">
        <div aria-hidden className="mb-2 text-5xl text-[#f5b301]">
          ★
        </div>
        <h1 className="mb-2 text-4xl font-semibold">SolveStar</h1>
        <p className="mb-8 text-lg text-neutral-600">AI customer support for online stores</p>
        <a
          className="inline-block rounded-md bg-primary px-5 py-2.5 font-medium text-primary-foreground"
          href={VIDEO}
          target="_blank"
          rel="noreferrer"
        >
          Video Walkthrough
        </a>
      </header>

      <section className="mb-14">
        <h2 className="mb-4 text-xl font-semibold">What it does</h2>
        <ul className="grid gap-4 sm:grid-cols-3">
          {DOES.map((item) => (
            <li key={item} className="rounded-lg border bg-muted p-5 font-medium leading-7">
              {item}
            </li>
          ))}
        </ul>
      </section>

      <section className="mb-14">
        <h2 className="mb-2 text-xl font-semibold">The demo stores</h2>
        <p className="mb-4 text-neutral-600">
          This is a live demo with two stores. Their customers and orders are made up; the
          AI is real.
        </p>
        <ul className="grid gap-4 sm:grid-cols-2">
          {DEMO_STORES.map((store) => (
            <li key={store.slug}>
              <Link
                className="block h-full rounded-lg border p-5 hover:bg-muted"
                style={{ borderTop: `4px solid ${store.color}` }}
                href={`/demo/${store.slug}`}
              >
                <span className="mb-1 block font-semibold">{store.name}</span>
                <span className="text-neutral-600">{store.tagline}</span>
              </Link>
            </li>
          ))}
        </ul>
      </section>

      <section>
        <h2 className="mb-2 text-xl font-semibold">For the support team</h2>
        <p>
          <Link className="underline" href="/console">
            The console
          </Link>
        </p>
        <p className="mt-2 text-neutral-600">
          Sign in as <code>sam</code> (supervisor) or <code>olivia</code> (agent) with{" "}
          {password ? (
            <>
              the password <code>{password}</code>
            </>
          ) : (
            STAFF_PHRASE
          )}
          .
        </p>
      </section>

      <p className="mt-14 text-center">
        <Link
          className="inline-block rounded-md bg-primary px-5 py-2.5 font-medium text-primary-foreground"
          href="/try"
        >
          Take the tour
        </Link>
      </p>
      <Analytics />
    </main>
  );
}
