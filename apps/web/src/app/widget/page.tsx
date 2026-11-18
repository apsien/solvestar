import { ChatWidget } from "@/components/chat-widget";

export const metadata = { title: "Chat" };

// /widget?key=<widget key>: the page widget.js loads in an iframe. proxy.ts limits which
// sites may frame it.
export default async function WidgetPage({
  searchParams,
}: {
  searchParams: Promise<{ key?: string }>;
}) {
  const { key } = await searchParams;
  if (!key) {
    return <p className="p-6 text-sm">Missing widget key.</p>;
  }
  return <ChatWidget widgetKey={key} />;
}
