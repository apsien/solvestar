import type { Metadata } from "next";

import "./globals.css";

export const metadata: Metadata = {
  title: "SolveStar",
  description: "AI customer support: chat widget and demo storefronts",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="antialiased">{children}</body>
    </html>
  );
}
