import Link from "next/link";

import { cn } from "@/lib/utils";

const VIEWS = [
  { label: "Escalations", path: "/escalations" },
  { label: "All conversations", path: "" },
] as const;

export function StoreNav({ store, current }: { store: string; current: "" | "/escalations" }) {
  return (
    <nav className="mb-4 flex gap-4 border-b text-sm" aria-label="Store views">
      {VIEWS.map((view) => (
        <Link
          key={view.label}
          href={`/console/${store}${view.path}`}
          aria-current={view.path === current ? "page" : undefined}
          className={cn(
            "-mb-px border-b-2 px-1 pb-2",
            view.path === current
              ? "border-primary font-medium"
              : "border-transparent text-muted-foreground hover:text-foreground",
          )}
        >
          {view.label}
        </Link>
      ))}
    </nav>
  );
}
