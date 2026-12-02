"""Export and import of everything the app stores, as one zip.

The zip holds:
  unit-costs.json   every record, as flat tables keyed by id (what Import reads back)
  csv/*.csv         the same tables as spreadsheets, plus costs-summary.csv (the computed numbers)
  photos/*.jpg      every product and supply photo
  README.txt        this description

Nothing in the format is specific to this app's code: any tool can read the JSON or CSVs.
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models.fields.files import FieldFile

from . import photos
from .models import (ColorFilament, KitLine, Package, PackageLine, Product, Purchase, RecipeCell, RecipeRow, ShopSettings,
                     Supply, Variant)


def _orders_models():
    from orders.models import ItemLink, OrderPackage, Shipment   # late import: orders depends on costing
    return ItemLink, OrderPackage, Shipment

FORMAT = "3d-mountables-unit-costs"
VERSION = 5          # 2 item_links; 3 package size, order_packages; 4 Pirate Ship labels; 5 filament grams, colour rules

# Parents before children: import creates in this order, deletes in reverse.
TABLES = [
    ("supplies", Supply, ["id", "name", "category", "unit", "notes", "photo"]),
    ("purchases", Purchase, ["id", "supply_id", "date", "vendor", "quantity", "total_paid", "notes"]),
    ("packages", Package, ["id", "name", "size", "label_cost", "pirate_ship_names", "notes"]),
    ("package_lines", PackageLine, ["id", "package_id", "supply_id", "quantity"]),
    ("kit_lines", KitLine, ["id", "supply_id", "quantity"]),
    ("products", Product, ["id", "name", "listing_id", "category", "shipping_charged", "package_id",
                           "sale_pct_override", "active", "no_materials", "notes", "photo"]),
    ("variants", Variant, ["id", "product_id", "name", "sort", "price", "units_per_plate",
                           "print_hours_per_plate", "labour_minutes", "package_id", "filament_g", "price_synced"]),
    ("color_filaments", ColorFilament, ["id", "color", "supply_id"]),
    ("recipe_rows", RecipeRow, ["id", "product_id", "supply_id", "per_plate", "base_qty", "sort"]),
    ("recipe_cells", RecipeCell, ["id", "row_id", "variant_id", "quantity"]),
]


def tables():
    item_link, order_package, shipment = _orders_models()
    return TABLES + [("item_links", item_link, ["id", "listing_id", "match", "variant_id"]),
                     ("order_packages", order_package, ["id", "receipt_id", "package_id", "note"]),
                     ("shipments", shipment, ["id", "tracking", "created", "cost", "status", "saved_package",
                                              "source", "name_key", "receipt_id", "match"])]
SETTINGS_FIELDS = [f.name for f in ShopSettings._meta.concrete_fields if f.name != "id"]
PHOTO_NAME = re.compile(r"photos/[A-Za-z0-9_.-]+")

README = """3D Mountables unit cost calculator: full export
==================================================
unit-costs.json  Every costing record, your Etsy item links, your per-order package choices and the
                 imported Pirate Ship labels (no names or addresses). Flat tables; rows point at each other by id
                 (e.g. a purchase's supply_id is the id of a row in "supplies").
                 Money and quantities are strings, so no rounding sneaks in.
                 The app's Backup page imports this file back.
csv/             The same tables as CSV files for any spreadsheet.
                 costs-summary.csv has the computed numbers as they were at export time;
                 orders.csv and order-items.csv list the Etsy orders with their computed profit
                 (for spreadsheets only; import doesn't read them, the sync pulls orders again).
photos/          Product and supply photos (JPEG). Records name them in their "photo" column.
"""


def _out(value):
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")     # canonical: 0.020 and 0.02 both export as "0.02"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, FieldFile):
        return value.name or None
    return value


def snapshot() -> dict:
    s = ShopSettings.load()
    data = {"format": FORMAT, "version": VERSION, "exported_at": datetime.now().isoformat(timespec="seconds"),
            "settings": {f: _out(getattr(s, f)) for f in SETTINGS_FIELDS}}
    for name, model, fields in tables():
        data[name] = [{f: _out(getattr(obj, f)) for f in fields} for obj in model.objects.order_by("id")]
    return data


def _csv(rows: list[dict], fields: list[str]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields)
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r[k]) for k in fields})
    return buf.getvalue()


def _summary_csv() -> str:
    from .engine import Context
    ctx = Context()
    fields = ["product", "variant", "regular_price", "sale_pct", "sale_price", "unit_cost",
              "item_profit_at_sale", "item_margin_at_sale", "one_item_order_profit_at_sale",
              "item_profit_at_regular", "one_item_order_profit_at_regular", "missing"]
    rows = []
    for r in ctx.all_results(include_inactive=True):
        def m(bd, attr):
            v = getattr(bd, attr) if bd else None
            return "" if v is None else (f"{v:.4f}" if attr == "margin" else str(v))
        rows.append({
            "product": r.product.name, "variant": r.variant.name, "regular_price": _out(r.price),
            "sale_pct": _out(r.sale_pct), "sale_price": _out(r.sale_price), "unit_cost": str(r.cost.total),
            "item_profit_at_sale": m(r.item_sale, "profit"), "item_margin_at_sale": m(r.item_sale, "margin"),
            "one_item_order_profit_at_sale": m(r.order_sale, "profit"),
            "item_profit_at_regular": m(r.item_regular, "profit"),
            "one_item_order_profit_at_regular": m(r.order_regular, "profit"),
            "missing": "; ".join(r.flags),
        })
    return _csv(rows, fields)


def _orders_csvs() -> tuple[str, str]:
    from orders.analysis import Analyzer, receipts_qs
    results = Analyzer().orders(receipts_qs())
    orders, items = [], []
    for r in results:
        rc = r.receipt
        orders.append({"receipt_id": rc.receipt_id, "created": rc.created.isoformat(), "status": rc.status,
                       "buyer": rc.buyer_name, "state": rc.state, "items_total": _out(rc.items_total),
                       "discount": _out(rc.discount), "shipping": _out(rc.shipping), "tax": _out(rc.tax),
                       "item_sales": _out(r.revenue), "etsy_fees": _out(r.fees),
                       "product_profit": _out(r.product_profit),
                       "margin": "" if r.margin is None else f"{r.margin:.4f}",
                       "shipping_net": _out(r.shipping_net), "total_profit": _out(r.profit),
                       "free_shipping": "yes" if r.free_shipping else "", "label_estimated": "yes" if r.label_estimated else "",
                       "notes": "; ".join(r.flags)})
        for ir in r.items:
            items.append({"receipt_id": rc.receipt_id, "transaction_id": ir.item.transaction_id,
                          "listing_id": ir.item.listing_id, "title": ir.item.title, "variations": ir.item.variation_text,
                          "quantity": ir.item.quantity, "price": _out(ir.item.price),
                          "costed_as": str(ir.variant) if ir.variant else "", "unit_cost": _out(ir.unit_cost)})
    of = ["receipt_id", "created", "status", "buyer", "state", "items_total", "discount", "shipping", "tax",
          "item_sales", "etsy_fees", "product_profit", "margin", "shipping_net", "total_profit", "free_shipping",
          "label_estimated", "notes"]
    itf = ["receipt_id", "transaction_id", "listing_id", "title", "variations", "quantity", "price", "costed_as", "unit_cost"]
    return _csv(orders, of), _csv(items, itf)


def build_zip() -> bytes:
    data = snapshot()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", README)
        z.writestr("unit-costs.json", json.dumps(data, indent=2, ensure_ascii=False))
        z.writestr("csv/settings.csv", _csv([data["settings"]], SETTINGS_FIELDS))
        for name, _model, fields in tables():
            z.writestr(f"csv/{name}.csv", _csv(data[name], fields))
        z.writestr("csv/costs-summary.csv", _summary_csv())
        orders_csv, items_csv = _orders_csvs()
        z.writestr("csv/orders.csv", orders_csv)
        z.writestr("csv/order-items.csv", items_csv)
        media = Path(settings.MEDIA_ROOT)
        for name in sorted(photos.referenced()):
            f = media / name
            if f.is_file():
                z.write(f, arcname=name)
    return buf.getvalue()


def export_filename() -> str:
    return f"order-analyzer-export_{datetime.now():%Y-%m-%d_%H%M}.zip"


def save_safety_backup(prefix="before-import") -> Path:
    path = Path(settings.BACKUP_DIR) / f"{prefix}_{datetime.now():%Y-%m-%d_%H%M%S}.zip"
    path.write_bytes(build_zip())
    return path


class ImportError_(ValueError):
    pass


def _in(model, field_name, value):
    if value is None or value == "":
        field = model._meta.get_field(field_name)
        if getattr(field, "null", False):
            return None
        return "" if field.get_internal_type() in ("CharField", "TextField", "FileField") else value
    return model._meta.get_field(field_name).to_python(value)


def import_zip(fileobj) -> dict:
    """Replace ALL data with the zip's contents. A safety backup of the current data is saved first."""
    try:
        z = zipfile.ZipFile(fileobj)
        data = json.loads(z.read("unit-costs.json"))
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError):
        raise ImportError_("That isn't an export from this app (no readable unit-costs.json inside the zip).")
    if data.get("format") != FORMAT:
        raise ImportError_("That zip's unit-costs.json is from something else.")
    if data.get("version", 0) > VERSION:
        raise ImportError_("That export is from a newer version of the app. Update the app first.")

    names_in_zip = set(z.namelist())
    missing_photos = []
    for table in ("supplies", "products"):
        for row in data.get(table, []):
            p = row.get("photo")
            if p and (not PHOTO_NAME.fullmatch(p) or p not in names_in_zip):
                missing_photos.append(p)
                row["photo"] = None

    backup = save_safety_backup()
    counts = {}
    with transaction.atomic():
        for _name, model, _fields in reversed(tables()):
            model.objects.all().delete()
        for name, model, fields in tables():
            objs = [model(**{f: _in(model, f, row.get(f)) for f in fields}) for row in data.get(name, [])]
            model.objects.bulk_create(objs)
            counts[name] = len(objs)
        s = ShopSettings.load()
        for f, v in data.get("settings", {}).items():
            if f in SETTINGS_FIELDS:
                setattr(s, f, _in(ShopSettings, f, v))
        s.save()

    media = Path(settings.MEDIA_ROOT)
    (media / "photos").mkdir(parents=True, exist_ok=True)
    for name in photos.referenced():
        if name in names_in_zip:
            (media / name).write_bytes(z.read(name))
    photos.sweep()
    return {"counts": counts, "backup": backup, "missing_photos": missing_photos}
