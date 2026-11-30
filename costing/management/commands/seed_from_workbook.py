"""One-time starting data from the master workbook: product names, listing IDs, categories, and the
supply list from the Stock tab. No costs or prices are guessed; those get typed into the app.

    uv run python manage.py seed_from_workbook
"""
import sys
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from costing.models import KitLine, Package, PackageLine, Product, ShopSettings, Supply, Variant

ROOT = Path(__file__).resolve().parents[4]            # ~/3D Mountables
WORKBOOK = ROOT / "3D Mountables Master 2026.xlsx"
SKIP = {"Design Fee"}                                   # not a physical product

SUPPLIES = [
    ("PLA filament", "filament", "g", "Blended price per gram. Add other filaments (PETG, silk…) if they cost differently."),
    ("Command Large Picture Hanging Strips", "adhesive", "pair", "One pair = the 2 strips that lock together."),
    ("Alcohol prep pad", "kit", "each", ""),
    ("Bubble level", "kit", "each", "One per order."),
    ("Insert card", "kit", "each", "One per order."),
    ("Bubble mailer", "packaging", "each", "Rename or split by size (6×9, 8.5×12…) as needed."),
]
KIT = ["Bubble level", "Insert card"]

MINIFIG = {
    "name": "Minifigure Wall Display", "category": "LEGO",
    "notes": "Plate is genuine LEGO, black or white (buyer's choice). Ships with 2 alcohol pads per shelf.\n"
             "Prices from the Nov 2026 price change ($7/$9/$11/$12 regular).",
    "variants": [("3 figs", "7"), ("5 figs", "9"), ("7 figs", "11"), ("9 figs", "12")],
}


def load_workbook_rows():
    sys.path.insert(0, str(ROOT / "tools" / "_vendor"))
    import openpyxl
    wb = openpyxl.load_workbook(WORKBOOK, read_only=True, data_only=True)

    snapshots = {}
    for row in wb["Listings"].iter_rows(min_row=2, values_only=True):
        when, title, _chars, price = row[0], row[1], row[2], row[3]
        if title and (title not in snapshots or when > snapshots[title][0]):
            snapshots[title] = (when, price, row[9], row[10], row[11], row[12])

    products = []
    header_seen = False
    for row in wb["Products"].iter_rows(values_only=True):
        if row[0] == "Listing ID":
            header_seen = True
            continue
        if header_seen and isinstance(row[0], int) and row[1]:
            products.append({"listing_id": row[0], "name": row[1], "category": row[2] or "",
                             "snapshot": snapshots.get(row[3])})
    return products


def snapshot_note(snap):
    if not snap:
        return ""
    when, price, v1, v1vals, v2, v2vals = snap
    parts = [f"Etsy listing snapshot {when:%b %-d, %Y}: ${price}"]
    for name, vals in ((v1, v1vals), (v2, v2vals)):
        if name and vals:
            parts.append(f"{name}: {vals.replace(',', ', ')}")
    return "\n".join(parts) + "\n(For reference only. Type the current price into the variants.)"


class Command(BaseCommand):
    help = "Seed products and supplies from the master workbook (only into an empty database)."

    def handle(self, *args, **opts):
        if Product.objects.exists() or Supply.objects.exists():
            raise CommandError("The database already has data. Seeding only runs on an empty one.")
        if not WORKBOOK.exists():
            raise CommandError(f"Workbook not found at {WORKBOOK}")
        rows = load_workbook_rows()

        with transaction.atomic():
            supplies = {}
            for name, cat, unit, notes in SUPPLIES:
                supplies[name] = Supply.objects.create(name=name, category=cat, unit=unit, notes=notes)
            for name in KIT:
                KitLine.objects.create(supply=supplies[name], quantity=Decimal("1"))
            pkg = Package.objects.create(name="Bubble mailer (standard)",
                                         notes="Typical one-item order. Set the usual Pirate Ship label cost.")
            PackageLine.objects.create(package=pkg, supply=supplies["Bubble mailer"], quantity=Decimal("1"))

            n = 0
            for r in rows:
                if r["name"] in SKIP:
                    continue
                p = Product.objects.create(name=r["name"], listing_id=r["listing_id"], category=r["category"],
                                           notes=snapshot_note(r["snapshot"]))
                Variant.objects.create(product=p, name="Standard")
                n += 1

            m = Product.objects.create(name=MINIFIG["name"], category=MINIFIG["category"], notes=MINIFIG["notes"])
            for i, (vname, price) in enumerate(MINIFIG["variants"]):
                Variant.objects.create(product=m, name=vname, price=Decimal(price), sort=i)

            s = ShopSettings.load()
            s.sale_pct = Decimal("25")          # the shop-wide early holiday sale running since 2026-11-01
            s.save()

        self.stdout.write(self.style.SUCCESS(
            f"Seeded {n + 1} products, {len(SUPPLIES)} supplies, the order kit and one package. Shop sale set to 25%."))
