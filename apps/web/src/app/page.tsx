import Link from "next/link";

import { DEMO_STORES } from "@/lib/demo-stores";

export default function Home() {
  return (
    <main className="mx-auto max-w-xl px-4 py-16">
      <h1 className="mb-2 text-2xl font-semibold">SolveStar</h1>
      <p className="mb-6 text-muted-foreground">
        Demo storefronts with the SolveStar chat widget embedded.
      </p>
      <ul className="space-y-2">
        {DEMO_STORES.map((store) => (
          <li key={store.slug}>
            <Link className="underline" href={`/demo/${store.slug}`}>
              {store.name}
            </Link>
          </li>
        ))}
      </ul>
    </main>
  );
}
