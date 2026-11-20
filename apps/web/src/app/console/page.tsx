import Link from "next/link";

import { type Me, consoleApi } from "@/lib/console/api";

export default async function ConsoleHome() {
  const me = await consoleApi<Me>("/me");
  if (me === "forbidden") {
    return null; // the layout explains
  }

  return (
    <>
      <h1 className="mb-6 text-2xl font-semibold">Your stores</h1>
      {me.stores.length === 0 ? (
        <p className="text-muted-foreground">You aren&apos;t in any store yet.</p>
      ) : (
        <ul className="grid gap-3 sm:grid-cols-2">
          {me.stores.map((store) => (
            <li key={store.id}>
              <Link
                href={`/console/${store.id}/escalations`}
                className="block rounded-lg border bg-white p-4 hover:bg-accent"
              >
                <span className="font-medium">{store.name}</span>
                <span className="block text-sm text-muted-foreground">
                  Escalations and conversations
                </span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
