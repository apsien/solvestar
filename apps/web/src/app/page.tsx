import Link from "next/link";

import { Analytics } from "@/components/analytics";
import { DEMO_STORES } from "@/lib/demo-stores";

export default function Home() {
  return (
    <main className="mx-auto max-w-xl px-4 py-16">
      <h1 className="mb-2 text-2xl font-semibold">SolveStar</h1>
      <p className="mb-4 text-muted-foreground">
        An AI customer-support agent for online stores. It answers customers in a chat on the
        store&apos;s website and by email, looks up their orders, and makes changes such as
        cancellations and refunds, within rules the store sets. The support team works
        alongside it in a console.
      </p>
      <p className="mb-6 text-muted-foreground">
        This is a live demo with two pretend stores, Eastwind Outdoor and Eastwind Home. Their
        customers and orders are made up; the AI is real.
      </p>
      <p className="mb-8">
        <Link
          className="inline-block rounded-md bg-primary px-4 py-2 font-medium text-primary-foreground"
          href="/try"
        >
          Take the tour
        </Link>
      </p>
      <h2 className="mb-2 font-semibold">The demo stores</h2>
      <ul className="mb-6 space-y-2">
        {DEMO_STORES.map((store) => (
          <li key={store.slug}>
            <Link className="underline" href={`/demo/${store.slug}`}>
              {store.name}
            </Link>
          </li>
        ))}
      </ul>
      <h2 className="mb-2 font-semibold">For the support team</h2>
      <p>
        <Link className="underline" href="/console">
          The console
        </Link>
      </p>
      <Analytics notice />
    </main>
  );
}
