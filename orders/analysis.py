"""Profit for a real Etsy order.

Money in and Etsy's fees come from Etsy (actual where the sync has them, estimated from the fee
settings where it doesn't). What's in the box comes from the costing side: each order line is
matched to a costed variant, and the kit, packaging and label are the one-item-order estimates.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from django.utils import timezone

from costing import calc, engine
from costing.models import Package, Product, Variant

from . import ledger
from .models import ItemLink, OrderPackage, Receipt, ReceiptItem, Shipment

ZERO = Decimal("0")
COLOR_NAMES = ("color", "colour", "primary color", "primary colour")


def item_color(item) -> str | None:
    """The colour an order line was bought in (its "Color" / "Primary color" option), for costing its
    filament. Options like "Plate Insert Color" are LEGO plates, not filament, so they're skipped."""
    named = [((v.get("formatted_name") or "").strip().lower(), (v.get("formatted_value") or "").strip())
             for v in item.variations or []]
    for name, value in named:
        if name in COLOR_NAMES and value:
            return value
    for name, value in named:
        if ("color" in name or "colour" in name) and value and not any(w in name for w in ("plate", "insert", "accent")):
            return value
    return None


@dataclass
class ItemResult:
    item: ReceiptItem
    variant: Variant | None = None
    how: str = ""                       # "linked" (owner's rule) or "auto" (same listing ID / name)
    unit_cost: Decimal | None = None      # None: not linked, or the product has no recipe yet
    cost_complete: bool = False
    has_recipe: bool = False
    color: str | None = None              # the colour it was bought in (its filament is costed by it)

    @property
    def total_cost(self):
        return None if self.unit_cost is None else self.unit_cost * self.item.quantity


@dataclass
class OrderResult:
    receipt: Receipt
    items: list[ItemResult]
    breakdown: calc.Breakdown
    flags: list[str] = field(default_factory=list)
    fees_actual: bool = False
    counted: bool = True              # False for canceled orders: shown, but not in totals
    package: Package | None = None    # what the order is costed as shipping in
    auto_package: Package | None = None   # the automatic pick: the largest of its items' packages
    package_how: str = ""             # "chosen" (owner), "pirate_ship" (the label's saved package), "auto", or ""
    labels: list = field(default_factory=list)   # Pirate Ship labels matched to this order (refunded ones too)
    free_shipping: bool = False       # the buyer paid nothing for shipping: the label is a product cost
    label_estimated: bool = False     # no actual label (Pirate Ship or Etsy) matched: a typical cost is used

    @property
    def profit(self):
        """Everything: product profit plus shipping net."""
        return self.breakdown.profit

    @property
    def product_profit(self):
        return self.breakdown.product_profit

    @property
    def shipping_net(self):
        return self.breakdown.shipping_net

    @property
    def shipping_charged(self):
        return self.receipt.shipping or ZERO

    @property
    def items_gross(self):
        """Item prices before the order's discount (Etsy sale or coupon)."""
        return self.receipt.items_total if self.receipt.items_total is not None else self.revenue

    @property
    def discount(self):
        return self.receipt.discount or ZERO

    @property
    def units(self):
        return sum(ir.item.quantity for ir in self.items)

    @property
    def label_cost(self):
        ln = next((ln for ln in self.breakdown.lines if ln.label == "Shipping label"), None)
        return None if ln is None or ln.amount is None else -ln.amount

    @property
    def offsite_ads(self):
        """Offsite Ads fee on this order (after any refund of it), already inside its fees."""
        return -sum((e.amount for e in self.receipt.ledger.all()
                     if e.amount is not None and (e.ledger_type or "").lower().startswith("offsite_ads_fee")), ZERO)

    @property
    def margin(self):
        return self.breakdown.margin

    @property
    def revenue(self):
        return self.breakdown.revenue

    fees: Decimal = ZERO              # all of Etsy's fees on this order (negative)




class Analyzer:
    """Load once per request; then `order(receipt)` for each order."""

    def __init__(self):
        self.ctx = engine.Context()
        self.links = defaultdict(list)
        for link in ItemLink.objects.select_related("variant"):
            self.links[link.listing_id].append(link)
        self.products = {}
        for p in Product.objects.prefetch_related("variants", "rows__cells").exclude(listing_id=None):
            self.products[p.listing_id] = p
        self.package_choices = dict(OrderPackage.objects.values_list("receipt_id", "package_id"))
        self.labels = defaultdict(list)
        for sh in Shipment.objects.exclude(receipt_id=None).order_by("created"):
            self.labels[sh.receipt_id].append(sh)
        self.ps_packages = {k: p for p in self.ctx.packages.values() for k in p.ps_keys()}
        self._variants = {}
        self._results = {}

    @staticmethod
    def largest(packages: list[Package]) -> Package | None:
        """The package a multi-item order needs: the highest size, then the dearest to ship."""
        return max(packages, key=lambda p: (p.size or 0, p.breakdown.total + (p.label_cost or ZERO)), default=None)

    def match(self, item: ReceiptItem) -> tuple[Variant | None, str]:
        pairs = set(item.pairs)
        links = self.links.get(item.listing_id, [])
        for link in links:
            if link.match and link.match in pairs:
                return link.variant, "linked"
        for link in links:
            if not link.match:
                return link.variant, "linked"
        product = self.products.get(item.listing_id)
        if product:
            variants = list(product.variants.all())
            if len(variants) == 1:
                return variants[0], "auto"
            values = {v.get("formatted_value", "").strip().lower() for v in item.variations}
            for v in variants:
                if v.name.strip().lower() in values:
                    return v, "auto"
        return None, ""

    def result_for(self, variant: Variant, color: str | None = None) -> engine.VariantResult:
        key = (variant.pk, self.ctx.filament_supply(color) if variant.filament_g else None)
        if key not in self._results:
            product = self.products.get(variant.product.listing_id)
            if product is None or product.pk != variant.product_id:
                product = Product.objects.prefetch_related("rows__cells").get(pk=variant.product_id)
            self._results[key] = self.ctx.evaluate(product, variant, color)
        return self._results[key]

    def order(self, receipt: Receipt) -> OrderResult:
        if receipt.canceled:
            items = [ItemResult(it, *self.match(it)) for it in receipt.items.all()]
            b = calc.Breakdown(lines=[calc.Line("Canceled", ZERO, "not counted: no sale, no fees, no costs")])
            return OrderResult(receipt, items, b, ["canceled"], counted=False)
        rates = self.ctx.rates
        b = calc.Breakdown()
        flags = []
        items = []
        packages = []
        for it in receipt.items.all():
            variant, how = self.match(it)
            ir = ItemResult(it, variant, how, color=item_color(it))
            if variant:
                vr = self.result_for(variant, ir.color)
                ir.has_recipe = "no recipe" not in vr.flags
                ir.unit_cost = vr.cost.total if ir.has_recipe else None
                ir.cost_complete = ir.has_recipe and not vr.cost.warnings
                if vr.package:
                    packages.append(vr.package)
            items.append(ir)

        subtotal = receipt.subtotal if receipt.subtotal is not None else ZERO
        shipping = receipt.shipping or ZERO
        gift = receipt.gift_wrap or ZERO
        b.revenue = subtotal + gift          # item sales; shipping charged is kept apart (shipping net)
        detail = f"items {calc.money(receipt.items_total or ZERO)}"
        if receipt.discount:
            detail += f" − discount {calc.money(receipt.discount)}"
        b.lines.append(calc.Line("Items", subtotal, detail))
        free = shipping == 0
        ship_group = "" if free else "shipping"     # free shipping: the label comes out of the product margin
        if free:
            b.lines.append(calc.Line("Shipping charged", ZERO, "free shipping: the label is a product cost"))
        else:
            b.lines.append(calc.Line("Shipping charged", shipping, "what the buyer paid for shipping", group="shipping"))
        if gift:
            b.lines.append(calc.Line("Gift wrap", gift))
        if receipt.refunded:
            b.lines.append(calc.Line("Refunded", -receipt.refunded, "money returned to the buyer"))

        for ir in items:
            if ir.variant:
                label = ir.variant.product.name + ("" if ir.variant.name == "Standard" else f" · {ir.variant.name}")
            else:
                label = ir.item.title[:60]
            qty = f"{ir.item.quantity} × " if ir.item.quantity > 1 else ""
            if ir.variant is None:
                b.lines.append(calc.Line(f"Cost: {label}", None, "not linked to a costed product yet"))
            elif ir.unit_cost is None:
                b.lines.append(calc.Line(f"Cost: {label}", None, "the product has no recipe yet"))
            else:
                filament = f" · {ir.color or engine.DEFAULT_COLOR} filament" if ir.variant.filament_g else ""
                b.lines.append(calc.Line(f"Cost: {label}", -calc.cents(ir.total_cost),
                                         f"{qty}unit cost {calc.money(ir.unit_cost)}{filament}"))
        if any(ir.variant is None for ir in items):
            flags.append("item not linked")
        if any(ir.variant and not ir.has_recipe for ir in items):
            flags.append("no recipe")
        elif any(ir.variant and not ir.cost_complete for ir in items):
            flags.append("cost incomplete")

        b.lines.append(calc.Line("Order kit", -self.ctx.kit.total, "goes in every order once"))
        auto = self.largest(packages)
        all_labels = self.labels.get(receipt.receipt_id, [])
        labels = [sh for sh in all_labels if sh.counts]
        from_label = self.largest([self.ps_packages[k] for sh in labels
                                   if (k := Package.ps_key(sh.saved_package)) in self.ps_packages])
        chosen = self.ctx.packages.get(self.package_choices.get(receipt.receipt_id))
        pkg = chosen or from_label or auto
        how = "chosen" if chosen else "pirate_ship" if from_label else "auto" if auto else ""
        if pkg is None:
            b.lines.append(calc.Line("Packaging", None, "no package known for these items"))
            flags.append("no package")
        else:
            if chosen:
                why = "chosen for this order"
            elif from_label:
                why = "from the Pirate Ship label"
            elif len({p.pk for p in packages}) > 1:
                why = "the largest of its items' packages"
            else:
                why = "estimate"
            b.lines.append(calc.Line("Packaging", -pkg.breakdown.total, f"{pkg.name} ({why})"))
        etsy_labels = [e for e in receipt.ledger.all()
                       if e.amount is not None and ledger.classify(e.ledger_type)[0] == ledger.LABEL]
        label_estimated = False
        if labels or etsy_labels:
            sources = []
            if labels:
                sources.append("Pirate Ship" + (f" ({len(labels)} labels)" if len(labels) > 1 else ""))
            if etsy_labels:
                sources.append("bought on Etsy")
            cost = sum((sh.cost for sh in labels), ZERO) - sum((e.amount for e in etsy_labels), ZERO)
            b.lines.append(calc.Line("Shipping label", -cost, "actual, " + " + ".join(sources), group=ship_group))
        elif pkg is None:
            label_estimated = True
            b.lines.append(calc.Line("Shipping label", None, "estimate needs a package", group=ship_group))
        elif pkg.label_cost is None:
            label_estimated = True
            b.lines.append(calc.Line("Shipping label", None, f"label cost not set on {pkg.name}", group=ship_group))
            flags.append("no label cost")
        else:
            label_estimated = True
            b.lines.append(calc.Line("Shipping label", -pkg.label_cost,
                                     f"estimate: typical label for {pkg.name} (no actual label matched)",
                                     group=ship_group))

        # Etsy's fees. Actual where the ledger has entries tied to this order (refunds of fees net
        # against them), estimated from Settings where it doesn't. Processing comes from the payment.
        base = subtotal + shipping + gift
        groups, unknown = {}, []
        for e in receipt.ledger.all():
            if e.amount is None:
                continue
            kind, label, _refund = ledger.classify(e.ledger_type)
            if kind == ledger.UNKNOWN and e.amount < 0:
                unknown.append(e)
                label = f"Etsy: {e.ledger_type or e.description}"
            elif kind != ledger.ORDER_FEE:
                continue
            total, n = groups.get(label, (ZERO, 0))
            groups[label] = (total + e.amount, n + 1)
        fee_lines = []
        for label, (total, n) in groups.items():     # all of Etsy's fees, including its cut of shipping, are product costs
            fee_lines.append(calc.Line(label, total, "actual, from Etsy's ledger" + (f" ({n} entries)" if n > 1 else "")))
        line_count = sum(1 for _ in items) or 1
        if groups:
            if "Listing renewal" not in groups:
                fee_lines.append(calc.Line("Listing renewal", -calc.cents(rates.listing_fee * line_count),
                                           f"estimate: {calc.money(rates.listing_fee)} × {line_count}, not found in the ledger"))
        else:
            flags.append("fees estimated")
            fee_lines.append(calc.Line("Etsy transaction fee", -calc.cents((subtotal + gift) * calc.pct(rates.transaction_pct)),
                                       f"estimate: {calc.num(rates.transaction_pct)}% of items"))
            if shipping:
                fee_lines.append(calc.Line("Etsy transaction fee on shipping",
                                           -calc.cents(shipping * calc.pct(rates.transaction_pct)),
                                           f"estimate: {calc.num(rates.transaction_pct)}% of shipping"))
            qty = sum(ir.item.quantity for ir in items) or 1
            fee_lines.append(calc.Line("Listing renewal", -calc.cents(rates.listing_fee * qty),
                                       f"estimate: {calc.money(rates.listing_fee)} × {qty} sold"))
        if unknown:
            flags.append("unknown ledger type")
        pay = next(iter(receipt.payments.all()), None)
        processing = None
        if pay:
            processing = pay.adjusted_fees if pay.adjusted_fees is not None else pay.amount_fees
        if processing is not None:
            fee_lines.append(calc.Line("Payment processing", -abs(processing), "actual, from Etsy's payment record"))
        else:
            taxed = base + (receipt.tax or ZERO)
            fee_lines.append(calc.Line("Payment processing", -calc.cents(taxed * calc.pct(rates.processing_pct)
                                                                       + rates.processing_fixed),
                                       f"estimate: {calc.num(rates.processing_pct)}% + {calc.money(rates.processing_fixed)}"))
        b.lines += fee_lines
        fees = sum((ln.amount for ln in fee_lines), ZERO)
        return OrderResult(receipt, items, b, flags, fees_actual=bool(groups) or processing is not None, fees=fees,
                           package=pkg, auto_package=auto, package_how=how, labels=all_labels,
                           free_shipping=free, label_estimated=label_estimated)

    def orders(self, receipts) -> list[OrderResult]:
        return [self.order(r) for r in receipts]


def totals(results: list[OrderResult]) -> dict:
    """Totals over counted orders. Margin is product profit over item sales; shipping net is apart."""
    counted = [r for r in results if r.counted]
    t = {"count": len(counted), "canceled": len(results) - len(counted)}
    for k in ("revenue", "fees", "product_profit", "shipping_charged", "shipping_net", "profit"):
        t[k] = sum((getattr(r, k) for r in counted), ZERO)
    t["free_shipping"] = sum(1 for r in counted if r.free_shipping)
    t["labels_estimated"] = sum(1 for r in counted if r.label_estimated)
    t["margin"] = t["product_profit"] / t["revenue"] if t["revenue"] else None
    return t


def overhead(first=None, last=None) -> dict:
    """Shop costs not tied to one order (Etsy Ads, listing fees, expired-listing renewals) in a window,
    by type and by month. They come out of profit for the window, not out of any order."""
    from . import periods
    from .models import LedgerEntry
    by_type, by_month = defaultdict(lambda: ZERO), defaultdict(lambda: defaultdict(lambda: ZERO))
    for lt, amount, created in periods.apply(LedgerEntry.objects.all(), first, last).values_list(
            "ledger_type", "amount", "created"):
        kind, label, _refund = ledger.classify(lt)
        if kind != ledger.OVERHEAD or amount is None:
            continue
        by_type[label] += amount
        by_month[timezone.localtime(created).strftime("%Y-%m")][label] += amount
    return {"total": sum(by_type.values(), ZERO), "by_type": dict(by_type),
            "by_month": {m: dict(v) for m, v in sorted(by_month.items())}}


def monthly(results: list[OrderResult], over: dict) -> list[dict]:
    """One row per month: orders, discounts, free shipping, Offsite Ads, Etsy Ads and profit."""
    rows = defaultdict(lambda: defaultdict(lambda: ZERO))
    for r in results:
        if not r.counted:
            continue
        m = rows[timezone.localtime(r.receipt.created).strftime("%Y-%m")]
        m["orders"] += 1
        m["units"] += r.units
        m["free_shipping_orders"] += r.free_shipping
        m["offsite_ads_orders"] += r.offsite_ads > 0
        for k in ("items_gross", "discount", "revenue", "shipping_charged", "fees", "offsite_ads", "product_profit",
                  "shipping_net", "profit"):
            m[k] += getattr(r, k)
        m["labels"] += r.label_cost or ZERO
    out = []
    for month in sorted(set(rows) | set(over["by_month"])):
        m = rows[month]
        oh = over["by_month"].get(month, {})
        oh_total = sum(oh.values(), ZERO)
        out.append({"month": month, **{k: m[k] for k in ("orders", "units", "free_shipping_orders", "offsite_ads_orders")},
                    **{k: m[k] for k in ("items_gross", "discount", "revenue", "shipping_charged", "labels", "fees",
                                         "offsite_ads", "product_profit", "shipping_net", "profit")},
                    "margin": m["product_profit"] / m["revenue"] if m["revenue"] else None,
                    "etsy_ads": oh.get("Etsy Ads (charged daily)", ZERO), "other_overhead": oh_total - oh.get("Etsy Ads (charged daily)", ZERO),
                    "profit_after_overhead": m["profit"] + oh_total})
    return out


def receipts_qs():
    return Receipt.objects.prefetch_related("items", "payments", "ledger")
