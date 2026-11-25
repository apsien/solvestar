import Script from "next/script";
import { notFound } from "next/navigation";

import { Analytics } from "@/components/analytics";
import { DEMO_STORES, widgetKey } from "@/lib/demo-stores";

export function generateStaticParams() {
  return DEMO_STORES.map((store) => ({ store: store.slug }));
}

export async function generateMetadata({ params }: { params: Promise<{ store: string }> }) {
  const { store: slug } = await params;
  const store = DEMO_STORES.find((s) => s.slug === slug);
  return { title: store ? `${store.name} (demo)` : "Not found" };
}

export default async function DemoStorePage({ params }: { params: Promise<{ store: string }> }) {
  const { store: slug } = await params;
  const store = DEMO_STORES.find((s) => s.slug === slug);
  if (!store) {
    notFound();
  }
  const key = await widgetKey(store.tenant);

  return (
    <div className="min-h-dvh bg-stone-50">
      <header style={{ backgroundColor: store.color }} className="text-white">
        <div className="mx-auto max-w-5xl px-4 py-4 sm:px-6">
          <p className="text-lg font-semibold">{store.name}</p>
        </div>
      </header>
      <main className="mx-auto max-w-5xl px-4 py-10 sm:px-6">
        <p className="mb-2 text-xs tracking-wide text-stone-500 uppercase">
          Demo store with simulated data
        </p>
        <h1 className="mb-8 text-3xl font-semibold text-stone-900">{store.tagline}</h1>
        <ul className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {store.products.map((product) => (
            <li key={product.name} className="rounded-lg border bg-white p-4">
              <div
                className="mb-3 aspect-[4/3] rounded-md opacity-15"
                style={{ backgroundColor: store.color }}
                aria-hidden
              />
              <p className="font-medium text-stone-900">{product.name}</p>
              <p className="text-sm text-stone-600">{product.price}</p>
            </li>
          ))}
        </ul>
        <p className="mt-10 text-sm text-stone-600">
          Questions about an order, shipping, or returns? Use the chat button in the corner.
        </p>
      </main>
      <Script src="/widget.js" data-key={key} data-color={store.color} strategy="afterInteractive" />
      <Analytics />
    </div>
  );
}
