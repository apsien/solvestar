// The demo storefronts: simple pages for the two Eastwind brands that embed the widget the
// way a real store would. Products are illustrative, not read from the simulated store.

import { readFile } from "node:fs/promises";
import path from "node:path";

import { parse } from "yaml";

export type DemoStore = {
  slug: string;
  tenant: string;
  name: string;
  tagline: string;
  color: string;
  products: { name: string; price: string }[];
};

export const DEMO_STORES: DemoStore[] = [
  {
    slug: "outdoor",
    tenant: "eastwind-outdoor",
    name: "Eastwind Outdoor",
    tagline: "Gear for the trail, the camp, and everything between.",
    color: "#2f5d50",
    products: [
      { name: "Ridgeline 2P Tent", price: "$249.95" },
      { name: "Summit 20°F Sleeping Bag", price: "$189.00" },
      { name: "Granite Mid Hiking Boot", price: "$159.95" },
      { name: "Trailhead 45L Backpack", price: "$179.00" },
      { name: "Stormline Rain Jacket", price: "$139.95" },
      { name: "Basecamp Headlamp", price: "$39.95" },
    ],
  },
  {
    slug: "home",
    tenant: "eastwind-home",
    name: "Eastwind Home",
    tagline: "Bedding, kitchen, and decor for rooms you love.",
    color: "#9a4a2f",
    products: [
      { name: "Linen Duvet Cover, Queen", price: "$169.00" },
      { name: "Hand-Loomed Wool Rug, 8×10", price: "$449.00" },
      { name: "Enameled Dutch Oven, 5.5 qt", price: "$119.95" },
      { name: "Waffle Bath Towel Set", price: "$59.00" },
      { name: "Ceramic Table Lamp", price: "$89.95" },
      { name: "Oak Floating Shelf", price: "$74.00" },
    ],
  },
];

/** The store's public widget key, from its tenant configuration. */
export async function widgetKey(tenant: string): Promise<string> {
  const file = path.join(process.cwd(), "..", "..", "config", "tenants", tenant, "tenant.yaml");
  const config = parse(await readFile(file, "utf8"));
  return config.chat.widget_key;
}
