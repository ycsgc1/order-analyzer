from decimal import Decimal

from django import template

from .. import calc

register = template.Library()


@register.filter
def money(v):
    """$1,234.56, with a real minus sign for negatives; '—' when not set."""
    if v is None or v == "":
        return "—"
    v = Decimal(v)
    s = f"${abs(v):,.2f}"
    return f"−{s}" if v < 0 else s


@register.filter
def unitmoney(v):
    if v is None or v == "":
        return "—"
    return calc.unit_money(Decimal(v))


@register.filter
def num(v):
    """Number for an input box: no trailing zeros, blank when not set."""
    if v is None or v == "":
        return ""
    return calc.num(v)


@register.filter
def pct(v):
    """A ratio as a whole percent: 0.374 -> 37%."""
    if v is None or v == "":
        return "—"
    return f"{Decimal(v) * 100:.0f}%"


@register.filter
def linefield(pk, field):
    """Form field name for a kit/package line: 5|linefield:"supply" -> line-5-supply."""
    return f"line-{pk}-{field}"


@register.filter
def sortkey(v):
    """Machine-readable value for the sortable tables."""
    if v is None:
        return ""
    return str(v)
