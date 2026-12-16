from datetime import date
from decimal import Decimal

from django.db import models

from . import calc


def money_field(**kw):
    return models.DecimalField(max_digits=10, decimal_places=2, **kw)


def pct_field(default=None, **kw):
    if default is None:
        kw.setdefault("null", True)
        kw.setdefault("blank", True)
    else:
        kw["default"] = Decimal(default)
    return models.DecimalField(max_digits=6, decimal_places=3, **kw)


class ShopSettings(models.Model):
    """One row. Fee rates are Etsy's US defaults as of 2026; check them against Etsy's fee page."""

    # The top bar on every page
    sale_pct = pct_field("0", verbose_name="Shop sale % off")
    offsite_ads_on = models.BooleanField(default=False, verbose_name="Sale came from an Offsite Ad")
    share_save_on = models.BooleanField(default=False, verbose_name="Sale came from a Share & Save link")

    transaction_pct = pct_field("6.5", verbose_name="Transaction fee %",
                                help_text="Charged on item price + shipping.")
    processing_pct = pct_field("3", verbose_name="Payment processing %",
                               help_text="Charged on the order total, including sales tax.")
    processing_fixed = money_field(default=Decimal("0.25"), verbose_name="Payment processing, fixed $ per order")
    listing_fee = money_field(default=Decimal("0.20"), verbose_name="Listing renewal $ per item sold")
    offsite_ads_pct = pct_field("15", verbose_name="Offsite Ads %",
                                help_text="15%, or 12% once the shop passes $10k a year.")
    offsite_ads_cap = money_field(default=Decimal("100"), verbose_name="Offsite Ads cap $ per order")
    share_save_pct = pct_field("4", verbose_name="Share & Save credit %")
    sales_tax_pct = pct_field("0", verbose_name="Typical sales tax %",
                              help_text="Only used for the processing fee, which Etsy charges on the taxed total.")

    filament_waste_pct = pct_field(verbose_name="Filament waste %",
                                   help_text="Optional. Failed prints and purge, added on top of filament.")
    electricity_rate = models.DecimalField(max_digits=8, decimal_places=4, null=True, blank=True,
                                           verbose_name="Electricity $ per kWh", help_text="Optional.")
    printer_watts = models.DecimalField(max_digits=8, decimal_places=1, null=True, blank=True,
                                        verbose_name="Printer average watts", help_text="Optional.")
    labour_rate = money_field(null=True, blank=True, verbose_name="Labour $ per hour", help_text="Optional.")

    # Packing slips (4x6 labels)
    slip_from = models.TextField(blank=True, verbose_name="Return address",
                                 help_text="Printed under From. One line per line, like Etsy's slip.")
    slip_logo = models.TextField(blank=True, editable=False,
                                 help_text="The slip's logo: a PNG, stored as base64 (set on the Settings page).")
    slip_coupon_title = models.CharField(max_length=40, blank=True, verbose_name="Coupon headline",
                                         help_text="e.g. 15% OFF. Leave blank for no coupon box.")
    slip_coupon_text = models.CharField(max_length=200, blank=True, verbose_name="Coupon text",
                                        help_text="e.g. Enter this coupon code at checkout: COMEBACK")
    slip_footer = models.TextField(blank=True, verbose_name="Footer note",
                                   help_text="Optional: a thank-you, a review request, your care instructions.")
    slip_min_inches = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("6"),
                                          verbose_name="Shortest slip (inches)",
                                          help_text="Short slips are drawn bigger to fill this length; longer ones "
                                                    "are cut to their content. 6 (with longest 6) = 4 × 6 labels.")
    slip_max_inches = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("6"),
                                          verbose_name="Longest slip (inches)",
                                          help_text="Past this a slip continues on another label. Make the shortest "
                                                    "smaller only on continuous paper, where shorter slips save paper.")
    slip_photos = models.BooleanField(default=True, verbose_name="Item photos on slips")
    slip_gift_prices = models.BooleanField(default=False, verbose_name="Show prices on gift orders",
                                           help_text="Etsy hides them when the buyer marks the order as a gift.")

    @classmethod
    def load(cls) -> "ShopSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def rates(self) -> calc.Rates:
        return calc.Rates(**{name: getattr(self, name) for name in calc.Rates.__dataclass_fields__})


class Supply(models.Model):
    CATEGORIES = [
        ("filament", "Filament"),
        ("adhesive", "Strips & adhesive"),
        ("lego", "LEGO parts"),
        ("hardware", "Hardware"),
        ("kit", "Install kit"),
        ("packaging", "Packaging"),
        ("other", "Other"),
    ]
    name = models.CharField(max_length=120)
    category = models.CharField(max_length=20, choices=CATEGORIES, default="other")
    unit = models.CharField(max_length=30, default="each",
                            help_text="What you count it in: g, pair, each, sheet… Purchases and recipes use this unit.")
    photo = models.ImageField(upload_to="photos/", blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["category", "name"]

    def __str__(self):
        return f"{self.name} ({self.unit})"

    def latest_purchase(self):
        return self.purchases.order_by("-date", "-id").first()


class Purchase(models.Model):
    supply = models.ForeignKey(Supply, related_name="purchases", on_delete=models.CASCADE)
    date = models.DateField(default=date.today)
    vendor = models.CharField(max_length=120, blank=True)
    quantity = models.DecimalField(max_digits=12, decimal_places=3,
                                   help_text="How many units you got, in the supply's unit (e.g. 1000 for a 1 kg spool).")
    total_paid = money_field(help_text="Everything you paid, including tax and shipping.")
    notes = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-date", "-id"]

    @property
    def unit_cost(self) -> Decimal:
        return self.total_paid / self.quantity


class Package(models.Model):
    """How a one-item order ships: the mailer or box and packing material, plus a typical label cost."""
    name = models.CharField(max_length=120)
    label_cost = money_field(null=True, blank=True, verbose_name="Typical label cost",
                             help_text="What a Pirate Ship label usually costs for this package.")
    size = models.PositiveSmallIntegerField(null=True, blank=True,
                                            help_text="1 = smallest. An order with several items ships in the "
                                                      "largest of their packages; blank counts as smallest.")
    pirate_ship_names = models.TextField(blank=True, verbose_name="Pirate Ship saved packages",
                                         help_text="One per line, as Pirate Ship names them (e.g. 6\" Cube 1 Lb). "
                                                   "Imported labels with these names count as this package.")
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @staticmethod
    def ps_key(name: str) -> str:
        """Pirate Ship saved-package name, normalised: case, spacing and a trailing "(Modified)" don't matter."""
        name = " ".join((name or "").split()).lower()
        return name.removesuffix("(modified)").strip()

    def ps_keys(self) -> set[str]:
        return {self.ps_key(n) for n in self.pirate_ship_names.splitlines() if n.strip()}


class PackageLine(models.Model):
    package = models.ForeignKey(Package, related_name="lines", on_delete=models.CASCADE)
    supply = models.ForeignKey(Supply, related_name="package_lines", on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=12, decimal_places=3, default=Decimal("1"))


class KitLine(models.Model):
    """The order kit: what goes in every order once, however many items it holds."""
    supply = models.ForeignKey(Supply, related_name="kit_lines", on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=12, decimal_places=3, default=Decimal("1"))


class Product(models.Model):
    name = models.CharField(max_length=120)
    listing_id = models.BigIntegerField(null=True, blank=True, verbose_name="Etsy listing ID")
    category = models.CharField(max_length=60, blank=True)
    photo = models.ImageField(upload_to="photos/", blank=True)
    shipping_charged = money_field(null=True, blank=True, verbose_name="Shipping charged to buyer",
                                   help_text="What the listing charges for shipping one item. 0 for free shipping.")
    package = models.ForeignKey(Package, null=True, blank=True, on_delete=models.SET_NULL,
                                verbose_name="Ships in", help_text="Variants can override this.")
    sale_pct_override = pct_field(verbose_name="Sale % for this product",
                                  help_text="Leave blank to use the shop sale in the top bar.")
    active = models.BooleanField(default=True, help_text="Untick to hide it from the products table.")
    no_materials = models.BooleanField(default=False, verbose_name="Nothing to cost",
                                       help_text="A fee or service with no materials or shipping (e.g. a design fee).")
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Variant(models.Model):
    """A version of a product that costs or sells differently (e.g. a size). Colour usually isn't one."""
    product = models.ForeignKey(Product, related_name="variants", on_delete=models.CASCADE)
    name = models.CharField(max_length=60, default="Standard")
    sort = models.IntegerField(default=0)
    price = money_field(null=True, blank=True, verbose_name="Regular price")
    units_per_plate = models.PositiveIntegerField(default=1)
    print_hours_per_plate = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    labour_minutes = models.DecimalField(max_digits=8, decimal_places=1, null=True, blank=True,
                                         verbose_name="Labour minutes per item")
    package = models.ForeignKey(Package, null=True, blank=True, on_delete=models.SET_NULL,
                                help_text="Blank: uses the product's package.")
    filament_g = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True,
                                     verbose_name="Filament per item (g)",
                                     help_text="All the filament one item takes, purge included. Costed by the "
                                               "colour ordered (Supplies → Filament by colour).")
    price_synced = models.DateTimeField(null=True, blank=True,
                                        help_text="When the price was last set from the Etsy listing.")

    class Meta:
        ordering = ["sort", "id"]

    def __str__(self):
        return f"{self.product.name} · {self.name}"


class ColorFilament(models.Model):
    """Which filament a listing colour is printed in, so grams are costed by the colour ordered.
    `color` is the colour as Etsy shows it ("Black", "Gold"); "*" covers every other colour."""
    OTHER = "*"
    color = models.CharField(max_length=40, unique=True)
    supply = models.ForeignKey(Supply, related_name="color_filaments", on_delete=models.CASCADE)

    class Meta:
        ordering = ["color"]

    def __str__(self):
        return f"{self.color} → {self.supply.name}"


class RecipeRow(models.Model):
    """One supply in a product's recipe. `base_qty` applies to every variant unless a cell overrides it."""
    product = models.ForeignKey(Product, related_name="rows", on_delete=models.CASCADE)
    supply = models.ForeignKey(Supply, related_name="recipe_rows", on_delete=models.PROTECT)
    per_plate = models.BooleanField(default=False, help_text="Amounts are for a whole plate; divide by units per plate.")
    base_qty = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    sort = models.IntegerField(default=0)

    class Meta:
        ordering = ["sort", "id"]
        constraints = [models.UniqueConstraint(fields=["product", "supply"], name="one_row_per_supply")]


class RecipeCell(models.Model):
    row = models.ForeignKey(RecipeRow, related_name="cells", on_delete=models.CASCADE)
    variant = models.ForeignKey(Variant, related_name="cells", on_delete=models.CASCADE)
    quantity = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["row", "variant"], name="one_cell_per_variant")]
