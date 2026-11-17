"""Product catalog templates for the two Eastwind stores.

Each model is expanded into one SKU per combination of its category's variant axes.
"""

from dataclasses import dataclass
from itertools import product


@dataclass(frozen=True)
class Category:
    code: str
    name: str
    price_range: tuple[int, int]  # whole dollars
    warranty_months: int
    models: tuple[str, ...]
    variant_axes: tuple[tuple[str, ...], ...] = ()

    def variants(self) -> list[str]:
        if not self.variant_axes:
            return [""]
        return [" / ".join(combo) for combo in product(*self.variant_axes)]


_MENS_WOMENS = ("Men's", "Women's")

OUTDOOR = (
    Category(
        "TNT",
        "Tents",
        (150, 650),
        24,
        (
            "Ridgeline 1P Tent",
            "Ridgeline 2P Tent",
            "Trailhead Ultralight 2P Tent",
            "Summit 3P Tent",
            "Basecamp 4P Tent",
            "Canyon 6P Family Tent",
        ),
        (("Sage", "Sand"),),
    ),
    Category(
        "BAG",
        "Sleeping Bags",
        (70, 450),
        24,
        (
            "Glacier 0°F Down Sleeping Bag",
            "Alpine 15°F Down Sleeping Bag",
            "Alpine 30°F Down Sleeping Bag",
            "Meadow 40°F Synthetic Sleeping Bag",
        ),
        (("Regular", "Long"),),
    ),
    Category(
        "PCK",
        "Backpacks",
        (60, 300),
        60,
        (
            "Ridge Runner 18L Hydration Pack",
            "Switchback 28L Daypack",
            "Switchback 40L Pack",
            "Traverse 55L Backpack",
            "Traverse 65L Backpack",
        ),
        (("Slate", "Rust", "Forest"),),
    ),
    Category(
        "JKT",
        "Jackets",
        (80, 300),
        12,
        (
            "Stormline Rain Jacket",
            "Cirrus Down Jacket",
            "Ember Fleece Jacket",
            "Windward Softshell Jacket",
        ),
        (_MENS_WOMENS, ("S", "M", "L")),
    ),
    Category(
        "FTW",
        "Footwear",
        (70, 230),
        12,
        (
            "Granite Mid Hiking Boot",
            "Trailblaze Low Hiking Shoe",
            "Cascade Waterproof Boot",
            "Riverbed Water Sandal",
        ),
        (_MENS_WOMENS, ("7", "8", "9", "10", "11")),
    ),
    Category(
        "KIT",
        "Camp Kitchen",
        (20, 150),
        12,
        (
            "Firefly Backpacking Stove",
            "Basecamp Two-Burner Stove",
            "Titanium Cook Pot 750ml",
            "Nesting Cookset 4-Piece",
            "Insulated Camp Mug",
        ),
    ),
    Category(
        "LGT",
        "Lighting",
        (25, 80),
        12,
        ("Beacon 400 Headlamp", "Beacon 800 Rechargeable Headlamp", "Glow Camp Lantern"),
    ),
    Category(
        "ACC",
        "Accessories",
        (15, 150),
        12,
        (
            "Carbon Trekking Poles",
            "Aluminum Trekking Poles",
            "Compact Water Filter",
            "Merino Hiking Socks 2-Pack",
            "Dry Bag 20L",
            "Packable Camp Chair",
            "Inflatable Sleeping Pad",
            "Self-Inflating Sleeping Pad",
        ),
    ),
)

HOME = (
    Category(
        "BED",
        "Bedding",
        (70, 300),
        12,
        (
            "Percale Sheet Set",
            "Sateen Sheet Set",
            "Linen Duvet Cover",
            "Down Alternative Comforter",
            "Organic Cotton Quilt",
        ),
        (("Twin", "Queen", "King"), ("White", "Fog")),
    ),
    Category(
        "BTH",
        "Bath",
        (25, 90),
        12,
        ("Turkish Cotton Towel Set", "Waffle Bath Robe", "Cotton Bath Mat"),
        (("White", "Sage", "Charcoal"),),
    ),
    Category(
        "CKW",
        "Cookware",
        (35, 400),
        120,
        (
            "Tri-Ply Stainless 10-Piece Set",
            "Cast Iron Skillet 10in",
            "Cast Iron Skillet 12in",
            "Nonstick Fry Pan 10in",
            "Enameled Dutch Oven 5.5qt",
        ),
    ),
    Category(
        "KTN",
        "Kitchen",
        (25, 160),
        12,
        (
            "Chef's Knife 8in",
            "Bamboo Cutting Board",
            "Stoneware Dinnerware Set 16-Piece",
            "Glass Storage Containers 10-Piece",
        ),
    ),
    Category(
        "LMP",
        "Lighting",
        (90, 250),
        12,
        ("Arc Floor Lamp", "Ceramic Table Lamp", "Rattan Pendant Light"),
        (("Brass", "Black"),),
    ),
    Category(
        "RUG",
        "Rugs",
        (100, 600),
        12,
        ("Woven Jute Rug", "Moroccan Wool Rug", "Washable Flatweave Rug"),
        (("5x8", "8x10"), ("Natural", "Ivory")),
    ),
    Category(
        "FRN",
        "Furniture",
        (150, 700),
        24,
        ("Oak Side Table", "Upholstered Accent Chair", "Five-Tier Bookshelf", "Storage Bench"),
        (("Natural", "Walnut"),),
    ),
    Category(
        "DCR",
        "Decor",
        (20, 150),
        12,
        ("Linen Pillow Cover", "Chunky Knit Throw", "Ceramic Vase", "Round Wall Mirror 30in"),
        (("Oat", "Clay", "Charcoal"),),
    ),
)

CATALOGS = {"outdoor": OUTDOOR, "home": HOME}
