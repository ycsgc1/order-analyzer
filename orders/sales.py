"""Sales by product: what sells, how fast, and what it earns, in any order window.

Each order line gets its part of the order, in proportion to the line's price × quantity: of the
item sales (after the order's discount) and of the product profit (after Etsy's fees, the kit, the
packaging and, on free-shipping orders, the label). Shipping net stays out, as everywhere else.

Pace is orders per 30 days while the product was for sale in the window: from the later of the
window's first day and the day it went on sale (its Etsy listing's creation date, or its first sale
if that's earlier or unknown) to the window's last day. A product listed partway through isn't
diluted by the days it didn't exist, so a new item can be compared with the old ones.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from django.utils import timezone

from costing.models import Product, Variant

from .analysis import ZERO, Analyzer, OrderResult
from .models import ItemLink, Listing, ReceiptItem

DAYS = Decimal(30)

SORTS = [("revenue", "Item sales"), ("orders", "Orders"), ("units", "Units"), ("profit", "Product profit"),
         ("pace", "Pace"), ("margin", "Margin"), ("name", "Name")]
SORT_LABELS = dict(SORTS)
DEFAULT_SORT = "revenue"


@dataclass
class Sale:
    """One order line's part of its order."""
    key: tuple                  # ("p", product id), or ("x", title) for a line not linked to a product
    product: Product | None
    variant: Variant | None
    title: str
    color: str | None
    receipt_id: int
    day: date
    units: int
    revenue: Decimal
    profit: Decimal


def lines(results: list[OrderResult]) -> list[Sale]:
    out = []
    for r in results:
        if not r.counted:
            continue
        weights = [(ir.item.price or ZERO) * ir.item.quantity for ir in r.items]
        total = sum(weights, ZERO)
        day = timezone.localtime(r.receipt.created).date()
        for ir, w in zip(r.items, weights):
            part = (lambda v: v * w / total) if total else (lambda v: v / len(r.items))
            product = ir.variant.product if ir.variant else None
            key = ("p", product.pk) if product else ("x", ir.item.title[:80])
            out.append(Sale(key, product, ir.variant, ir.item.title, ir.color, r.receipt.receipt_id, day,
                            ir.item.quantity, part(r.revenue), part(r.product_profit)))
    return out


@dataclass
class Group:
    """Sales of one product (or one size, or one colour) in a window."""
    key: tuple
    name: str
    product: Product | None = None
    variant: Variant | None = None
    receipts: set = field(default_factory=set)
    units: int = 0
    revenue: Decimal = ZERO
    profit: Decimal = ZERO
    first_sale: date | None = None
    last_sale: date | None = None
    since: date | None = None           # on sale since (listing created or first ever sale)
    days: int | None = None             # days on sale in the window
    share: Decimal | None = None        # of the window's item sales
    rank: int | None = None             # by pace, among products that sold in the window
    partial: bool = False               # went on sale after the window began (pace counts from then)

    def add(self, s: Sale):
        self.receipts.add(s.receipt_id)
        self.units += s.units
        self.revenue += s.revenue
        self.profit += s.profit
        self.first_sale = min(self.first_sale or s.day, s.day)
        self.last_sale = max(self.last_sale or s.day, s.day)

    @property
    def orders(self) -> int:
        return len(self.receipts)

    @property
    def margin(self):
        return self.profit / self.revenue if self.revenue else None

    def _per30(self, v):
        return Decimal(v) * DAYS / self.days if self.days else None

    @property
    def pace(self):
        """Orders per 30 days on sale."""
        return self._per30(self.orders)

    @property
    def units_pace(self):
        return self._per30(self.units)

    @property
    def revenue_pace(self):
        return self._per30(self.revenue)


def group(sales: list[Sale], key) -> dict:
    out = {}
    for s in sales:
        k, name = key(s)
        g = out.get(k)
        if g is None:
            g = out[k] = Group(k, name, product=s.product)
        g.add(s)
    return out


def on_sale_since() -> dict[int, date]:
    """Product id -> the day it went on sale: the earliest of its listings' creation dates and its first sale."""
    an = Analyzer()
    tz = timezone.get_current_timezone()
    since: dict[int, date] = {}

    def note(pid, d):
        if d and (pid not in since or d < since[pid]):
            since[pid] = d

    listing_products = defaultdict(set)
    for p in Product.objects.exclude(listing_id=None).values_list("pk", "listing_id"):
        listing_products[p[1]].add(p[0])
    for lid, pid in ItemLink.objects.values_list("listing_id", "variant__product_id"):
        listing_products[lid].add(pid)
    for lid, made in Listing.objects.exclude(created=None).values_list("listing_id", "created"):
        for pid in listing_products.get(lid, ()):
            note(pid, made.astimezone(tz).date())
    for it in ReceiptItem.objects.select_related("receipt"):
        if it.receipt.canceled:
            continue
        variant, _how = an.match(it)
        if variant:
            note(variant.product_id, it.receipt.created.astimezone(tz).date())
    return since


def set_days(g: Group, first: date | None, last: date | None, since: date | None):
    start = max(d for d in (first, since) if d) if (first or since) else g.first_sale
    end = last or timezone.localdate()
    g.since = since
    g.days = (end - start).days + 1 if start and end >= start else None
    g.partial = bool(since and (first is None or since > first) and g.days)


def by_product(results: list[OrderResult], first: date | None, last: date | None, *, include_hidden=False,
               since: dict | None = None, sales: list[Sale] | None = None) -> list[Group]:
    """One row per product for the window, plus one per unlinked listing title that sold. Every active
    product is listed, sold or not. Sorted by item sales, highest first."""
    sales = lines(results) if sales is None else sales
    since = on_sale_since() if since is None else since
    groups = group(sales, lambda s: (s.key, s.product.name if s.product else s.title[:80]))
    products = Product.objects.all() if include_hidden else Product.objects.filter(active=True)
    for p in products:
        groups.setdefault(("p", p.pk), Group(("p", p.pk), p.name, product=p))
    total = sum((g.revenue for g in groups.values()), ZERO)
    for g in groups.values():
        set_days(g, first, last, since.get(g.product.pk) if g.product else None)
        g.share = g.revenue / total if total else None
    rows = sorted(groups.values(), key=lambda g: (-g.revenue, g.name.lower()))
    ranked = sorted((g for g in rows if g.orders and g.pace is not None), key=lambda g: -g.pace)
    for i, g in enumerate(ranked, 1):
        g.rank = i
    return rows


def sort_rows(rows: list[Group], how: str) -> list[Group]:
    if how == "name":
        return sorted(rows, key=lambda g: g.name.lower())
    attr = {"revenue": "revenue", "orders": "orders", "units": "units", "profit": "profit", "pace": "pace",
            "margin": "margin"}.get(how, "revenue")
    return sorted(rows, key=lambda g: (getattr(g, attr) is None, -(getattr(g, attr) or 0), g.name.lower()))


def product_detail(product: Product, all_results: list[OrderResult], window_ids: set, first, last) -> dict:
    """One product's sales: in the window by size and by colour, its pace against the other products,
    and its whole history by month next to the shop's."""
    all_sales = lines(all_results)
    sales = [s for s in all_sales if s.receipt_id in window_ids]
    since = on_sale_since()
    rows = by_product([r for r in all_results if r.receipt.receipt_id in window_ids], first, last,
                      since=since, sales=sales)
    me = next((g for g in rows if g.key == ("p", product.pk)), None) or Group(("p", product.pk), product.name, product)
    others = [g.pace for g in rows if g is not me and g.orders and g.pace is not None and g.product]
    avg_others = sum(others, ZERO) / len(others) if others else None
    ranked = sum(1 for g in rows if g.rank)

    mine = [s for s in sales if s.key == ("p", product.pk)]
    sizes = group(mine, lambda s: (s.variant.pk if s.variant else 0, s.variant.name if s.variant else "?"))
    order = {v.pk: i for i, v in enumerate(product.variants.all())}
    by_size = sorted(sizes.values(), key=lambda g: order.get(g.key, 99))
    colors = group(mine, lambda s: ((s.color or "not given").strip().lower(), s.color or "not given"))
    by_color = sorted(colors.values(), key=lambda g: (-g.orders, -g.units, g.name))
    for g in [*by_size, *by_color]:
        g.share = g.revenue / me.revenue if me.revenue else None

    # every month from its first sale to now, with the shop's item sales for its share
    shop = defaultdict(lambda: ZERO)
    for s in all_sales:
        shop[s.day.strftime("%Y-%m")] += s.revenue
    months = group([s for s in all_sales if s.key == ("p", product.pk)],
                   lambda s: (s.day.strftime("%Y-%m"), s.day.strftime("%b %Y")))
    history = []
    if months:
        y, m = (int(x) for x in min(months).split("-"))
        today = timezone.localdate()
        while (y, m) <= (today.year, today.month):
            k = f"{y}-{m:02d}"
            g = months.get(k) or Group(k, date(y, m, 1).strftime("%b %Y"))
            g.share = g.revenue / shop[k] if shop[k] else None
            history.append(g)
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    peak = max((g.orders for g in history), default=0)
    return {"me": me, "rank": me.rank, "ranked": ranked, "avg_others": avg_others,
            "vs_others": me.pace / avg_others if me.pace is not None and avg_others else None,
            "by_size": by_size, "by_color": by_color, "history": history[::-1], "peak": peak}
