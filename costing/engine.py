"""Turns database rows into calc inputs. Load one Context per request, then evaluate variants."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from . import calc
from .models import KitLine, Package, Product, Purchase, ShopSettings, Supply, Variant


@dataclass
class VariantResult:
    product: Product
    variant: Variant
    sale_pct: Decimal
    sale_price: Decimal | None
    cost: calc.Breakdown
    item_sale: calc.Breakdown | None = None
    item_regular: calc.Breakdown | None = None
    order_sale: calc.Breakdown | None = None
    order_regular: calc.Breakdown | None = None
    package: Package | None = None
    flags: list[str] = field(default_factory=list)

    @property
    def price(self):
        return self.variant.price

    @property
    def item(self):
        return self.item_sale

    @property
    def order(self):
        return self.order_sale


class Context:
    def __init__(self):
        self.settings = ShopSettings.load()
        self.rates = self.settings.rates()
        self.supplies = {s.id: s for s in Supply.objects.all()}
        latest = {}
        for p in Purchase.objects.order_by("date", "id"):
            latest[p.supply_id] = p           # later rows win: newest purchase
        self.latest = latest
        self.supply_cost = {sid: (latest[sid].unit_cost if sid in latest else None) for sid in self.supplies}
        self.kit = calc.materials_breakdown([self.material(k.supply_id, k.quantity) for k in KitLine.objects.all()])
        self.packages = {}
        for pkg in Package.objects.prefetch_related("lines"):
            pkg.breakdown = calc.materials_breakdown([self.material(ln.supply_id, ln.quantity) for ln in pkg.lines.all()])
            self.packages[pkg.id] = pkg

    def material(self, supply_id, qty, note="") -> calc.Material:
        s = self.supplies[supply_id]
        return calc.Material(s.name, s.unit, qty, self.supply_cost[supply_id], s.category == "filament", note)

    def variant_materials(self, product: Product, variant: Variant) -> list[calc.Material]:
        out = []
        for row in product.rows.all():
            cells = {c.variant_id: c.quantity for c in row.cells.all()}
            qty = cells.get(variant.id, row.base_qty)
            if not qty:                      # blank, or 0 to leave a base line out of this variant
                continue
            note = ""
            if row.per_plate and variant.units_per_plate > 1:
                note = f"{calc.num(qty)} per plate ÷ {variant.units_per_plate}"
                qty = qty / variant.units_per_plate
            out.append(self.material(row.supply_id, qty, note))
        return out

    def sale_pct_for(self, product: Product) -> Decimal:
        return product.sale_pct_override if product.sale_pct_override is not None else self.settings.sale_pct

    def evaluate(self, product: Product, variant: Variant) -> VariantResult:
        materials = self.variant_materials(product, variant)
        hours = None
        if variant.print_hours_per_plate is not None:
            hours = variant.print_hours_per_plate / variant.units_per_plate
        cost = calc.unit_cost(materials, self.rates, hours, variant.labour_minutes)
        sale_pct = self.sale_pct_for(product)
        pkg_id = variant.package_id or product.package_id
        pkg = self.packages.get(pkg_id) if pkg_id else None
        r = VariantResult(product, variant, sale_pct, None, cost, package=pkg)

        if variant.price is None:
            r.flags.append("no price")
        if not materials and not product.no_materials:
            r.flags.append("no recipe")
        if any(m.unit_cost is None for m in materials):
            r.flags.append("supply price missing")
        if not product.no_materials:         # a fee ships nothing of its own
            if product.shipping_charged is None:
                r.flags.append("shipping not set")
            if pkg is None:
                r.flags.append("no package")
            elif pkg.label_cost is None:
                r.flags.append("no label cost")

        if variant.price is not None:
            r.sale_price = calc.sale_price(variant.price, sale_pct)
            pkg_bd = pkg.breakdown if pkg else None
            pkg_name = pkg.name if pkg else ""
            label = pkg.label_cost if pkg else None
            for attr, price in (("sale", r.sale_price), ("regular", variant.price)):
                setattr(r, f"item_{attr}", calc.item_profit(price, cost, self.rates))
                setattr(r, f"order_{attr}", calc.order_profit(price, product.shipping_charged, cost, self.kit,
                                                              pkg_bd, pkg_name, label, self.rates))
        return r

    def all_results(self, include_inactive=False) -> list[VariantResult]:
        qs = Product.objects.prefetch_related("variants", "rows__cells")
        if not include_inactive:
            qs = qs.filter(active=True)
        return [self.evaluate(p, v) for p in qs for v in p.variants.all()]
