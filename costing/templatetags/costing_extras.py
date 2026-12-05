from decimal import Decimal

from django import template

from .. import calc

register = template.Library()


@register.simple_tag(takes_context=True)
def listing_image(context, listing_id, size="thumb"):
    """URL of an Etsy listing's main photo, as the sync last saw it ('' if none).
    `size` is "thumb" (170 px) or "full" (570 px). Looked up once per request."""
    if not listing_id:
        return ""
    request = context.get("request")
    images = getattr(request, "_listing_images", None)
    if images is None:
        from orders.models import Listing      # late import: orders depends on costing, not the reverse
        images = {lid: (full, thumb) for lid, full, thumb in
                  Listing.objects.exclude(image_url="").values_list("listing_id", "image_url", "thumb_url")}
        if request is not None:
            request._listing_images = images
    full, thumb = images.get(int(listing_id), ("", ""))
    return (thumb or full) if size == "thumb" else (full or thumb)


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


@register.filter
def moneyrange(span):
    """(low, high) -> "$7.00–$12.00", or one amount when they're equal; '—' when not set."""
    if not span:
        return "—"
    lo, hi = span
    return money(lo) if lo == hi else f"{money(lo)}–{money(hi)}"


@register.filter
def pctrange(span):
    if not span:
        return "—"
    lo, hi = (pct(v) for v in span)
    return lo if lo == hi else f"{lo}–{hi}"


@register.filter
def low(span):
    """The low end of a (low, high) pair, for sorting."""
    return "" if not span else str(span[0])
