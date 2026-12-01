"""The costing maths: pure functions over plain values, no database.

Everything is Decimal. Each breakdown line is rounded to cents, and totals are the sum of the
rounded lines, so what's on screen always adds up.

Sign convention: a unit-cost breakdown lists costs as positive amounts. A profit breakdown is
signed: money in is positive, money out is negative, and the total is the profit.
A line whose amount is None is "not set": it is shown but not counted.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal("0")
CENT = Decimal("0.01")
HUNDRED = Decimal("100")


def cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def pct(x: Decimal) -> Decimal:
    return x / HUNDRED


def num(x: Decimal | int | None) -> str:
    """Decimal without trailing zeros: 6.50 -> '6.5', 1000.000 -> '1000'."""
    if x is None:
        return ""
    s = format(Decimal(x).normalize(), "f")
    return s


def money(x: Decimal) -> str:
    return f"${x:,.2f}"


def unit_money(x: Decimal) -> str:
    """Per-unit costs can be fractions of a cent (filament per gram)."""
    return f"${x:,.4f}" if abs(x) < 1 else f"${x:,.2f}"


@dataclass(frozen=True)
class Rates:
    transaction_pct: Decimal = Decimal("6.5")
    processing_pct: Decimal = Decimal("3")
    processing_fixed: Decimal = Decimal("0.25")
    listing_fee: Decimal = Decimal("0.20")
    offsite_ads_pct: Decimal = Decimal("15")
    offsite_ads_cap: Decimal = Decimal("100")
    share_save_pct: Decimal = Decimal("4")
    sales_tax_pct: Decimal = ZERO
    offsite_ads_on: bool = False
    share_save_on: bool = False
    # Optional costs: None means "not set", and the line is shown but not counted.
    filament_waste_pct: Decimal | None = None
    electricity_rate: Decimal | None = None   # $ per kWh
    printer_watts: Decimal | None = None
    labour_rate: Decimal | None = None        # $ per hour


@dataclass(frozen=True)
class Material:
    name: str
    unit: str
    qty: Decimal                  # per item (already divided by units per plate)
    unit_cost: Decimal | None     # None: no purchase recorded yet
    is_filament: bool = False
    note: str = ""


@dataclass
class Line:
    label: str
    amount: Decimal | None
    detail: str = ""
    optional: bool = False
    group: str = ""          # "shipping": shipping the buyer paid for and its label, kept apart from margin


@dataclass
class Breakdown:
    lines: list[Line] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    revenue: Decimal = ZERO       # item sales the margin is measured against (shipping charged isn't revenue here)

    @property
    def total(self) -> Decimal:
        return sum((ln.amount for ln in self.lines if ln.amount is not None), ZERO)

    @property
    def profit(self) -> Decimal:
        """Everything: product profit plus shipping net."""
        return self.total

    @property
    def shipping_net(self) -> Decimal:
        """Shipping the buyer paid minus its label (negative: the label cost more). Etsy's fees, including
        its cut of the shipping money, are product costs; on free shipping the label is a product cost too."""
        return sum((ln.amount for ln in self.lines if ln.group == "shipping" and ln.amount is not None), ZERO)

    @property
    def has_shipping(self) -> bool:
        return any(ln.group == "shipping" for ln in self.lines)

    @property
    def product_profit(self) -> Decimal:
        return self.total - self.shipping_net

    @property
    def margin(self) -> Decimal | None:
        """Product profit over item sales; shipping is kept apart (owner's choice, 2026-11-30)."""
        return self.product_profit / self.revenue if self.revenue > 0 else None

    @property
    def complete(self) -> bool:
        return not self.warnings


def sale_price(price: Decimal, sale_pct: Decimal) -> Decimal:
    return cents(price * (1 - pct(sale_pct)))


# ---------------------------------------------------------------- costs
def materials_breakdown(materials: list[Material]) -> Breakdown:
    b = Breakdown()
    for m in materials:
        qty = f"{num(m.qty.quantize(Decimal('0.001')))} {m.unit}".strip()
        note = f" ({m.note})" if m.note else ""
        if m.unit_cost is None:
            b.lines.append(Line(m.name, None, f"{qty}{note} · no purchase price yet"))
            b.warnings.append(f"{m.name} has no purchase price yet")
        else:
            b.lines.append(Line(m.name, cents(m.qty * m.unit_cost), f"{qty} × {unit_money(m.unit_cost)}{note}"))
    return b


def unit_cost(materials: list[Material], rates: Rates,
              print_hours: Decimal | None = None, labour_minutes: Decimal | None = None) -> Breakdown:
    """What goes into one item, plus the optional waste / electricity / labour lines."""
    b = materials_breakdown(materials)
    if not materials:
        b.warnings.append("No recipe yet")

    filament = sum((m.qty * m.unit_cost for m in materials if m.is_filament and m.unit_cost is not None), ZERO)
    if rates.filament_waste_pct is None:
        b.lines.append(Line("Filament waste", None, "not set (Settings)", optional=True))
    elif filament:
        b.lines.append(Line("Filament waste", cents(filament * pct(rates.filament_waste_pct)),
                            f"{num(rates.filament_waste_pct)}% of filament", optional=True))

    missing = [n for n, v in (("print time", print_hours), ("printer watts", rates.printer_watts),
                              ("$/kWh", rates.electricity_rate)) if v is None]
    if missing:
        b.lines.append(Line("Electricity", None, "not set: needs " + ", ".join(missing), optional=True))
    else:
        kwh = print_hours * rates.printer_watts / 1000
        b.lines.append(Line("Electricity", cents(kwh * rates.electricity_rate),
                            f"{num(print_hours.quantize(Decimal('0.01')))} h × {num(rates.printer_watts)} W "
                            f"× ${num(rates.electricity_rate)}/kWh", optional=True))

    missing = [n for n, v in (("minutes per item", labour_minutes), ("hourly rate", rates.labour_rate)) if v is None]
    if missing:
        b.lines.append(Line("Labour", None, "not set: needs " + " and ".join(missing), optional=True))
    else:
        b.lines.append(Line("Labour", cents(labour_minutes / 60 * rates.labour_rate),
                            f"{num(labour_minutes)} min × ${num(rates.labour_rate)}/h", optional=True))
    return b


# ---------------------------------------------------------------- fees
def etsy_fees(item: Decimal, shipping: Decimal, rates: Rates, per_order: bool) -> list[Line]:
    """Etsy's cut of a sale. `per_order` adds the fixed processing fee, which is charged once per order."""
    base = item + shipping
    on = "item + shipping" if shipping else "item"
    lines = [Line("Etsy transaction fee", -cents(item * pct(rates.transaction_pct)),
                  f"{num(rates.transaction_pct)}% of item")]
    if shipping:
        lines.append(Line("Etsy fee on shipping", -cents(shipping * pct(rates.transaction_pct)),
                          f"{num(rates.transaction_pct)}% of shipping: a cost of the sale"))

    taxed = base * (1 + pct(rates.sales_tax_pct))
    processing = taxed * pct(rates.processing_pct) + (rates.processing_fixed if per_order else ZERO)
    detail = f"{num(rates.processing_pct)}% of {on}"
    if rates.sales_tax_pct:
        detail += f" + {num(rates.sales_tax_pct)}% sales tax"
    detail += f" + ${num(rates.processing_fixed)} per order" if per_order else " (the per-order part is in the order view)"
    lines.append(Line("Payment processing", -cents(processing), detail))

    lines.append(Line("Listing renewal", -cents(rates.listing_fee), "charged for each item sold"))

    if rates.offsite_ads_on:
        fee = min(base * pct(rates.offsite_ads_pct), rates.offsite_ads_cap)
        lines.append(Line("Offsite Ads fee", -cents(fee),
                          f"{num(rates.offsite_ads_pct)}% of {on}, capped at ${num(rates.offsite_ads_cap)}"))
    if rates.share_save_on:
        lines.append(Line("Share & Save credit", cents(base * pct(rates.share_save_pct)),
                          f"{num(rates.share_save_pct)}% back from Etsy"))
    return lines


# ---------------------------------------------------------------- profit
def item_profit(price: Decimal, cost: Breakdown, rates: Rates) -> Breakdown:
    """One item on its own: price minus what's in it minus the fees that grow with the price."""
    b = Breakdown(revenue=price, warnings=list(cost.warnings))
    b.lines.append(Line("Price", cents(price)))
    b.lines.append(Line("Unit cost", -cost.total, "everything inside the item"))
    b.lines += etsy_fees(price, ZERO, rates, per_order=False)
    return b


def order_profit(price: Decimal, shipping: Decimal | None, cost: Breakdown, kit: Breakdown,
                 package: Breakdown | None, package_name: str, label: Decimal | None, rates: Rates) -> Breakdown:
    """An order containing just this one item."""
    b = Breakdown(warnings=list(cost.warnings) + list(kit.warnings))
    ship = shipping if shipping is not None else ZERO
    free = shipping is not None and shipping == 0
    ship_group = "" if free else "shipping"      # free shipping: the label comes out of the product margin
    b.revenue = price
    b.lines.append(Line("Price", cents(price)))
    if shipping is None:
        b.lines.append(Line("Shipping charged", None, "not set on the product", group="shipping"))
        b.warnings.append("Shipping charged isn't set")
    elif free:
        b.lines.append(Line("Shipping charged", ZERO, "free shipping: the label is a product cost"))
    else:
        b.lines.append(Line("Shipping charged", cents(shipping), "what the buyer pays for shipping", group="shipping"))
    b.lines.append(Line("Unit cost", -cost.total, "everything inside the item"))
    b.lines.append(Line("Order kit", -kit.total, "goes in every order once"))
    if package is None:
        b.lines.append(Line("Packaging", None, "no package chosen"))
        b.lines.append(Line("Shipping label", None, "no package chosen", group=ship_group))
        b.warnings.append("No package chosen")
    else:
        b.warnings += package.warnings
        b.lines.append(Line("Packaging", -package.total, package_name))
        if label is None:
            b.lines.append(Line("Shipping label", None, f"label cost not set on {package_name}", group=ship_group))
            b.warnings.append(f"Label cost isn't set on {package_name}")
        else:
            b.lines.append(Line("Shipping label", -cents(label), f"typical Pirate Ship label · {package_name}",
                                group=ship_group))
    b.lines += etsy_fees(price, ship, rates, per_order=True)
    return b
