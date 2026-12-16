"""Packing slips as 4 × 6 in PDFs for a label printer.

Every field on Etsy's own packing slip comes from the order Etsy sent (kept whole in Receipt.raw):
ship-to address, scheduled ship date, order number and date, buyer, payment and shipping method,
each item with its options, quantity and price, and the totals down to the order total. Notes
from the buyer, gift messages and the seller's note print when there are any. The shop adds its
return address, logo, coupon and footer under Settings → Packing slips.

Gift orders hide prices, as Etsy does (Settings can show them). Each order starts on a new label,
so one PDF can hold every unshipped order. Labels are 4 in wide and as long as their content,
between Settings' shortest and longest slip (4 and 6 in by default); past the longest, an order
continues on another label. The PDF is laid out twice: once to measure each label, then for real.
"""
from __future__ import annotations

import base64
import io
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import timezone as dt_timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from django.utils import timezone
from fpdf import FPDF
from PIL import Image, ImageOps, UnidentifiedImageError

from costing import photos
from costing.models import ShopSettings

from .models import EtsyConnection, Listing, Receipt
from .sync import money as etsy_money

ASSETS = Path(__file__).parent / "assets"
FONT = ASSETS / "NotoSans-Regular.ttf"
FONT_BOLD = ASSETS / "NotoSans-Bold.ttf"
W, H = 288.0, 432.0                 # 4 × 6 in, in points
INCH = 72.0
M = 13.0                            # top and bottom margin
MX = 16.0                           # side margins: label printers can't print right to the edge
MAX_SCALE = 1.5                     # how much bigger a short slip may be drawn to fill its label
MIN_SCALE = 0.8                     # how much smaller a one- or two-item slip may be drawn to fit one label
SHRINK_ITEMS = 2                    # orders with more different items than this run onto more labels instead
ZERO = Decimal("0")
logging.getLogger("fontTools").setLevel(logging.WARNING)      # its font subsetting is chatty at INFO
OFF_ETSY = {"check": "Check", "mo": "Money order", "bt": "Bank transfer", "other": "Other"}


class SlipError(ValueError):
    pass


@dataclass
class SlipItem:
    title: str
    options: list[str]
    quantity: int
    price: Decimal | None
    listing_id: int | None
    image: bytes | None = None


@dataclass
class Slip:
    receipt_id: int
    shop_name: str
    shop_url: str
    ship_to: list[str]
    ship_by: date | None
    from_lines: list[str]
    order_date: date
    buyer: list[str]
    payment: str
    shipping_method: str
    items: list[SlipItem]
    totals: list[tuple[str, Decimal, bool]]       # (label, amount, bold)
    show_prices: bool
    notes: list[tuple[str, str]] = field(default_factory=list)
    is_gift: bool = False
    coupon_title: str = ""
    coupon_text: str = ""
    footer: str = ""
    scale: float = 1.0                       # set by layout(): >1 makes a short slip fill its label

    @property
    def count(self) -> int:
        return sum(i.quantity for i in self.items)


# ---------------------------------------------------------------- data
def local_date(ts) -> date | None:
    if not ts:
        return None
    if isinstance(ts, (int, float, str)):
        ts = datetime.fromtimestamp(int(ts), tz=dt_timezone.utc)
    return timezone.localtime(ts).date()


def address_lines(raw: dict, fallback_name: str = "") -> list[str]:
    """The ship-to address the way Etsy prints it: its formatted_address when it sent one."""
    formatted = (raw.get("formatted_address") or "").strip()
    if formatted:
        return [ln.strip() for ln in formatted.splitlines() if ln.strip()]
    city_line = ", ".join(x for x in (raw.get("city"), raw.get("state")) if x)
    if raw.get("zip"):
        city_line = f"{city_line} {raw['zip']}".strip()
    lines = [raw.get("name") or fallback_name, raw.get("first_line"), raw.get("second_line"), city_line,
             raw.get("country_iso")]
    return [str(x).strip() for x in lines if x and str(x).strip()]


def shipping_methods(transactions: list[dict]) -> str:
    seen = []
    for t in transactions:
        name = (t.get("shipping_upgrade") or t.get("shipping_method") or "").strip()
        if name and name not in seen:
            seen.append(name)
    return ", ".join(seen)


def payment_text(raw: dict, paid: bool) -> str:
    method = (raw.get("payment_method") or "").strip().lower()
    if method in OFF_ETSY:
        return f"{OFF_ETSY[method]}{'' if paid else ' (not paid yet)'}"
    return "Paid via Etsy Payments" if paid else "Not paid yet"


def totals(receipt: Receipt, items: list, raw: dict) -> list[tuple[str, Decimal, bool]]:
    """Item total, discount, subtotal, gift wrap, tax, shipping (and its discount) and the order total."""
    out = [("Item total", receipt.items_total if receipt.items_total is not None else
            sum(((i.price or ZERO) * i.quantity for i in items), ZERO), False)]
    if receipt.discount:
        out.append(("Shop discount", -receipt.discount, False))
    if receipt.subtotal is not None:
        out.append(("Subtotal", receipt.subtotal, False))
    if receipt.gift_wrap:
        out.append(("Gift wrap", receipt.gift_wrap, False))
    tax = (receipt.tax or ZERO) + (etsy_money(raw.get("total_vat_cost")) or ZERO)
    out.append(("Tax", tax, False))
    charged = receipt.shipping or ZERO
    listed = sum((i.shipping_cost or ZERO for i in items), ZERO)
    # Etsy's own slip shows free shipping as its full price minus a shipping discount, but the API
    # only sends what the buyer paid ($0), so a free order prints "Shipping total: Free".
    if listed > charged:                         # discounted shipping with its price known
        out += [("Shipping total", listed, False), ("Shipping discount", charged - listed, False)]
    else:
        out.append(("Shipping total", charged, False))
    grand = receipt.grandtotal if receipt.grandtotal is not None else (
        (receipt.subtotal or ZERO) + (receipt.gift_wrap or ZERO) + tax + charged)
    out.append(("Order total", grand, True))
    return out


def thumbnail(url: str) -> bytes | None:
    """A small greyscale JPEG of the listing photo (thermal printers print in black only)."""
    try:
        img = Image.open(photos.fetch(url))
        img.load()
    except (photos.PhotoError, UnidentifiedImageError, OSError):
        return None
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        flat = Image.new("RGBA", img.size, "white")
        flat.alpha_composite(img)
        img = flat
    img = ImageOps.autocontrast(img.convert("L"), cutoff=1)
    img.thumbnail((200, 200))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


def build(receipt: Receipt, s: ShopSettings | None = None, shop_name: str = "", images: dict | None = None,
          fetch_images: bool = True) -> Slip:
    s = s or ShopSettings.load()
    if not shop_name:
        shop_name = EtsyConnection.load().shop_name or ""
    raw = receipt.raw or {}
    txs = raw.get("transactions") or []
    rows = list(receipt.items.all())
    images = {} if images is None else images
    items = []
    for it in rows:
        options = [f"{v.get('formatted_name', '').strip()}: {v.get('formatted_value', '').strip()}"
                   for v in it.variations or [] if (v.get("formatted_value") or "").strip()]
        items.append(SlipItem(it.title, options, it.quantity, it.price, it.listing_id))
    if s.slip_photos and fetch_images:
        urls = dict(Listing.objects.filter(listing_id__in=[i.listing_id for i in items if i.listing_id])
                    .values_list("listing_id", "thumb_url"))
        for i in items:
            url = urls.get(i.listing_id)
            if url and url not in images:
                images[url] = thumbnail(url)
            i.image = images.get(url) if url else None
    is_gift = bool(raw.get("is_gift"))
    notes = []
    for key, label in (("message_from_buyer", "Note from buyer"), ("gift_message", "Gift message"),
                       ("message_from_seller", "Note from seller")):
        text = (raw.get(key) or "").strip()
        if text and (key != "gift_message" or is_gift):
            notes.append((label, text))
    buyer = [x for x in ((raw.get("buyer_email") or "").strip(),) if x]
    ship_by = min((d for d in (local_date(t.get("expected_ship_date")) for t in txs) if d), default=None)
    return Slip(
        receipt_id=receipt.receipt_id, shop_name=shop_name,
        shop_url=f"{shop_name.lower()}.etsy.com" if shop_name else "",
        ship_to=address_lines(raw, receipt.buyer_name), ship_by=ship_by,
        from_lines=[ln.strip() for ln in (s.slip_from or "").splitlines() if ln.strip()],
        order_date=local_date(receipt.created), buyer=buyer, payment=payment_text(raw, receipt.is_paid),
        shipping_method=shipping_methods(txs), items=items, totals=totals(receipt, rows, raw),
        show_prices=not is_gift or s.slip_gift_prices, notes=notes, is_gift=is_gift,
        coupon_title=s.slip_coupon_title.strip(), coupon_text=s.slip_coupon_text.strip(), footer=s.slip_footer.strip())


def open_orders():
    """Paid, not shipped, not canceled or refunded: what's waiting to be packed. Oldest first."""
    qs = Receipt.objects.filter(is_paid=True, is_shipped=False).prefetch_related("items").order_by("created")
    return [r for r in qs if r.to_ship]


# ---------------------------------------------------------------- logo
def logo_png(upload) -> str:
    """An uploaded logo -> greyscale PNG (on white, at most 1200 px wide), base64 for the settings row."""
    try:
        img = Image.open(upload)
        img.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise SlipError("That file isn't an image this app can read. Use PNG or JPEG.")
    img = ImageOps.exif_transpose(img).convert("RGBA")
    flat = Image.new("RGBA", img.size, "white")
    flat.alpha_composite(img)
    img = flat.convert("L")
    img.thumbnail((1200, 600))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return base64.b64encode(out.getvalue()).decode()


# ---------------------------------------------------------------- PDF
@lru_cache(maxsize=1)
def printable() -> frozenset:
    from fontTools.ttLib import TTFont
    return frozenset(TTFont(str(FONT)).getBestCmap())


def clean(text) -> str:
    """Drop characters the font can't draw (emoji and the like), so nothing prints as a box."""
    ok = printable()
    return "".join(ch for ch in str(text or "") if ord(ch) in ok or ch in "\n\t").strip()


def amount(v: Decimal) -> str:
    return f"−${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


class SlipPDF(FPDF):
    """While measuring (heights=None) every label is the longest length and `ends` collects how far
    down each one is used. Drawn again with those heights, every break lands in the same place:
    each check that fitted before still fits, and each that didn't still doesn't.

    Every size is multiplied by `scale` (the slip's; not fpdf's own `k`, its unit factor): short orders are drawn bigger so they fill
    the label instead of leaving it half empty."""

    def __init__(self, logo: bytes | None, longest: float = H, heights: list[float] | None = None):
        self.heights = heights
        self.h_longest = longest
        self.ends: list[float] = []
        self._low = 0.0
        self.scale = 1.0
        super().__init__(unit="pt", format=(W, longest))
        self.set_margins(MX, M, MX)
        self.set_auto_page_break(True, M)
        self.add_font("Noto", "", str(FONT))
        self.add_font("Noto", "B", str(FONT_BOLD))
        self.set_draw_color(0)
        self.set_text_color(0)
        self.logo = io.BytesIO(logo) if logo else None
        self.logo_aspect = 0.0
        if self.logo:
            with Image.open(self.logo) as im:
                self.logo_aspect = im.width / im.height
        self.slip: Slip | None = None
        self.first_page = 0
        self.set_title("Packing slips")
        self.set_creator("Order Analyzer")

    def z(self, v: float) -> float:
        """A size at this slip's scale."""
        return v * self.scale

    def font(self, style: str, size: float):
        self.set_font("Noto", style, size * self.scale)

    def will_page_break(self, height):
        breaks = super().will_page_break(height)
        if not breaks:
            self._low = max(self._low, self.y + height)
        return breaks

    def add_page(self, *args, **kwargs):
        if self.page:
            self.ends.append(max(self._low, self.y))
        self._low = 0.0
        if self.heights is not None:
            kwargs.pop("same", None)
            n = len(self.ends)
            kwargs["format"] = (W, self.heights[n] if n < len(self.heights) else self.h_longest)
        super().add_page(*args, **kwargs)

    def finish(self):
        if self.page:
            self.ends.append(max(self._low, self.y))

    # continuation labels carry the order number, so a loose second label is never a mystery
    def header(self):
        if self.slip and self.page > self.first_page:
            self.font("B", 7)
            self.cell(0, self.z(9), clean(f"{self.slip.shop_name}  ·  Order #{self.slip.receipt_id}  ·  continued "
                                          f"({self.page - self.first_page + 1})"), new_x="LMARGIN", new_y="NEXT")
            self.rule(0.6)
            self.ln(self.z(3))

    def rule(self, width=0.8):
        self.set_line_width(width)
        self.line(MX, self.get_y(), W - MX, self.get_y())

    def label(self, text, x, w):
        self.set_xy(x, self.get_y())
        self.font("B", 6.5)
        self.cell(w, self.z(8), clean(text), new_x="LEFT", new_y="NEXT")

    def lines(self, x, w, lines, size=8, bold_first=False):
        for n, ln in enumerate(lines):
            self.set_x(x)
            self.font("B" if bold_first and n == 0 else "", size)
            self.multi_cell(w, self.z(size + 2), clean(ln), align="L", new_x="LEFT", new_y="NEXT")

    def column(self, x, w, blocks, y0):
        """Stacked label + lines blocks in one column; returns the bottom y."""
        self.set_y(y0)
        for title, body, size, bold_first in blocks:
            if not body:
                continue
            self.label(title, x, w)
            self.lines(x, w, body, size, bold_first)
            self.set_y(self.get_y() + self.z(3))
        return self.get_y()

    def draw(self, slip: Slip):
        self.slip = None
        self.scale = slip.scale
        self.add_page()
        self.first_page = self.page
        self.slip = slip
        z = self.z
        inner = W - 2 * MX

        # shop: the logo centred across the top with the shop's name and Etsy address under it
        # (or the name in large type when there's no logo)
        top = self.get_y()
        if self.logo:
            logo_h = z(44) * min(1.0, self.scale)          # a squeezed slip gives up logo first
            logo_w = min(inner * 0.82, logo_h * self.logo_aspect)
            logo_h = logo_w / self.logo_aspect
            self.logo.seek(0)
            self.image(self.logo, x=(W - logo_w) / 2, y=top, w=logo_w, h=logo_h)
            self.set_y(top + logo_h + z(3))
            self.font("", 7)
            self.cell(inner, z(9), clean(f"{slip.shop_name}  ·  {slip.shop_url}" if slip.shop_url else slip.shop_name),
                      align="C", new_x="LMARGIN", new_y="NEXT")
        else:
            self.font("B", 15)
            self.cell(inner, z(18), clean(slip.shop_name), new_x="LMARGIN", new_y="NEXT")
            self.font("", 7)
            self.cell(inner, z(9), clean(slip.shop_url), new_x="LMARGIN", new_y="NEXT")
        self.set_y(self.get_y() + z(3))
        self.rule()
        self.set_y(self.get_y() + z(4))

        # ship to | order details
        left_w, gap = 142.0, 8.0
        right_x, right_w = MX + left_w + gap, inner - left_w - gap
        y0 = self.get_y()
        y_left = self.column(MX, left_w, [("Ship to", slip.ship_to, 9, True),
                                          ("Scheduled to ship by", [f"{slip.ship_by:%b %-d, %Y}"] if slip.ship_by else [], 8, True)], y0)
        y_right = self.column(right_x, right_w, [
            ("Order", [f"#{slip.receipt_id}"], 8.5, True),
            ("Order date", [f"{slip.order_date:%b %-d, %Y}"], 8, False),
            ("Shipping method", [slip.shipping_method] if slip.shipping_method else [], 8, False),
        ], y0)
        self.set_y(max(y_left, y_right))
        self.rule(0.6)
        self.set_y(self.get_y() + z(3))

        # from | buyer, payment
        y0 = self.get_y()
        y_left = self.column(MX, left_w, [("From", slip.from_lines, 7, False)], y0)
        y_right = self.column(right_x, right_w, [("Buyer", slip.buyer, 7, False),
                                                 ("Payment method", [slip.payment], 7, False)], y0)
        self.set_y(max(y_left, y_right))
        self.rule(0.6)
        self.set_y(self.get_y() + z(4))

        # items
        self.font("B", 8)
        self.cell(inner, z(10), f"{slip.count} item{'' if slip.count == 1 else 's'}", new_x="LMARGIN", new_y="NEXT")
        self.set_y(self.get_y() + z(2))
        for item in slip.items:
            self.item(item, slip.show_prices)

        # totals
        if slip.show_prices:
            self.set_y(self.get_y() + z(2))
            if self.will_page_break(z(10) * len(slip.totals)):      # the totals stay together
                self.add_page()
            for text, value, bold in slip.totals:
                if self.will_page_break(z(10)):
                    self.add_page()
                self.set_x(MX)
                self.font("B" if bold else "", 8 if bold else 7.5)
                self.cell(inner - z(62), z(10), text, align="R")
                shown = "Free" if text == "Shipping total" and not value else amount(value)
                self.cell(z(62), z(10), shown, align="R", new_x="LMARGIN", new_y="NEXT")
        elif slip.is_gift:
            self.font("", 7)
            self.cell(inner, z(10), "Gift order: prices hidden", new_x="LMARGIN", new_y="NEXT")

        # notes from the buyer, gift message, seller's note
        for title, text in slip.notes:
            self.set_y(self.get_y() + z(5))
            if self.will_page_break(z(30)):
                self.add_page()
            y = self.get_y()
            self.set_x(MX + z(5))
            self.font("B", 6.5)
            self.cell(inner - z(10), z(9), clean(title), new_x="LEFT", new_y="NEXT")
            self.font("", 8)
            self.multi_cell(inner - z(10), z(10), clean(text), align="L", new_x="LMARGIN", new_y="NEXT")
            self.set_line_width(0.8)
            self.rect(MX, y - z(2), inner, self.get_y() - y + z(5))
            self.set_y(self.get_y() + z(3))

        # coupon and footer
        if slip.coupon_title or slip.coupon_text:
            self.set_y(self.get_y() + z(6))
            if self.will_page_break(z(40)):
                self.add_page()
            y = self.get_y()
            box_w = z(84) if slip.coupon_title else 0.0
            if slip.coupon_title:
                self.set_line_width(1)
                with self.local_context():
                    self.set_dash_pattern(dash=3, gap=2)
                    self.rect(MX, y, box_w, z(30))
                self.set_xy(MX, y + z(8))
                self.font("B", 11)
                self.cell(box_w, z(14), clean(slip.coupon_title), align="C")
            self.set_xy(MX + box_w + (z(8) if box_w else 0), y + z(6))
            self.font("", 7.5)
            self.multi_cell(inner - box_w - (z(8) if box_w else 0), z(9.5), clean(slip.coupon_text), align="L",
                            new_x="LMARGIN", new_y="NEXT")
            self.set_y(max(self.get_y(), y + z(32)))
        if slip.footer:
            self.set_y(self.get_y() + z(6))
            self.font("", 7)
            self.multi_cell(inner, z(9), clean(slip.footer), align="C", new_x="LMARGIN", new_y="NEXT")

    def item(self, item: SlipItem, show_price: bool):
        z = self.z
        inner = W - 2 * MX
        img_w = z(36) if item.image else 0.0
        right_w = z(56)
        text_x = MX + (img_w + z(6) if img_w else 0)
        text_w = inner - (text_x - MX) - right_w - z(4)
        title = clean(item.title)
        self.font("B", 7.5)
        title_h = len(self.multi_cell(text_w, z(9.5), title, dry_run=True, output="LINES", align="L")) * z(9.5)
        need = max(img_w, title_h + z(9.5) * len(item.options)) + z(8)
        if self.will_page_break(min(need, H - 4 * M)):
            self.add_page()
        y = self.get_y()
        if item.image:
            self.image(io.BytesIO(item.image), x=MX, y=y, w=img_w, h=img_w, keep_aspect_ratio=True)
        self.set_xy(text_x, y)
        self.multi_cell(text_w, z(9.5), title, new_x="LEFT", new_y="NEXT", align="L")
        self.font("", 7.5)
        for opt in item.options:
            self.set_x(text_x)
            self.multi_cell(text_w, z(9.5), clean(opt), align="L", new_x="LEFT", new_y="NEXT")
        bottom = max(self.get_y(), y + img_w)
        self.set_xy(W - MX - right_w, y)
        if show_price and item.price is not None:
            self.font("B", 8)
            self.cell(right_w, z(10), f"{item.quantity} × ${item.price:,.2f}", align="R")
        else:
            self.font("B", 10)
            self.cell(right_w, z(12), f"Qty {item.quantity}", align="R")
        self.set_y(bottom + z(4))
        self.rule(0.4)
        self.set_y(self.get_y() + z(4))


def lengths(shortest_in, longest_in) -> tuple[float, float]:
    """Shortest and longest label in points: longest 3–12 in, shortest 2 in up to the longest."""
    longest = min(max(float(longest_in or 6), 3.0), 12.0) * INCH
    shortest = min(max(float(shortest_in or 0), 2.0) * INCH, longest)
    return shortest, longest


def draw_all(slips: list[Slip], logo: bytes | None, longest: float, heights: list[float] | None) -> SlipPDF:
    pdf = SlipPDF(logo, longest, heights)
    for slip in slips:
        pdf.draw(slip)
    pdf.finish()
    return pdf


def largest(ok, lo: float, hi: float) -> float:
    """The largest scale in [lo, hi] for which ok() holds, given that ok(lo) does (to within ~3%)."""
    if ok(hi):
        return hi
    for _ in range(5):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if ok(mid) else (lo, mid)
    return lo


def fill_scale(slip: Slip, logo: bytes | None, shortest: float, longest: float) -> float:
    """How big to draw a slip:
    - short: as big as fits the shortest length (up to MAX_SCALE), so the label isn't half empty;
    - one or two different items that don't fit one label: shrunk (down to MIN_SCALE) onto one;
    - anything longer: as big as fits on as few labels as it needs at normal size."""
    def drawn(k: float, length: float) -> SlipPDF:
        slip.scale = k
        return draw_all([slip], logo, length, None)

    def one_label(length: float):
        def ok(k: float) -> bool:
            pdf = drawn(k, length)
            return pdf.pages_count == 1 and pdf.ends[0] + M + 1 <= length
        return ok

    if one_label(shortest)(1.0):
        return largest(one_label(shortest), 1.0, MAX_SCALE)
    if longest > shortest and one_label(longest)(1.0):
        return 1.0                                   # fits one label of in-between length as it is
    if len(slip.items) <= SHRINK_ITEMS and one_label(longest)(MIN_SCALE):
        return largest(one_label(longest), MIN_SCALE, 1.0)
    labels = drawn(1.0, longest).pages_count
    return largest(lambda k: drawn(k, longest).pages_count <= labels, 1.0, MAX_SCALE)


def layout(slips: list[Slip], logo_b64: str = "", shortest_in=4, longest_in=6) -> tuple[SlipPDF, list[float]]:
    """Draw the labels, each as long as its content (within the limits). Returns the PDF and the
    label lengths in points. If the second pass ever broke differently from the measured one, the
    labels fall back to the longest length rather than cutting anything off."""
    if not slips:
        raise SlipError("No orders to print.")
    logo = base64.b64decode(logo_b64) if logo_b64 else None
    shortest, longest = lengths(shortest_in, longest_in)
    for slip in slips:
        slip.scale = fill_scale(slip, logo, shortest, longest)
    probe = draw_all(slips, logo, longest, None)
    heights = [min(longest, max(shortest, end + M + 1)) for end in probe.ends]
    pdf = draw_all(slips, logo, longest, heights)
    if pdf.pages_count != len(heights):
        heights = [longest] * probe.pages_count
        pdf = draw_all(slips, logo, longest, heights)
    return pdf, heights


def render(slips: list[Slip], logo_b64: str = "", shortest_in=4, longest_in=6) -> bytes:
    pdf, _heights = layout(slips, logo_b64, shortest_in, longest_in)
    return bytes(pdf.output())


def pdf_for(receipts, s: ShopSettings | None = None) -> bytes:
    s = s or ShopSettings.load()
    shop = EtsyConnection.load().shop_name or ""
    images: dict = {}
    return render([build(r, s, shop, images) for r in receipts], s.slip_logo, s.slip_min_inches, s.slip_max_inches)
