"""Etsy orders, as pulled by the sync. Everything here can be pulled again from Etsy, except
EtsyConnection (sign-in tokens), ItemLink (the owner's item → variant choices) and OrderPackage
(the owner's package choice for one order)."""
from django.db import models

from costing.models import Package, Variant


CANCELED = {"canceled", "cancelled"}


def money(**kw):
    return models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, **kw)


class EtsyConnection(models.Model):
    """One row: the app keys (if not given as env vars), the sign-in tokens and sync settings.
    Never exported: the tokens are secrets and only work for this install."""
    keystring = models.CharField(max_length=100, blank=True)
    shared_secret = models.CharField(max_length=100, blank=True)
    access_token = models.TextField(blank=True)
    refresh_token = models.TextField(blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    scopes = models.CharField(max_length=200, blank=True)
    user_id = models.BigIntegerField(null=True, blank=True)
    shop_id = models.BigIntegerField(null=True, blank=True)
    shop_name = models.CharField(max_length=100, blank=True)
    connected_at = models.DateTimeField(null=True, blank=True)
    pending_state = models.CharField(max_length=100, blank=True)
    pending_verifier = models.CharField(max_length=200, blank=True)
    pull_since = models.DateField(null=True, blank=True,
                                  help_text="The first sync pulls orders from this date on. Blank = 90 days back.")
    receipts_synced_to = models.DateTimeField(null=True, blank=True)
    ledger_synced_to = models.DateTimeField(null=True, blank=True)
    backfill_from = models.DateField(null=True, blank=True,
                                     help_text="Pull everything from this date on the next sync, then clear. Set when "
                                               "'Pull orders from' moves earlier or a full re-pull is asked for.")
    sync_every_minutes = models.PositiveIntegerField(default=60)
    sync_requested = models.BooleanField(default=False)
    last_export_on = models.DateField(null=True, blank=True)

    @classmethod
    def load(cls) -> "EtsyConnection":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def connected(self) -> bool:
        return bool(self.refresh_token)


class SyncRun(models.Model):
    started = models.DateTimeField(auto_now_add=True)
    finished = models.DateTimeField(null=True, blank=True)
    ok = models.BooleanField(default=False)
    trigger = models.CharField(max_length=20, default="schedule")
    message = models.TextField(blank=True)
    receipts = models.PositiveIntegerField(default=0)
    payments = models.PositiveIntegerField(default=0)
    ledger = models.PositiveIntegerField(default=0)
    listings = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-started"]


class Listing(models.Model):
    listing_id = models.BigIntegerField(primary_key=True)
    title = models.CharField(max_length=300)
    state = models.CharField(max_length=30, blank=True)
    url = models.URLField(max_length=500, blank=True)
    price = money()
    updated = models.DateTimeField(null=True, blank=True)
    image_url = models.URLField(max_length=500, blank=True, help_text="The listing's main photo (570 px wide).")
    thumb_url = models.URLField(max_length=500, blank=True, help_text="The same photo, small.")
    inventory = models.JSONField(default=dict, blank=True, help_text="Etsy's inventory: options and their prices.")
    inventory_checked = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(null=True, blank=True, help_text="When the listing was first made on Etsy.")

    class Meta:
        ordering = ["title"]


class Receipt(models.Model):
    """An Etsy order."""
    receipt_id = models.BigIntegerField(primary_key=True)
    created = models.DateTimeField()
    updated = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=40, blank=True)
    is_paid = models.BooleanField(default=False)
    is_shipped = models.BooleanField(default=False)
    buyer_name = models.CharField(max_length=200, blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=60, blank=True)
    country = models.CharField(max_length=10, blank=True)
    currency = models.CharField(max_length=5, default="USD")
    items_total = money()       # Etsy total_price: sum of price × quantity, before discounts
    discount = money()          # discount_amt
    subtotal = money()          # items_total − discount
    shipping = money()          # total_shipping_cost charged to the buyer
    tax = money()               # total_tax_cost (Etsy collects and remits it)
    gift_wrap = money()
    grandtotal = money()
    refunded = money()
    payment_missing = models.BooleanField(default=False)   # Etsy answered 404 for its payment
    raw = models.JSONField(default=dict)

    class Meta:
        ordering = ["-created"]

    @property
    def canceled(self) -> bool:
        return (self.status or "").strip().lower() in CANCELED

    @property
    def to_ship(self) -> bool:
        """Paid, not shipped, not canceled or refunded: waiting to be packed."""
        return self.is_paid and not self.is_shipped and not self.canceled and "refund" not in (self.status or "").lower()

    @property
    def etsy_url(self):
        return f"https://www.etsy.com/your/orders/sold?order_id={self.receipt_id}"


class ReceiptItem(models.Model):
    """One line of an order (Etsy calls it a transaction)."""
    transaction_id = models.BigIntegerField(primary_key=True)
    receipt = models.ForeignKey(Receipt, related_name="items", on_delete=models.CASCADE)
    listing_id = models.BigIntegerField(null=True, blank=True)
    title = models.CharField(max_length=300, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    price = money()             # per unit, before order discounts
    shipping_cost = money()
    variations = models.JSONField(default=list)    # [{"formatted_name": "Size", "formatted_value": "9 figs"}, …]
    sku = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ["transaction_id"]

    @property
    def pairs(self) -> list[str]:
        """Each variation as "Name: Value", the strings ItemLink matches on."""
        return [f"{v.get('formatted_name', '').strip()}: {v.get('formatted_value', '').strip()}"
                for v in self.variations if v.get("formatted_value")]

    @property
    def variation_text(self) -> str:
        return " · ".join(self.pairs)


class Payment(models.Model):
    payment_id = models.BigIntegerField(primary_key=True)
    receipt = models.ForeignKey(Receipt, related_name="payments", on_delete=models.CASCADE)
    status = models.CharField(max_length=40, blank=True)
    amount_gross = money()
    amount_fees = money()       # payment processing fees
    amount_net = money()
    adjusted_gross = money()    # after refunds
    adjusted_fees = money()
    adjusted_net = money()
    raw = models.JSONField(default=dict)


class LedgerEntry(models.Model):
    """A line of the shop's payment account: fees, sales, deposits, refunds…"""
    entry_id = models.BigIntegerField(primary_key=True)
    created = models.DateTimeField()
    ledger_type = models.CharField(max_length=80, blank=True)
    description = models.CharField(max_length=300, blank=True)
    amount = money()
    currency = models.CharField(max_length=5, blank=True)
    reference_type = models.CharField(max_length=60, blank=True)
    reference_id = models.BigIntegerField(null=True, blank=True)
    receipt = models.ForeignKey(Receipt, null=True, blank=True, related_name="ledger", on_delete=models.SET_NULL)
    raw = models.JSONField(default=dict)

    class Meta:
        ordering = ["-created", "-entry_id"]


class ItemLink(models.Model):
    """The owner's rule for which costed variant an Etsy order item is.
    `match` is one "Name: Value" variation pair (e.g. "Size: 9 figs"), or blank for any variation."""
    listing_id = models.BigIntegerField()
    match = models.CharField(max_length=300, blank=True)
    variant = models.ForeignKey(Variant, related_name="item_links", on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["listing_id", "match"], name="one_link_per_match")]


class Shipment(models.Model):
    """One Pirate Ship label, from its shipment-history export. Only what costing needs is kept:
    no recipient name, email or address. `name_key` is a one-way hash of the recipient's name,
    used only to match a label to its order when Etsy has no tracking number for it."""
    tracking = models.CharField(max_length=60, unique=True)
    created = models.DateTimeField()
    cost = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=40, blank=True)           # Purchased, Refunded…
    saved_package = models.CharField(max_length=120, blank=True)    # Pirate Ship's preset name
    source = models.CharField(max_length=40, blank=True)            # "Etsy" when made from an Etsy order
    name_key = models.CharField(max_length=24, blank=True)
    receipt_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    match = models.CharField(max_length=20, blank=True)             # "tracking", "name+date" or ""
    imported = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]

    @property
    def counts(self) -> bool:
        """Refunded and voided labels cost nothing."""
        return self.status.lower() not in ("refunded", "voided", "void")


class OrderPackage(models.Model):
    """The owner's choice of package for one order, overriding the automatic pick (the largest of
    its items' packages). Keyed by Etsy's receipt id, like ItemLink by listing id, so a backup
    imports cleanly before the sync has pulled the order."""
    receipt_id = models.BigIntegerField(unique=True)
    package = models.ForeignKey(Package, related_name="order_choices", on_delete=models.CASCADE)
    note = models.CharField(max_length=200, blank=True)
    updated = models.DateTimeField(auto_now=True)
