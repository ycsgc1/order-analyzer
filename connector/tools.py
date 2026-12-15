"""The tools Claude gets through the connector.

Read tools reuse the app's own calculations, so Claude sees the same numbers as the pages.
Edit tools (write=True) go through the same model checks as the forms, run in a transaction, and
log a Change with the values before and after. By the owner's choice (2026-11-30) there are no
deletes, and nothing touches fee settings, the sale % or the Etsy connection. Packages, the order
kit, per-order packages and photos became editable in v0.4.0 (owner: "build what you need").
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Callable

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Max, Sum
from django.utils import timezone

from costing import calc, engine, photos
from costing.models import (ColorFilament, KitLine, Package, PackageLine, Product, Purchase, RecipeCell, RecipeRow,
                            ShopSettings, Supply, Variant)
from orders import analysis, ledger, packing, periods, pirateship, sales
from orders.models import (EtsyConnection, ItemLink, LedgerEntry, Listing, OrderPackage, Receipt, ReceiptItem,
                           Shipment, SyncRun)

from .models import Change


class ToolError(Exception):
    """A problem to report back to Claude (bad id, invalid value…). Nothing was changed."""


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    fn: Callable
    write: bool = False


TOOLS: dict[str, Tool] = {}


def tool(name, description, properties=None, required=(), write=False):
    def deco(fn):
        TOOLS[name] = Tool(name, description, {"type": "object", "properties": properties or {},
                                               "required": list(required), "additionalProperties": False},
                           fn, write)
        return fn
    return deco


# ---------------------------------------------------------------- helpers
NUM = {"type": ["number", "string", "null"]}
INT = {"type": "integer"}
STR = {"type": "string"}


def dec(value, label, minimum=Decimal("0"), positive=False) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        d = Decimal(str(value).replace("$", "").replace(",", "").strip())
    except InvalidOperation:
        raise ToolError(f"{label}: {value!r} isn't a number")
    if not d.is_finite() or (minimum is not None and d < minimum):
        raise ToolError(f"{label} can't be negative")
    if positive and d <= 0:
        raise ToolError(f"{label} has to be more than 0")
    return d


def day(dt) -> str | None:
    """A timestamp as the shop's own date (America/New_York, like Etsy shows it), not the UTC date."""
    return timezone.localtime(dt).date().isoformat() if dt else None


def get(source, pk, label):
    """`source` is a model, a queryset or a related manager."""
    qs = source.objects.all() if isinstance(source, type) else source
    try:
        return qs.get(pk=int(pk))
    except (qs.model.DoesNotExist, TypeError, ValueError):
        raise ToolError(f"No {label} with id {pk!r}")


def money(v):
    return None if v is None else str(calc.cents(Decimal(v)))


def lines(bd: calc.Breakdown | None):
    if bd is None:
        return None
    out = {"profit": money(bd.total), "margin": None if bd.margin is None else f"{bd.margin * 100:.1f}%",
           "lines": [{"label": ln.label, "amount": money(ln.amount), "detail": ln.detail,
                      **({"group": ln.group} if ln.group else {})} for ln in bd.lines],
           "missing": bd.warnings}
    if bd.has_shipping:        # margin is product profit over item sales; shipping net is apart
        out.update({"product_profit": money(bd.product_profit), "shipping_net": money(bd.shipping_net)})
    return out


def snap(obj, fields):
    out = {}
    for f in fields:
        v = getattr(obj, f)
        out[f] = v if v is None or isinstance(v, (bool, int, str)) else str(v)
    return out


def save_checked(obj, exclude=()):
    try:
        obj.full_clean(exclude=list(exclude))
    except ValidationError as e:
        raise ToolError("; ".join(f"{k}: {' '.join(v)}" for k, v in e.message_dict.items()))
    obj.save()


def log(key, tool_name, target, summary, before=None, after=None):
    Change.objects.create(key=key, tool=tool_name, target=target, summary=summary, before=before, after=after)


def variant_row(r: engine.VariantResult):
    return {"product_id": r.product.pk, "product": r.product.name, "variant_id": r.variant.pk,
            "variant": r.variant.name, "listing_id": r.product.listing_id, "price": money(r.price),
            "sale_pct": str(r.sale_pct), "sale_price": money(r.sale_price),
            "unit_cost": None if "no recipe" in r.flags else money(r.cost.total),
            "item_profit_at_sale": money(r.item_sale.profit) if r.item_sale else None,
            "item_margin_at_sale": lines(r.item_sale)["margin"] if r.item_sale else None,
            "one_item_order_profit_at_sale": money(r.order_sale.profit) if r.order_sale else None,
            "missing": r.flags}


def order_row(o: analysis.OrderResult):
    rc = o.receipt
    return {"receipt_id": rc.receipt_id, "date": day(rc.created), "buyer": rc.buyer_name,
            "status": rc.status, "items": [{"title": ir.item.title, "quantity": ir.item.quantity,
                                            "unit_price": money(ir.item.price),
                                            "variations": ir.item.variation_text,
                                            "costed_as": str(ir.variant) if ir.variant else None,
                                            "unit_cost": money(ir.unit_cost)} for ir in o.items],
            "items_gross": money(o.items_gross), "discount": money(o.discount), "units": o.units,
            "label_cost": money(o.label_cost), "offsite_ads_fee": money(o.offsite_ads),
            "item_sales": money(o.revenue), "etsy_fees": money(o.fees), "product_profit": money(o.product_profit),
            "margin": None if o.margin is None else f"{o.margin * 100:.1f}%",
            "shipping_charged": money(o.shipping_charged), "shipping_net": money(o.shipping_net),
            "total_profit": money(o.profit), "free_shipping": o.free_shipping,
            "label_estimated": o.label_estimated,
            "package": o.package.name if o.package else None,
            "package_how": o.package_how or None, "notes": o.flags}


def unlinked():
    an = analysis.Analyzer()
    pending = {}
    for it in ReceiptItem.objects.order_by("-receipt__created"):
        if it.listing_id and an.match(it)[0] is None:
            e = pending.setdefault(it.listing_id, {"listing_id": it.listing_id, "title": it.title, "sold": 0,
                                                    "variation_values": Counter()})
            e["sold"] += it.quantity
            e["variation_values"].update(it.pairs)
    out = sorted(pending.values(), key=lambda e: -e["sold"])
    for e in out:
        e["variation_values"] = [p for p, _ in e["variation_values"].most_common(15)]
    return out


# ================================================================ read tools
@tool("overview", "Start here. The shop sale and switches, how many product variants are fully costed and what's "
      "missing, supplies without a purchase price, the order kit, packages, and the Etsy sync status.")
def overview(args, key):
    ctx = engine.Context()
    results = ctx.all_results()
    conn = EtsyConnection.load()
    last = SyncRun.objects.first()
    return {
        "shop_sale_pct": str(ctx.settings.sale_pct), "offsite_ads_on": ctx.settings.offsite_ads_on,
        "share_save_on": ctx.settings.share_save_on,
        "products": Product.objects.filter(active=True).count(), "variants": len(results),
        "variants_fully_costed": sum(1 for r in results if not r.flags),
        "missing_counts": dict(Counter(f for r in results for f in r.flags)),
        "supplies_without_purchase": [s.name for sid, s in ctx.supplies.items() if ctx.supply_cost[sid] is None],
        "order_kit_cost": money(ctx.kit.total),
        "filament_by_color": {r.color: ctx.supplies[r.supply_id].name for r in ctx.color_rules.values()},
        "variants_with_filament_grams": Variant.objects.exclude(filament_g=None).count(),
        "packages": [{"package_id": p.pk, "name": p.name, "size": p.size, "packaging_cost": money(p.breakdown.total),
                      "label_cost": money(p.label_cost)} for p in ctx.packages.values()],
        "etsy": {"connected": conn.connected, "shop": conn.shop_name, "orders_pulled": Receipt.objects.count(),
                 "last_sync": None if not last else {"started": last.started.isoformat(), "ok": last.ok,
                                                     "message": last.message}},
        "unlinked_listings": len(unlinked()),
    }


@tool("list_products", "Every product variant with price, sale price, unit cost, item profit and margin at the "
      "sale price, one-item-order profit, and what's still missing.",
      {"include_hidden": {"type": "boolean", "description": "Also list products hidden from the table"}})
def list_products(args, key):
    return [variant_row(r) for r in engine.Context().all_results(include_inactive=bool(args.get("include_hidden")))]


@tool("get_product", "One product in full: details, variants, the recipe grid (amount for all variants plus "
      "per-variant overrides), and each variant's unit-cost, item-profit and one-item-order breakdowns at the "
      "sale and regular price.", {"product_id": INT}, ["product_id"])
def get_product(args, key):
    p = get(Product.objects.prefetch_related("variants", "rows__cells", "rows__supply"), args["product_id"], "product")
    ctx = engine.Context()
    variants = list(p.variants.all())
    out = snap(p, ["name", "listing_id", "category", "shipping_charged", "package_id", "sale_pct_override",
                   "active", "notes"])
    out["product_id"] = p.pk
    out["package"] = p.package.name if p.package else None
    out["variants"] = [{"variant_id": v.pk, **snap(v, ["name", "price", "price_synced", "filament_g", "units_per_plate",
                                                         "print_hours_per_plate", "labour_minutes", "package_id", "sort"]),
                        "filament_by_color": [{**f, "cost": money(f["cost"])} for f in ctx.filament_options(v)]}
                       for v in variants]
    out["recipe"] = [{"supply_id": row.supply_id, "supply": row.supply.name, "unit": row.supply.unit,
                      "per_plate": row.per_plate, "all_variants": str(row.base_qty) if row.base_qty is not None else None,
                      "per_variant": {str(c.variant_id): str(c.quantity) for c in row.cells.all()}}
                     for row in p.rows.all()]
    out["results"] = []
    for v in variants:
        r = ctx.evaluate(p, v)
        out["results"].append({"variant_id": v.pk, "variant": v.name, "unit_cost": lines(r.cost),
                               "item_at_sale": lines(r.item_sale), "item_at_regular": lines(r.item_regular),
                               "one_item_order_at_sale": lines(r.order_sale),
                               "one_item_order_at_regular": lines(r.order_regular), "missing": r.flags})
    return out


@tool("list_supplies", "Every supply with its unit, current cost per unit (from the newest purchase), the newest "
      "purchase, and how many recipes/packages/kit lines use it.")
def list_supplies(args, key):
    ctx = engine.Context()
    used = {s.pk: s for s in Supply.objects.annotate(r=Count("recipe_rows", distinct=True),
                                                       pl=Count("package_lines", distinct=True),
                                                       k=Count("kit_lines", distinct=True))}
    out = []
    for sid, s in ctx.supplies.items():
        last = ctx.latest.get(sid)
        u = used[sid]
        out.append({"supply_id": sid, "name": s.name, "category": s.category, "unit": s.unit,
                    "cost_per_unit": None if ctx.supply_cost[sid] is None else str(ctx.supply_cost[sid].quantize(Decimal("0.0001"))),
                    "newest_purchase": None if not last else {"date": last.date.isoformat(), "vendor": last.vendor,
                                                              "quantity": str(last.quantity), "total_paid": str(last.total_paid)},
                    "used_in": {"recipes": u.r, "packages": u.pl, "order_kit": u.k}})
    return out


@tool("get_supply", "One supply with its full purchase history and every product, package and kit line using it.",
      {"supply_id": INT}, ["supply_id"])
def get_supply(args, key):
    s = get(Supply, args["supply_id"], "supply")
    return {"supply_id": s.pk, **snap(s, ["name", "category", "unit", "notes"]),
            "purchases": [{"purchase_id": p.pk, "date": p.date.isoformat(), "vendor": p.vendor,
                           "quantity": str(p.quantity), "total_paid": str(p.total_paid),
                           "cost_per_unit": str(p.unit_cost.quantize(Decimal("0.0001"))), "notes": p.notes}
                          for p in s.purchases.all()],
            "used_in_products": list(Product.objects.filter(rows__supply=s).distinct().values("id", "name")),
            "used_in_packages": list(Package.objects.filter(lines__supply=s).distinct().values("id", "name")),
            "in_order_kit": s.kit_lines.exists()}


@tool("get_packaging", "The order kit (once per order) and every package (mailer/box + packing material + typical "
      "label cost, and its size rank: an order with several items ships in the largest), with costs and what "
      "uses each package. Edit with add_package, update_package and set_order_kit.")
def get_packaging(args, key):
    ctx = engine.Context()
    return {"order_kit": {"cost": money(ctx.kit.total), "lines": lines(ctx.kit)["lines"],
                          "items": [{"supply_id": k.supply_id, "supply": k.supply.name, "quantity": str(k.quantity)}
                                    for k in KitLine.objects.select_related("supply")]},
            "packages": [{"package_id": p.pk, "name": p.name, "size": p.size, "label_cost": money(p.label_cost),
                          "pirate_ship_names": [n for n in p.pirate_ship_names.splitlines() if n.strip()],
                          "packaging_cost": money(p.breakdown.total), "lines": lines(p.breakdown)["lines"],
                          "contents": [{"supply_id": ln.supply_id, "quantity": str(ln.quantity)} for ln in p.lines.all()],
                          "notes": p.notes,
                          "used_by_products": list(Product.objects.filter(package=p).values_list("name", flat=True)),
                          "used_by_variants": [str(v) for v in Variant.objects.filter(package=p).select_related("product")],
                          "chosen_for_orders": list(OrderPackage.objects.filter(package=p).values_list("receipt_id", flat=True))}
                         for p in ctx.packages.values()]}


@tool("list_orders", "Etsy orders with item sales, Etsy fees, product profit and margin (on item sales; every "
      "Etsy fee, including its cut of shipping, is a product cost), shipping net (shipping the buyer paid minus the "
      "label; on free-shipping orders the label is a product cost instead), total profit and notes. Newest first. "
      "Windows match Etsy's order views: period = today, yesterday, last7, last30, this_month, this_year, "
      "last_year, all, last_n (with n), or custom (start/end YYYY-MM-DD). Default last30.",
      {"period": {"type": "string", "enum": [k for k, _ in periods.PERIODS]},
       "start": {"type": "string", "description": "YYYY-MM-DD (custom)"},
       "end": {"type": "string", "description": "YYYY-MM-DD (custom, inclusive)"},
       "n": {"type": "integer", "description": "for last_n (default 100)"},
       "month": {"type": "string", "description": "YYYY-MM, same as custom with that month"},
       "limit": {"type": "integer", "description": "cap on orders listed (default 500, max 5000)"}})
def list_orders(args, key):
    w = periods.select(analysis.receipts_qs(), args.get("period") or "", args.get("start"), args.get("end"),
                       args.get("n"), args.get("month") or "")
    limit = max(1, min(int(args.get("limit") or 500), 5000))
    results = analysis.Analyzer().orders(list(w.qs[:limit]))
    t = analysis.totals(results)
    over = analysis.overhead(w.first, w.last)
    return {"window": w.label, "count": t["count"], "canceled": t["canceled"], "item_sales": money(t["revenue"]),
            "overhead": {"total": money(over["total"]), "by_type": {k: money(v) for k, v in over["by_type"].items()}},
            "profit_after_overhead": money(t["profit"] + over["total"]),
            "etsy_fees": money(t["fees"]), "product_profit": money(t["product_profit"]),
            "margin": None if t["margin"] is None else f"{t['margin'] * 100:.1f}%",
            "shipping_charged": money(t["shipping_charged"]), "shipping_net": money(t["shipping_net"]),
            "total_profit": money(t["profit"]), "free_shipping_orders": t["free_shipping"],
            "labels_estimated": t["labels_estimated"],
            "note": "Margin is product profit over item sales. Shipping net = shipping the buyer paid − its label; "
                    "free-shipping labels are product costs. total_profit = product_profit + shipping_net.",
            "orders": [order_row(o) for o in results]}


@tool("monthly_summary", "One row per month for a window (default all time): orders, units, item sales before "
      "and after discounts, shipping paid, labels, Etsy fees (incl. Offsite Ads), Offsite Ads fees and orders, "
      "free-shipping orders, product profit and margin, shipping net, total profit, Etsy Ads and other shop "
      "costs not tied to an order (listing fees, renewals), and profit after those. For ads and pricing analysis.",
      {"period": {"type": "string", "enum": [k for k, _ in periods.PERIODS]},
       "start": {"type": "string", "description": "YYYY-MM-DD"}, "end": {"type": "string", "description": "YYYY-MM-DD"}})
def monthly_summary(args, key):
    w = periods.select(analysis.receipts_qs(), args.get("period") or "all", args.get("start"), args.get("end"))
    results = analysis.Analyzer().orders(w.qs)
    rows = analysis.monthly(results, analysis.overhead(w.first, w.last))
    out = []
    for r in rows:
        out.append({k: (int(v) if k in ("orders", "units", "free_shipping_orders", "offsite_ads_orders") else
                        (None if v is None else f"{v * 100:.1f}%") if k == "margin" else
                        v if k == "month" else money(v)) for k, v in r.items()})
    return {"window": w.label, "months": out,
            "notes": "revenue = item sales after discounts; margin = product_profit / revenue; fees include Offsite Ads; "
                     "etsy_ads and other_overhead are negative and not in any order; profit_after_overhead = profit + both."}


def sales_row(g, with_since=True) -> dict:
    pct = lambda v: None if v is None else f"{v * 100:.1f}%"
    one = lambda v: None if v is None else f"{v:.2f}"
    row = {"name": g.name, "orders": g.orders, "units": g.units, "item_sales": money(g.revenue), "share": pct(g.share),
           "product_profit": money(g.profit), "margin": pct(g.margin)}
    if with_since:
        row.update({"product_id": g.product.pk if g.product else None, "linked": g.product is not None,
                    "pace_orders_per_30d": one(g.pace) if g.orders else None,
                    "units_per_30d": one(g.units_pace) if g.orders else None,
                    "item_sales_per_30d": money(g.revenue_pace) if g.orders and g.revenue_pace is not None else None,
                    "pace_rank": g.rank, "on_sale_since": g.since.isoformat() if g.since else None,
                    "days_on_sale_in_window": g.days,
                    "first_sale": g.first_sale.isoformat() if g.first_sale else None,
                    "last_sale": g.last_sale.isoformat() if g.last_sale else None})
    return row


@tool("product_sales", "Sales by product (one row per product, sizes combined, like Etsy) for an order window: "
      "orders, units, item sales (each line's share of its order after discounts), share of the window, product "
      "profit and margin, and PACE = orders per 30 days while the product was on sale in the window (from the later "
      "of the window start and its listing date / first sale), with its rank. Unlinked listings appear by title. "
      "With product_id: that product only, plus by size, by colour, its rank and multiple of the other products' "
      "average pace, and every month of its history with its share of the shop's item sales. Windows as list_orders.",
      {"period": {"type": "string", "enum": [k for k, _ in periods.PERIODS]},
       "start": {"type": "string", "description": "YYYY-MM-DD (custom)"},
       "end": {"type": "string", "description": "YYYY-MM-DD (custom, inclusive)"},
       "n": {"type": "integer", "description": "for last_n (default 100)"},
       "month": {"type": "string", "description": "YYYY-MM"},
       "sort": {"type": "string", "enum": [k for k, _ in sales.SORTS], "description": "default revenue"},
       "product_id": INT, "include_hidden": {"type": "boolean"}})
def product_sales(args, key):
    w = periods.select(analysis.receipts_qs(), args.get("period") or "", args.get("start"), args.get("end"),
                       args.get("n"), args.get("month") or "")
    if args.get("product_id"):
        product = get(Product.objects.prefetch_related("variants"), args["product_id"], "product")
        ids = {r.pk for r in w.qs} if isinstance(w.qs, list) else set(w.qs.values_list("pk", flat=True))
        d = sales.product_detail(product, analysis.Analyzer().orders(analysis.receipts_qs()), ids, w.first, w.last)
        return {"window": w.label, **sales_row(d["me"]), "products_ranked": d["ranked"],
                "others_average_pace": None if d["avg_others"] is None else f"{d['avg_others']:.2f}",
                "times_others_average": None if d["vs_others"] is None else f"{d['vs_others']:.2f}",
                "by_size": [sales_row(g, False) for g in d["by_size"]],
                "by_colour": [sales_row(g, False) for g in d["by_color"]],
                "by_month": [{"month": g.key, **sales_row(g, False), "share": None if g.share is None else
                              f"{g.share * 100:.1f}% of shop"} for g in d["history"]]}
    rows = sales.by_product(analysis.Analyzer().orders(w.qs), w.first, w.last,
                            include_hidden=bool(args.get("include_hidden")))
    rows = sales.sort_rows(rows, args.get("sort") or sales.DEFAULT_SORT)
    return {"window": w.label, "products": [sales_row(g) for g in rows],
            "note": "item_sales and product_profit are each line's share of its order (by price × quantity); "
                    "shipping net is left out. pace = orders per 30 days on sale in the window."}


@tool("get_order", "One Etsy order in full: the profit breakdown (actual vs estimated fees), each item and the "
      "variant it's costed as, payments and ledger entries.", {"receipt_id": INT}, ["receipt_id"])
def get_order(args, key):
    rc = get(analysis.receipts_qs(), args["receipt_id"], "order")
    o = analysis.Analyzer().order(rc)
    return {**order_row(o), "breakdown": lines(o.breakdown),
            "items_detail": [{"transaction_id": ir.item.transaction_id, "listing_id": ir.item.listing_id,
                              "title": ir.item.title, "price": money(ir.item.price), "quantity": ir.item.quantity,
                              "variation_values": ir.item.pairs, "costed_as_variant_id": ir.variant.pk if ir.variant else None,
                              "match": ir.how or None, "unit_cost": money(ir.unit_cost)} for ir in o.items],
            "payments": [snap(p, ["payment_id", "status", "amount_gross", "amount_fees", "amount_net",
                                  "adjusted_gross", "adjusted_fees", "adjusted_net"]) for p in rc.payments.all()],
            "ledger": [{"entry_id": e.entry_id, "date": day(e.created), "type": e.ledger_type,
                        "description": e.description, "amount": money(e.amount), "reference": f"{e.reference_type} {e.reference_id}"}
                       for e in rc.ledger.all()],
            "pirate_ship_labels": [{"tracking": sh.tracking, "date": day(sh.created),
                                    "saved_package": sh.saved_package, "cost": money(sh.cost), "status": sh.status,
                                    "counted": sh.counts, "matched_by": sh.match} for sh in o.labels]}


@tool("list_unlinked_items", "Etsy listings whose order items aren't matched to a costed product variant yet, "
      "with how many sold and the variation values seen (use these as the `match` in link_listing).")
def list_unlinked_items(args, key):
    titles = dict(Listing.objects.values_list("listing_id", "title"))
    out = unlinked()
    for e in out:
        e["current_listing_title"] = titles.get(e["listing_id"])
    return out


@tool("etsy_status", "The Etsy connection, sync settings, the last syncs, and a summary of the payment-ledger "
      "entry types (for checking which ledger types are fees and whether they tie to orders).")
def etsy_status(args, key):
    conn = EtsyConnection.load()
    return {"connected": conn.connected, "shop": conn.shop_name, "shop_id": conn.shop_id,
            "pull_since": conn.pull_since.isoformat() if conn.pull_since else None,
            "sync_every_minutes": conn.sync_every_minutes, "sync_requested": conn.sync_requested,
            "backfill_queued_from": conn.backfill_from.isoformat() if conn.backfill_from else None,
            "orders_pulled": Receipt.objects.count(),
            "orders_go_back_to": (lambda d: d.date().isoformat() if d else None)(
                Receipt.objects.order_by("created").values_list("created", flat=True).first()),
            "recent_syncs": [{"started": r.started.isoformat(), "ok": r.ok, "trigger": r.trigger,
                              "orders": r.receipts, "payments": r.payments, "ledger": r.ledger,
                              "listings": r.listings, "message": r.message} for r in SyncRun.objects.all()[:8]],
            "ledger_types": [{"ledger_type": t["ledger_type"], "reference_type": t["reference_type"],
                              "counted_as": ledger.describe(t["ledger_type"]),
                              "entries": t["n"], "tied_to_orders": t["tied"], "total": money(t["total"])}
                             for t in LedgerEntry.objects.values("ledger_type", "reference_type")
                             .annotate(n=Count("pk"), tied=Count("receipt"), total=Sum("amount")).order_by("-n")[:40]]}


@tool("get_settings", "Etsy fee rates, the sale % and its switches, and the optional cost rates (filament waste, "
      "electricity, printer watts, labour). Change them with update_settings.")
def get_settings(args, key):
    s = ShopSettings.load()
    out = {f.name: (None if getattr(s, f.name) is None else str(getattr(s, f.name)))
           for f in ShopSettings._meta.concrete_fields if f.name not in ("id", "slip_logo")}
    out["slip_logo"] = "set" if s.slip_logo else None
    return out


@tool("list_changes", "The latest edits made through this connector, newest first, with before/after values.",
      {"limit": {"type": "integer", "description": "default 20"}})
def list_changes(args, key):
    n = max(1, min(int(args.get("limit") or 20), 200))
    return [{"at": c.at.isoformat(), "tool": c.tool, "target": c.target, "summary": c.summary,
             "before": c.before, "after": c.after} for c in Change.objects.all()[:n]]


# ================================================================ edit tools
CATEGORIES = [c for c, _ in Supply.CATEGORIES]


@tool("add_supply", "Add a supply (something bought to make or ship products). `unit` is what it's counted in "
      "(g, pair, each…); purchases and recipes use that unit. Then record a purchase with add_purchase.",
      {"name": STR, "unit": STR, "category": {"type": "string", "enum": CATEGORIES}, "notes": STR},
      ["name", "unit"], write=True)
def add_supply(args, key):
    name = args["name"].strip()
    if Supply.objects.filter(name__iexact=name).exists():
        raise ToolError(f"A supply called {name!r} already exists. Use update_supply or add_purchase instead.")
    s = Supply(name=name, unit=args["unit"].strip(), category=args.get("category") or "other", notes=args.get("notes") or "")
    save_checked(s, exclude=["photo"])
    log(key, "add_supply", f"supply:{s.pk}", f"Added supply {s.name} ({s.unit})", None,
        snap(s, ["name", "unit", "category", "notes"]))
    return {"supply_id": s.pk, "name": s.name, "unit": s.unit}


@tool("update_supply", "Change a supply's name, category, unit or notes. Careful with unit: recipes and purchases "
      "keep their numbers, so changing g to kg changes their meaning.",
      {"supply_id": INT, "name": STR, "unit": STR, "category": {"type": "string", "enum": CATEGORIES}, "notes": STR},
      ["supply_id"], write=True)
def update_supply(args, key):
    s = get(Supply, args["supply_id"], "supply")
    fields = [f for f in ("name", "unit", "category", "notes") if f in args]
    if not fields:
        raise ToolError("Nothing to change")
    before = snap(s, fields)
    for f in fields:
        setattr(s, f, (args[f] or "").strip())
    save_checked(s, exclude=["photo"])
    log(key, "update_supply", f"supply:{s.pk}", f"Updated supply {s.name}", before, snap(s, fields))
    return {"supply_id": s.pk, **snap(s, ["name", "unit", "category", "notes"])}


SETTINGS = {f.name: f for f in ShopSettings._meta.concrete_fields if f.name not in ("id", "slip_logo")}
SETTING_TYPES = {name: f.get_internal_type() for name, f in SETTINGS.items()}
SETTING_SCHEMA = {"BooleanField": {"type": "boolean"}, "CharField": STR, "TextField": STR}


@tool("update_settings", "Change shop settings. Optional cost rates: filament_waste_pct (% added to filament), "
      "electricity_rate ($ per kWh, the marginal rate from the power bill), printer_watts (average while printing; "
      "include idle draw if the printer stays on), labour_rate ($ per hour); null switches one off. Packing slips: "
      "slip_from (return address, one line per line), slip_coupon_title / slip_coupon_text (the coupon box), "
      "slip_footer, slip_photos, slip_gift_prices, and slip_logo_base64 (a PNG/JPEG file; empty string removes it). "
      "Etsy fee rates (transaction_pct, processing_pct, processing_fixed, listing_fee, offsite_ads_pct, "
      "offsite_ads_cap, share_save_pct, sales_tax_pct) and the sale (sale_pct, offsite_ads_on, share_save_on) change "
      "every profit number: change those only when the owner asks. Percents are percents (6.5 = 6.5%). Logged.",
      {**{name: SETTING_SCHEMA.get(t, NUM) for name, t in SETTING_TYPES.items()}, "slip_logo_base64": STR},
      write=True)
def update_settings(args, key):
    s = ShopSettings.load()
    fields = [f for f in SETTINGS if f in args]
    logo = args.get("slip_logo_base64")
    if not fields and logo is None:
        raise ToolError("Nothing to change")
    before = snap(s, fields)
    for f in fields:
        kind = SETTING_TYPES[f]
        if kind == "BooleanField":
            setattr(s, f, bool(args[f]))
        elif kind in ("CharField", "TextField"):
            setattr(s, f, str(args[f] or "").strip())
        else:
            value = dec(args[f], f)
            if value is None and not SETTINGS[f].null:
                raise ToolError(f"{f} can't be blank (it's an Etsy rate; use 0 for none)")
            if value is not None and f.endswith("_pct") and value > 100:
                raise ToolError(f"{f} is a percent and can't be over 100")
            setattr(s, f, value)
    if logo is not None:
        before["slip_logo"] = "set" if s.slip_logo else None
        try:
            s.slip_logo = packing.logo_png(photos.decode_base64(logo)) if logo else ""
        except (photos.PhotoError, packing.SlipError) as e:
            raise ToolError(str(e))
    save_checked(s)
    s.refresh_from_db()
    after = snap(s, fields)
    if logo is not None:
        after["slip_logo"] = "set" if s.slip_logo else None
    log(key, "update_settings", "settings", "Changed settings: " + ", ".join(
        f"{f} {before[f]!r} → {after[f]!r}" for f in after), before, after)
    return {"changed": after, "settings": get_settings({}, key)}


def mask(lines: list[str]) -> list[str]:
    return [f"<{len(ln)} characters>" for ln in lines]


@tool("packing_slip", "What an order's 4 x 6 packing slip prints, field by field, as Etsy's own slip has them: ship-to, "
      "scheduled ship date, order number and date, buyer, payment and shipping method, items with options, quantity "
      "and price, totals, notes and gift message, coupon and footer. Buyer details (address, email, notes) are masked "
      "unless include_personal is true: only ask for them when the owner needs them. etsy_fields lists the keys Etsy "
      "sent (no values), for checking what a slip could show. The PDF itself is at pdf_path in the app.",
      {"receipt_id": INT, "include_personal": {"type": "boolean"}}, ["receipt_id"])
def packing_slip(args, key):
    rc = get(Receipt.objects.prefetch_related("items"), args["receipt_id"], "order")
    sl = packing.build(rc, fetch_images=False)
    personal = bool(args.get("include_personal"))
    show = (lambda x: x) if personal else mask
    raw = rc.raw or {}
    txs = raw.get("transactions") or []
    return {
        "receipt_id": rc.pk, "pdf_path": f"/orders/{rc.pk}/packing-slip.pdf",
        "ship_to": show(sl.ship_to), "scheduled_to_ship_by": sl.ship_by.isoformat() if sl.ship_by else None,
        "from": sl.from_lines, "order_date": sl.order_date.isoformat(), "buyer": show(sl.buyer),
        "payment_method": sl.payment, "shipping_method": sl.shipping_method,
        "items": [{"title": i.title, "options": i.options, "quantity": i.quantity, "price": money(i.price)}
                  for i in sl.items],
        "totals": [{"label": t, "amount": money(v)} for t, v, _ in sl.totals], "prices_shown": sl.show_prices,
        "is_gift": sl.is_gift, "notes": [{"label": t, "text": x if personal else f"<{len(x)} characters>"}
                                         for t, x in sl.notes],
        "coupon": {"title": sl.coupon_title, "text": sl.coupon_text}, "footer": sl.footer,
        "etsy_fields": {"receipt": sorted(raw), "transaction": sorted({k for t in txs for k in t})},
        "etsy_values": {"payment_method": raw.get("payment_method"),
                        "transactions": [{k: t.get(k) for k in ("shipping_method", "shipping_upgrade", "expected_ship_date",
                                                               "shipping_cost", "quantity")} for t in txs]},
    }


@tool("add_purchase", "Record buying a supply. `quantity` is in the supply's unit (a 1 kg spool is 1000 for a "
      "supply counted in g); `total_paid` includes tax and shipping. The newest purchase sets the cost per unit.",
      {"supply_id": INT, "quantity": NUM, "total_paid": NUM, "date": {"type": "string", "description": "YYYY-MM-DD; default today"},
       "vendor": STR, "notes": STR}, ["supply_id", "quantity", "total_paid"], write=True)
def add_purchase(args, key):
    s = get(Supply, args["supply_id"], "supply")
    try:
        when = date.fromisoformat(args["date"]) if args.get("date") else date.today()
    except ValueError:
        raise ToolError("date must look like 2026-11-30")
    p = Purchase(supply=s, date=when, vendor=args.get("vendor") or "", notes=args.get("notes") or "",
                 quantity=dec(args["quantity"], "quantity", positive=True),
                 total_paid=dec(args["total_paid"], "total_paid"))
    if p.total_paid is None:
        raise ToolError("total_paid is needed")
    save_checked(p)
    after = {"date": when.isoformat(), "vendor": p.vendor, "quantity": str(p.quantity), "total_paid": str(p.total_paid),
             "cost_per_unit": str(p.unit_cost.quantize(Decimal("0.0001")))}
    log(key, "add_purchase", f"supply:{s.pk}", f"Purchase of {s.name}: {p.quantity} {s.unit} for ${p.total_paid}", None, after)
    return {"purchase_id": p.pk, "supply": s.name, **after}


@tool("add_product", "Add a product. It starts with one variant called Standard; add sizes with set_variant.",
      {"name": STR, "category": STR, "listing_id": {"type": ["integer", "null"]}}, ["name"], write=True)
def add_product(args, key):
    name = args["name"].strip()
    if Product.objects.filter(name__iexact=name).exists():
        raise ToolError(f"A product called {name!r} already exists")
    p = Product(name=name, category=args.get("category") or "", listing_id=args.get("listing_id"))
    save_checked(p, exclude=["photo", "package"])
    v = Variant.objects.create(product=p, name="Standard")
    log(key, "add_product", f"product:{p.pk}", f"Added product {p.name}", None, snap(p, ["name", "category", "listing_id"]))
    return {"product_id": p.pk, "variant_id": v.pk}


PRODUCT_FIELDS = ["name", "listing_id", "category", "shipping_charged", "package_id", "active", "no_materials", "notes"]


@tool("update_product", "Change a product's details: name, Etsy listing ID, category, shipping charged to the "
      "buyer, which package it ships in, whether it's shown (active), notes. Pass null to clear a value.",
      {"product_id": INT, "name": STR, "listing_id": {"type": ["integer", "null"]}, "category": STR,
       "shipping_charged": NUM, "package_id": {"type": ["integer", "null"]}, "active": {"type": "boolean"},
       "no_materials": {"type": "boolean", "description": "a fee or service: nothing to cost, nothing to ship"},
       "notes": STR},
      ["product_id"], write=True)
def update_product(args, key):
    p = get(Product, args["product_id"], "product")
    fields = [f for f in PRODUCT_FIELDS if f in args]
    if not fields:
        raise ToolError("Nothing to change")
    before = snap(p, fields)
    for f in fields:
        v = args[f]
        if f == "shipping_charged":
            v = dec(v, "shipping_charged")
        elif f == "package_id" and v is not None:
            v = get(Package, v, "package").pk
        elif f in ("name", "category", "notes"):
            v = (v or "").strip()
        setattr(p, f, v)
    save_checked(p, exclude=["photo"])
    log(key, "update_product", f"product:{p.pk}", f"Updated {p.name}: {', '.join(fields)}", before, snap(p, fields))
    return {"product_id": p.pk, **snap(p, PRODUCT_FIELDS)}


VARIANT_FIELDS = ["name", "price", "filament_g", "units_per_plate", "print_hours_per_plate", "labour_minutes",
                  "package_id", "sort"]


@tool("set_variant", "Create a variant (omit variant_id; name required) or change one. Only make variants for "
      "options that change cost or price (sizes), not colours. price is the regular price; units_per_plate is how "
      "many print on one plate. Pass null to clear a value.",
      {"product_id": INT, "variant_id": INT, "name": STR, "price": NUM,
       "filament_g": {"type": ["number", "string", "null"],
                      "description": "grams of filament for one item, purge included; costed by the colour ordered"},
       "units_per_plate": INT,
       "print_hours_per_plate": NUM, "labour_minutes": NUM, "package_id": {"type": ["integer", "null"]}, "sort": INT},
      ["product_id"], write=True)
def set_variant(args, key):
    p = get(Product, args["product_id"], "product")
    if args.get("variant_id"):
        v = get(p.variants, args["variant_id"], f"variant of {p.name}")
        before = snap(v, VARIANT_FIELDS)
    else:
        if not (args.get("name") or "").strip():
            raise ToolError("A new variant needs a name")
        if p.variants.filter(name__iexact=args["name"].strip()).exists():
            raise ToolError(f"{p.name} already has a variant called {args['name']!r}; pass its variant_id to change it")
        v = Variant(product=p, sort=(p.variants.aggregate(m=Max("sort"))["m"] or 0) + 1)
        before = None
    for f in VARIANT_FIELDS:
        if f not in args:
            continue
        val = args[f]
        if f in ("price", "filament_g", "print_hours_per_plate", "labour_minutes"):
            val = dec(val, f)
        elif f == "units_per_plate":
            if val is None or int(val) < 1:
                raise ToolError("units_per_plate must be at least 1")
            val = int(val)
        elif f == "package_id" and val is not None:
            val = get(Package, val, "package").pk
        elif f == "name":
            val = (val or "").strip() or v.name
        elif f == "sort":
            val = int(val)
        setattr(v, f, val)
    save_checked(v)
    verb = "Updated" if before else "Added"
    log(key, "set_variant", f"variant:{v.pk}", f"{verb} {p.name} · {v.name}", before, snap(v, VARIANT_FIELDS))
    return {"product_id": p.pk, "variant_id": v.pk, **snap(v, VARIANT_FIELDS)}


@tool("set_recipe", "Set how much of one supply goes into one item of a product, in the supply's unit. "
      "`all_variants` applies to every variant unless a variant has its own amount in `per_variant` "
      "({variant_id: amount}; null removes that override, 0 leaves the supply out of that variant). "
      "Set per_plate=true when amounts are for a whole print plate (divided by the variant's units_per_plate). "
      "For a single-variant product just use all_variants.",
      {"product_id": INT, "supply_id": INT, "all_variants": NUM, "per_plate": {"type": "boolean"},
       "per_variant": {"type": "object", "additionalProperties": NUM}}, ["product_id", "supply_id"], write=True)
def set_recipe(args, key):
    p = get(Product, args["product_id"], "product")
    s = get(Supply, args["supply_id"], "supply")
    variants = {str(v.pk): v for v in p.variants.all()}
    row = RecipeRow.objects.filter(product=p, supply=s).first()

    def state(r):
        if r is None:
            return None
        return {"all_variants": None if r.base_qty is None else str(r.base_qty), "per_plate": r.per_plate,
                "per_variant": {str(c.variant_id): str(c.quantity) for c in r.cells.all()}}
    before = state(row)
    if row is None:
        row = RecipeRow(product=p, supply=s, sort=(p.rows.aggregate(m=Max("sort"))["m"] or 0) + 1)
    if "all_variants" in args:
        row.base_qty = dec(args["all_variants"], "all_variants")
    if "per_plate" in args:
        row.per_plate = bool(args["per_plate"])
    row.save()
    for vid, amount in (args.get("per_variant") or {}).items():
        if str(vid) not in variants:
            raise ToolError(f"{vid} isn't a variant of {p.name}. Its variants: "
                            + ", ".join(f"{k} = {v.name}" for k, v in variants.items()))
        if len(variants) == 1:          # one variant: its amount is the base amount
            row.base_qty = dec(amount, "amount")
            row.save()
            continue
        qty = dec(amount, f"amount for {variants[str(vid)].name}")
        if qty is None:
            RecipeCell.objects.filter(row=row, variant_id=int(vid)).delete()
        else:
            RecipeCell.objects.update_or_create(row=row, variant_id=int(vid), defaults={"quantity": qty})
    after = state(row)
    log(key, "set_recipe", f"product:{p.pk} supply:{s.pk}", f"Recipe for {p.name}: {s.name}", before, after)
    ctx = engine.Context()
    prod = Product.objects.prefetch_related("rows__cells").get(pk=p.pk)
    return {"recipe_row": after, "unit_costs_now": {v.name: money(ctx.evaluate(prod, v).cost.total) for v in prod.variants.all()}}


@tool("link_listing", "Tell the app which costed variant an Etsy listing's order items are. `match` is one "
      "variation value exactly as list_unlinked_items shows it (e.g. 'Size: 9 figs'), or omit it to link every "
      "item from the listing. Every past and future order from that listing then uses the variant's cost.",
      {"listing_id": INT, "variant_id": INT, "match": STR}, ["listing_id", "variant_id"], write=True)
def link_listing(args, key):
    v = get(Variant.objects.select_related("product"), args["variant_id"], "variant")
    match = (args.get("match") or "").strip()
    old = ItemLink.objects.filter(listing_id=int(args["listing_id"]), match=match).select_related("variant__product").first()
    before = {"variant": str(old.variant)} if old else None
    ItemLink.objects.update_or_create(listing_id=int(args["listing_id"]), match=match, defaults={"variant": v})
    scope = f"items with {match!r}" if match else "every item"
    log(key, "link_listing", f"listing:{args['listing_id']}", f"Linked {scope} of listing {args['listing_id']} to {v}",
        before, {"variant": str(v), "match": match})
    return {"linked": f"{scope} of listing {args['listing_id']}", "costed_as": str(v)}


@tool("request_sync", "Ask the sync service to pull from Etsy now. It starts within a minute; check etsy_status.",
      write=True)
def request_sync(args, key):
    conn = EtsyConnection.load()
    if not conn.connected:
        raise ToolError("Etsy isn't connected yet; the owner connects it on the Etsy page")
    EtsyConnection.objects.filter(pk=conn.pk).update(sync_requested=True)
    log(key, "request_sync", "etsy", "Requested an Etsy sync")
    return {"requested": True}


CONTENTS = {"type": "array", "description": "Supplies and how many of each, in the supply's unit",
            "items": {"type": "object", "properties": {"supply_id": INT, "quantity": NUM},
                      "required": ["supply_id", "quantity"], "additionalProperties": False}}
SIZE = {"type": ["integer", "null"], "description": "1 = smallest; an order with several items ships in the largest"}


def parse_contents(items, what) -> list[tuple[Supply, Decimal]]:
    if not isinstance(items, list):
        raise ToolError(f"{what} must be a list of {{supply_id, quantity}}")
    out, seen = [], set()
    for it in items:
        if not isinstance(it, dict) or "supply_id" not in it:
            raise ToolError(f"Each line of {what} needs a supply_id and a quantity")
        s = get(Supply, it["supply_id"], "supply")
        if s.pk in seen:
            raise ToolError(f"{s.name} is listed twice in {what}")
        seen.add(s.pk)
        q = dec(it.get("quantity"), f"quantity of {s.name}", positive=True)
        if q is None:
            raise ToolError(f"{s.name} needs a quantity")
        out.append((s, q))
    return out


def contents_state(qs):
    return [{"supply_id": ln.supply_id, "supply": ln.supply.name, "quantity": str(ln.quantity)}
            for ln in qs.select_related("supply")]


def size_value(v):
    if v is None:
        return None
    if not isinstance(v, int) or isinstance(v, bool) or v < 1 or v > 100:
        raise ToolError("size must be a whole number from 1 (smallest) to 100, or null")
    return v


PACKAGE_FIELDS = ["name", "size", "label_cost", "notes"]
PS_NAMES = {"type": "array", "items": STR,
            "description": "Pirate Ship saved-package names that count as this package (e.g. '6\" Cube 1 Lb'); "
                           "replaces the list. '(Modified)' versions match automatically."}


def ps_names_value(v) -> str:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ToolError("pirate_ship_names must be a list of names")
    return "\n".join(" ".join(x.split()) for x in v if x.strip())


def package_state(pkg):
    return {**snap(pkg, PACKAGE_FIELDS), "contents": contents_state(pkg.lines.all()),
            "pirate_ship_names": [n for n in pkg.pirate_ship_names.splitlines() if n.strip()]}


@tool("add_package", "Add a package: how an order ships. `contents` is the mailer or box and any packing "
      "material (supplies, usually 1 each); `label_cost` is what a Pirate Ship label usually costs for it; `size` "
      "ranks it (1 = smallest). Then put it on products with update_product (package_id).",
      {"name": STR, "size": SIZE, "label_cost": NUM, "notes": STR, "contents": CONTENTS, "pirate_ship_names": PS_NAMES},
      ["name"], write=True)
def add_package(args, key):
    name = args["name"].strip()
    if Package.objects.filter(name__iexact=name).exists():
        raise ToolError(f"A package called {name!r} already exists; use update_package")
    pkg = Package(name=name, size=size_value(args.get("size")), label_cost=dec(args.get("label_cost"), "label_cost"),
                  notes=args.get("notes") or "", pirate_ship_names=ps_names_value(args.get("pirate_ship_names") or []))
    save_checked(pkg)
    for s, q in parse_contents(args.get("contents") or [], "contents"):
        PackageLine.objects.create(package=pkg, supply=s, quantity=q)
    after = package_state(pkg)
    log(key, "add_package", f"package:{pkg.pk}", f"Added package {pkg.name}", None, after)
    return {"package_id": pkg.pk, **after, "cost_now": money(engine.Context().packages[pkg.pk].breakdown.total)}


@tool("update_package", "Change a package's name, size, typical label cost, notes or Pirate Ship saved-package "
      "names. `contents`, when given, replaces everything in the package. Pass null to clear size or label_cost.",
      {"package_id": INT, "name": STR, "size": SIZE, "label_cost": NUM, "notes": STR, "contents": CONTENTS,
       "pirate_ship_names": PS_NAMES}, ["package_id"], write=True)
def update_package(args, key):
    pkg = get(Package, args["package_id"], "package")
    fields = [f for f in PACKAGE_FIELDS if f in args]
    if not fields and "contents" not in args and "pirate_ship_names" not in args:
        raise ToolError("Nothing to change")
    before = package_state(pkg)
    for f in fields:
        v = args[f]
        if f == "size":
            v = size_value(v)
        elif f == "label_cost":
            v = dec(v, "label_cost")
        else:
            v = (v or "").strip()
        setattr(pkg, f, v)
    if "pirate_ship_names" in args:
        pkg.pirate_ship_names = ps_names_value(args["pirate_ship_names"])
    save_checked(pkg)
    if "contents" in args:
        new = parse_contents(args["contents"], "contents")
        pkg.lines.all().delete()
        for s, q in new:
            PackageLine.objects.create(package=pkg, supply=s, quantity=q)
    after = package_state(pkg)
    log(key, "update_package", f"package:{pkg.pk}", f"Updated package {pkg.name}", before, after)
    return {"package_id": pkg.pk, **after, "cost_now": money(engine.Context().packages[pkg.pk].breakdown.total)}


@tool("set_order_kit", "Set the order kit: what goes in every order once, however many items (e.g. bubble level, "
      "insert card). `contents` replaces the whole kit. Per-item things (strips, pads) belong in recipes.",
      {"contents": CONTENTS}, ["contents"], write=True)
def set_order_kit(args, key):
    new = parse_contents(args["contents"], "contents")
    before = contents_state(KitLine.objects.all())
    KitLine.objects.all().delete()
    for s, q in new:
        KitLine.objects.create(supply=s, quantity=q)
    after = contents_state(KitLine.objects.all())
    log(key, "set_order_kit", "order_kit", "Set the order kit", before, after)
    return {"order_kit": after, "cost_per_order_now": money(engine.Context().kit.total)}


@tool("set_order_package", "Pick the package one order actually shipped in, overriding the automatic choice (the "
      "largest of its items' packages). Pass package_id null to go back to automatic.",
      {"receipt_id": INT, "package_id": {"type": ["integer", "null"]}, "note": STR}, ["receipt_id"], write=True)
def set_order_package(args, key):
    rc = get(Receipt, args["receipt_id"], "order")
    old = OrderPackage.objects.filter(receipt_id=rc.pk).select_related("package").first()
    before = {"package": old.package.name, "note": old.note} if old else None
    if args.get("package_id") is None:
        OrderPackage.objects.filter(receipt_id=rc.pk).delete()
        after = None
        summary = f"Order {rc.pk}: package back to automatic"
    else:
        pkg = get(Package, args["package_id"], "package")
        OrderPackage.objects.update_or_create(receipt_id=rc.pk, defaults={"package": pkg,
                                                                          "note": (args.get("note") or "")[:200]})
        after = {"package": pkg.name, "note": (args.get("note") or "")[:200]}
        summary = f"Order {rc.pk} ships in {pkg.name}"
    log(key, "set_order_package", f"order:{rc.pk}", summary, before, after)
    o = analysis.Analyzer().order(analysis.receipts_qs().get(pk=rc.pk))
    return {"receipt_id": rc.pk, "package": o.package.name if o.package else None, "package_how": o.package_how,
            "profit_now": money(o.profit)}


@tool("set_photo", "Set a product's or supply's photo, from a public https image link (e.g. the maker's product "
      "photo) or from a file (`image_base64`, up to 15 MB; `source` says where it came from). The app shrinks it "
      "to 1600 px and strips camera data. Products without their own photo already show their Etsy listing's "
      "main photo, so this is mostly for supplies.",
      {"kind": {"type": "string", "enum": ["product", "supply"]}, "id": INT, "image_url": STR, "image_base64": STR,
       "source": STR}, ["kind", "id"], write=True)
def set_photo(args, key):
    model = Product if args["kind"] == "product" else Supply
    obj = get(model, args["id"], args["kind"])
    url, data = (args.get("image_url") or "").strip(), args.get("image_base64") or ""
    if bool(url) == bool(data):
        raise ToolError("Give either image_url or image_base64")
    before = {"photo": obj.photo.name or None}
    try:
        photos.set_photo(obj, photos.fetch(url) if url else photos.decode_base64(data))
    except photos.PhotoError as e:
        raise ToolError(str(e))
    after = {"photo": obj.photo.name, "source": (url or args.get("source") or "uploaded file")[:300]}
    log(key, "set_photo", f"{args['kind']}:{obj.pk}", f"Set the photo of {obj.name}", before, after)
    return {"kind": args["kind"], "id": obj.pk, "name": obj.name, "photo": obj.photo.name}


def ps_summary_json(s: dict) -> dict:
    return {**s, "first": s["first"].date().isoformat() if s.get("first") else None,
            "last": s["last"].date().isoformat() if s.get("last") else None}


@tool("pirate_ship_summary", "Imported Pirate Ship labels: how many matched Etsy orders (by tracking number, or by "
      "name and date), and per Pirate Ship saved package the label count, typical cost and which app package it "
      "counts as. include_unmatched lists labels not on any order here.",
      {"include_unmatched": {"type": "boolean"}})
def pirate_ship_summary(args, key):
    out = ps_summary_json(pirateship.summary())
    if args.get("include_unmatched"):
        out["unmatched_labels"] = [{"tracking": sh.tracking, "date": day(sh.created),
                                    "saved_package": sh.saved_package, "cost": money(sh.cost), "status": sh.status,
                                    "source": sh.source} for sh in Shipment.objects.filter(receipt_id=None)[:500]]
    return out


@tool("import_pirate_ship", "Import Pirate Ship's shipment-history export (Reports → View All Shipments → Export), "
      "CSV or XLSX, as base64. Labels are matched to Etsy orders; their real cost replaces the label estimate. "
      "Re-importing updates labels already here. Names, emails and addresses aren't kept.",
      {"file_base64": STR, "filename": STR}, ["file_base64"], write=True)
def import_pirate_ship(args, key):
    import base64
    import binascii
    try:
        content = base64.b64decode(args["file_base64"], validate=True)
    except (binascii.Error, ValueError):
        raise ToolError("file_base64 isn't valid base64")
    try:
        rep = pirateship.import_file(content, args.get("filename") or "")
    except pirateship.PirateShipError as e:
        raise ToolError(str(e))
    rep = ps_summary_json(rep)
    log(key, "import_pirate_ship", "pirate_ship", f"Imported {rep['rows']} Pirate Ship labels ({rep['new']} new)",
        None, {k: rep[k] for k in ("rows", "new", "updated", "matched_by_tracking", "matched_by_name_and_date",
                                   "unmatched")})
    return rep


@tool("set_color_filament", "Say which filament supply a listing colour is printed in (colour as Etsy shows it, "
      "e.g. 'Black'; '*' for every other colour). Variant filament grams are costed by the colour ordered; product "
      "pages assume Black.", {"color": STR, "supply_id": INT}, ["color", "supply_id"], write=True)
def set_color_filament(args, key):
    color = " ".join(args["color"].split())
    s = get(Supply, args["supply_id"], "supply")
    if s.category != "filament":
        raise ToolError(f"{s.name} isn't a filament supply")
    old = ColorFilament.objects.filter(color__iexact=color).select_related("supply").first()
    before = {"supply": old.supply.name} if old else None
    if old:
        old.supply = s
        old.save()
    else:
        ColorFilament.objects.create(color=color, supply=s)
    log(key, "set_color_filament", f"color:{color}", f"{color} is printed in {s.name}", before, {"supply": s.name})
    return {"rules": [{"color": r.color, "supply_id": r.supply_id, "supply": r.supply.name}
                      for r in ColorFilament.objects.select_related("supply")]}


# ---------------------------------------------------------------- dispatch
def call(name: str, args: dict, key) -> dict:
    t = TOOLS.get(name)
    if t is None:
        raise ToolError(f"Unknown tool {name!r}")
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object")
    unknown = set(args) - set(t.schema["properties"])
    if unknown:
        raise ToolError(f"Unknown argument(s): {', '.join(sorted(unknown))}")
    missing = [r for r in t.schema["required"] if args.get(r) in (None, "")]
    if missing:
        raise ToolError(f"Missing: {', '.join(missing)}")
    if t.write:
        with transaction.atomic():
            return t.fn(args, key)
    return t.fn(args, key)
