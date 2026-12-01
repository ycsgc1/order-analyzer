"""Profit for a real Etsy order.

Money in and Etsy's fees come from Etsy (actual where the sync has them, estimated from the fee
settings where it doesn't). What's in the box comes from the costing side: each order line is
matched to a costed variant, and the kit, packaging and label are the one-item-order estimates.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from costing import calc, engine
from costing.models import Product, Variant

from .models import ItemLink, Receipt, ReceiptItem

ZERO = Decimal("0")
FEE_WORDS = ("fee", "listing", "renew", "offsite", "transaction", "processing")


@dataclass
class ItemResult:
    item: ReceiptItem
    variant: Variant | None = None
    how: str = ""                       # "linked" (owner's rule) or "auto" (same listing ID / name)
    unit_cost: Decimal | None = None      # None: not linked, or the product has no recipe yet
    cost_complete: bool = False
    has_recipe: bool = False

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

    @property
    def profit(self):
        return self.breakdown.profit

    @property
    def margin(self):
        return self.breakdown.margin

    @property
    def revenue(self):
        return self.breakdown.revenue

    @property
    def fees(self):
        return sum((ln.amount for ln in self.breakdown.lines if ln.label.startswith(("Etsy", "Payment", "Listing",
                    "Offsite")) and ln.amount is not None), ZERO)


def is_fee(entry) -> bool:
    text = f"{entry.ledger_type} {entry.description}".lower()
    return entry.amount is not None and entry.amount < 0 and any(w in text for w in FEE_WORDS)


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
        self._variants = {}
        self._results = {}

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

    def result_for(self, variant: Variant) -> engine.VariantResult:
        if variant.pk not in self._results:
            product = self.products.get(variant.product.listing_id)
            if product is None or product.pk != variant.product_id:
                product = Product.objects.prefetch_related("rows__cells").get(pk=variant.product_id)
            self._results[variant.pk] = self.ctx.evaluate(product, variant)
        return self._results[variant.pk]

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
            ir = ItemResult(it, variant, how)
            if variant:
                vr = self.result_for(variant)
                ir.has_recipe = "no recipe" not in vr.flags
                ir.unit_cost = vr.cost.total if ir.has_recipe else None
                ir.cost_complete = ir.has_recipe and not vr.cost.warnings
                if vr.package:
                    packages.append(vr.package)
            items.append(ir)

        subtotal = receipt.subtotal if receipt.subtotal is not None else ZERO
        shipping = receipt.shipping or ZERO
        gift = receipt.gift_wrap or ZERO
        b.revenue = subtotal + shipping + gift
        detail = f"items {calc.money(receipt.items_total or ZERO)}"
        if receipt.discount:
            detail += f" − discount {calc.money(receipt.discount)}"
        b.lines.append(calc.Line("Items", subtotal, detail))
        b.lines.append(calc.Line("Shipping charged", shipping, "what the buyer paid for shipping"))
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
                b.lines.append(calc.Line(f"Cost: {label}", -calc.cents(ir.total_cost),
                                         f"{qty}unit cost {calc.money(ir.unit_cost)}"))
        if any(ir.variant is None for ir in items):
            flags.append("item not linked")
        if any(ir.variant and not ir.has_recipe for ir in items):
            flags.append("no recipe")
        elif any(ir.variant and not ir.cost_complete for ir in items):
            flags.append("cost incomplete")

        b.lines.append(calc.Line("Order kit", -self.ctx.kit.total, "goes in every order once"))
        pkg = max(packages, key=lambda p: p.breakdown.total + (p.label_cost or ZERO), default=None)
        if pkg is None:
            b.lines.append(calc.Line("Packaging", None, "no package known for these items"))
            b.lines.append(calc.Line("Shipping label", None, "estimate needs a package"))
            flags.append("no package")
        else:
            b.lines.append(calc.Line("Packaging", -pkg.breakdown.total, f"{pkg.name} (estimate)"))
            if pkg.label_cost is None:
                b.lines.append(calc.Line("Shipping label", None, f"label cost not set on {pkg.name}"))
                flags.append("no label cost")
            else:
                b.lines.append(calc.Line("Shipping label", -pkg.label_cost,
                                         f"typical label for {pkg.name} (estimate until Pirate Ship import)"))

        # Etsy's fees: ledger entries tied to this order, then the payment's processing fee.
        fee_entries = [e for e in receipt.ledger.all() if is_fee(e)]
        base = subtotal + shipping + gift
        actual = bool(fee_entries)
        if fee_entries:
            for e in fee_entries:
                b.lines.append(calc.Line(f"Etsy: {e.description or e.ledger_type}", e.amount, "actual, from Etsy's ledger"))
        else:
            b.lines.append(calc.Line("Etsy transaction fee", -calc.cents(base * calc.pct(rates.transaction_pct)),
                                     f"estimate: {calc.num(rates.transaction_pct)}% of items + shipping"))
            qty = sum(ir.item.quantity for ir in items) or 1
            b.lines.append(calc.Line("Listing renewal", -calc.cents(rates.listing_fee * qty),
                                     f"estimate: {calc.money(rates.listing_fee)} × {qty} sold"))
        has_processing = any("processing" in f"{e.ledger_type} {e.description}".lower() for e in fee_entries)
        if not has_processing:
            pay = next(iter(receipt.payments.all()), None)
            fees = None
            if pay:
                fees = pay.adjusted_fees if pay.adjusted_fees is not None else pay.amount_fees
            if fees is not None:
                b.lines.append(calc.Line("Payment processing", -abs(fees), "actual, from Etsy's payment record"))
                actual = True
            else:
                taxed = base + (receipt.tax or ZERO)
                b.lines.append(calc.Line("Payment processing", -calc.cents(taxed * calc.pct(rates.processing_pct)
                                                                         + rates.processing_fixed),
                                         f"estimate: {calc.num(rates.processing_pct)}% + "
                                         f"{calc.money(rates.processing_fixed)}"))
        if not fee_entries:
            flags.append("fees estimated")
        return OrderResult(receipt, items, b, flags, fees_actual=actual)

    def orders(self, receipts) -> list[OrderResult]:
        return [self.order(r) for r in receipts]


def receipts_qs():
    return Receipt.objects.prefetch_related("items", "payments", "ledger")
