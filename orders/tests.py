"""Etsy sync and order analysis, against a fake Etsy that answers like the real v3 API."""
import json
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from costing.models import KitLine, Package, PackageLine, Product, Purchase, RecipeRow, Supply, Variant

from . import analysis, etsy, pirateship, sync
from .management.commands import etsy_sync as etsy_sync_cmd
from .models import (EtsyConnection, ItemLink, LedgerEntry, Listing, OrderPackage, Payment, Receipt, ReceiptItem,
                     Shipment, SyncRun)


def m(cents, divisor=100):
    return {"amount": cents, "divisor": divisor, "currency_code": "USD"}


RECEIPT = {
    "receipt_id": 3500000001, "status": "Completed", "is_paid": True, "is_shipped": True,
    "name": "Pat Buyer", "city": "Albany", "state": "NY", "country_iso": "US",
    "created_timestamp": 1764000000, "updated_timestamp": 1764100000,
    "total_price": m(1600), "discount_amt": m(400), "subtotal": m(1200), "total_shipping_cost": m(399),
    "total_tax_cost": m(100), "gift_wrap_price": m(0), "grandtotal": m(1699), "refunds": [],
    "transactions": [{
        "transaction_id": 9001, "listing_id": 555, "title": "Minifigure Wall Display", "quantity": 2,
        "price": m(800), "shipping_cost": m(0), "sku": "",
        "variations": [{"property_id": 1, "value_id": 2, "formatted_name": "Size", "formatted_value": "9 figs"},
                       {"property_id": 3, "value_id": 4, "formatted_name": "Primary color", "formatted_value": "Black"}],
    }],
}
PAYMENT = {"payment_id": 77, "receipt_id": 3500000001, "status": "settled", "amount_gross": m(1699),
           "amount_fees": m(76), "amount_net": m(1623), "adjusted_gross": None, "adjusted_fees": None,
           "adjusted_net": None}
LEDGER = [
    {"entry_id": 1, "ledger_id": 9, "amount": -104, "currency": "USD", "description": "Transaction fee",
     "ledger_type": "transaction", "reference_type": "transaction", "reference_id": "9001",
     "created_timestamp": 1764000100},
    {"entry_id": 2, "ledger_id": 9, "amount": -40, "currency": "USD", "description": "Listing fee",
     "ledger_type": "renew_sold", "reference_type": "listing", "reference_id": 555, "created_timestamp": 1764000100},
    {"entry_id": 3, "ledger_id": 9, "amount": 1699, "currency": "USD", "description": "Payment",
     "ledger_type": "payment", "reference_type": "receipt", "reference_id": 3500000001,
     "created_timestamp": 1764000100},
]
LISTING = {"listing_id": 555, "title": "Minifigure Wall Display", "state": "active",
           "url": "https://www.etsy.com/listing/555", "price": m(1200),
           "images": [{"rank": 2, "url_570xN": "https://i.etsystatic.com/b_570.jpg",
                       "url_170x135": "https://i.etsystatic.com/b_170.jpg"},
                      {"rank": 1, "url_570xN": "https://i.etsystatic.com/a_570.jpg",
                       "url_170x135": "https://i.etsystatic.com/a_170.jpg"}]}
def offer(size, color, cents):
    return {"property_values": [{"property_name": "Size", "values": [size]},
                                {"property_name": "Primary color", "values": [color]}],
            "offerings": [{"price": m(cents), "is_enabled": True, "is_deleted": False}]}


INVENTORY = {"products": [offer("9 figs", "Black", 1500), offer("9 figs", "White", 1500), offer("3 figs", "Black", 700),
                          {"is_deleted": True, "property_values": [], "offerings": [{"price": m(1)}]}]}
SOLD_OUT = {"listing_id": 556, "title": "Vinyl Record Mount", "state": "sold_out",
            "url": "https://www.etsy.com/listing/556", "price": m(1500),
            "images": [{"rank": 1, "url_570xN": "https://i.etsystatic.com/v_570.jpg",
                        "url_170x135": "https://i.etsystatic.com/v_170.jpg"}]}


class FakeEtsy:
    """Callable transport. Records every request; `token_status` can make refreshes fail."""

    def __init__(self, receipts=None, payment_404=()):
        self.calls = []
        self.token_status = 200
        self.receipts = receipts or [RECEIPT]
        self.payment_404 = set(payment_404)
        self.listing_fail = set()         # listing states that answer with an error
        self.inventory = {555: INVENTORY}

    def __call__(self, method, url, headers, form):
        self.calls.append((method, url, headers, form))
        path = urlparse(url).path.replace("/v3/application", "")

        def ok(body):
            return 200, json.dumps(body).encode(), {}
        if url == etsy.TOKEN_URL:
            if self.token_status != 200:
                return self.token_status, b'{"error": "invalid_grant"}', {}
            return ok({"access_token": "123.newtoken", "refresh_token": "refresh-2", "expires_in": 3600})
        if path == "/users/me":
            return ok({"user_id": 123, "shop_id": 42})
        if path == "/shops/42":
            return ok({"shop_id": 42, "shop_name": "3DMountables"})
        if path == "/shops/42/receipts":
            return ok({"count": len(self.receipts), "results": self.receipts})
        if path.endswith("/payments"):
            rid = int(path.split("/")[-2])
            if rid in self.payment_404:
                return 404, b'{"error": "Could not find a Shop Receipt"}', {}
            return ok({"count": 1, "results": [PAYMENT]} if rid == PAYMENT["receipt_id"] else {"count": 0, "results": []})
        if path.endswith("/ledger-entries"):
            return ok({"count": len(LEDGER), "results": LEDGER})
        if path.startswith("/listings/") and path.endswith("/inventory"):
            return ok(self.inventory.get(int(path.split("/")[2]), {"products": []}))
        if path == "/shops/42/listings":
            state = parse_qs(urlparse(url).query).get("state", ["active"])[0]
            if state in self.listing_fail:
                return 400, b'{"error": "state not allowed"}', {}
            found = [li for li in (LISTING, SOLD_OUT) if li["state"] == state]
            return ok({"count": len(found), "results": found})
        return 404, b'{"error": "not found"}', {}


def connected(**extra):
    conn = EtsyConnection.load()
    conn.keystring, conn.shared_secret = "key123", "secret456"
    conn.access_token, conn.refresh_token = "123.token", "refresh-1"
    conn.expires_at = timezone.now() + timedelta(hours=1)
    conn.shop_id = 42
    for k, v in extra.items():
        setattr(conn, k, v)
    conn.save()
    return conn


def client(conn, fake=None):
    return etsy.Client(conn, transport=fake or FakeEtsy(), sleep=lambda s: None)


class TempData(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.tmp, BACKUP_DIR=self.tmp,
                                          ETSY_KEYSTRING="", ETSY_SHARED_SECRET="", ETSY_REDIRECT_URI="")
        self.override.enable()

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)


class OAuthTests(TempData):
    def test_sign_in_round_trip(self):
        conn = EtsyConnection.load()
        conn.keystring, conn.shared_secret = "key123", "secret456"
        conn.save()
        fake = FakeEtsy()
        c = client(conn, fake)
        url = c.authorize_url("https://orders.example/etsy/callback")
        q = parse_qs(urlparse(url).query)
        self.assertEqual(q["client_id"], ["key123"])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertIn("transactions_r", q["scope"][0])
        c.finish({"code": "abc", "state": q["state"][0]}, "https://orders.example/etsy/callback")
        conn.refresh_from_db()
        self.assertEqual((conn.shop_id, conn.shop_name, conn.user_id), (42, "3DMountables", 123))
        self.assertEqual(conn.refresh_token, "refresh-2")
        self.assertEqual(conn.pending_state, "")
        token_call = fake.calls[0]
        self.assertEqual(token_call[2]["x-api-key"], "key123:secret456")
        self.assertGreater(len(token_call[3]["code_verifier"]), 40)

    def test_wrong_state_is_refused(self):
        conn = connected(pending_state="right")
        with self.assertRaises(etsy.EtsyError):
            client(conn).finish({"code": "abc", "state": "wrong"}, "https://x/etsy/callback")

    def test_env_keys_win(self):
        conn = connected()
        with override_settings(ETSY_KEYSTRING="envkey", ETSY_SHARED_SECRET="envsecret"):
            self.assertEqual(etsy.app_keys(conn), ("envkey", "envsecret"))


class SyncTests(TempData):
    def test_money(self):
        self.assertEqual(sync.money(m(1299)), D("12.99"))
        self.assertEqual(sync.money(m(5, 1)), D("5.00"))
        self.assertIsNone(sync.money(None))

    def test_full_sync(self):
        conn = connected()
        fake = FakeEtsy()
        run = sync.run(client(conn, fake), trigger="test")
        self.assertTrue(run.ok, run.message)
        r = Receipt.objects.get()
        self.assertEqual((r.subtotal, r.shipping, r.discount, r.tax), (D("12.00"), D("3.99"), D("4.00"), D("1.00")))
        item = ReceiptItem.objects.get()
        self.assertEqual(item.pairs, ["Size: 9 figs", "Primary color: Black"])
        self.assertEqual(Payment.objects.get().amount_fees, D("0.76"))
        self.assertEqual(LedgerEntry.objects.count(), 3)
        self.assertEqual(LedgerEntry.objects.get(pk=1).receipt_id, r.pk)        # via the transaction
        self.assertEqual(LedgerEntry.objects.get(pk=1).amount, D("-1.04"))
        self.assertEqual(LedgerEntry.objects.get(pk=2).receipt_id, r.pk)        # renewal: tied by listing + time
        self.assertEqual(LedgerEntry.objects.get(pk=3).receipt_id, r.pk)
        for _method, _url, headers, _form in fake.calls:
            self.assertEqual(headers["x-api-key"], "key123:secret456")
        # A second run is incremental and changes nothing
        run2 = sync.run(client(EtsyConnection.load(), fake))
        self.assertTrue(run2.ok)
        self.assertEqual(Receipt.objects.count(), 1)

    def test_listings_of_every_state_bring_their_main_photo(self):
        fake = FakeEtsy()
        run = sync.run(client(connected(), fake))
        self.assertTrue(run.ok, run.message)
        self.assertEqual(run.listings, 2)
        active = Listing.objects.get(pk=555)
        self.assertEqual(active.image_url, "https://i.etsystatic.com/a_570.jpg")       # rank 1 wins
        self.assertEqual(active.thumb_url, "https://i.etsystatic.com/a_170.jpg")
        self.assertEqual(Listing.objects.get(pk=556).state, "sold_out")
        queries = [parse_qs(urlparse(u).query) for _m, u, _h, _f in fake.calls if u.split("?")[0].endswith("/listings")]
        self.assertEqual({q["state"][0] for q in queries}, set(sync.LISTING_STATES))
        self.assertTrue(all(q["includes"] == ["Images"] for q in queries))
        # A reply without images keeps the photo; an empty image list clears it
        sync.save_listing({k: v for k, v in LISTING.items() if k != "images"})
        self.assertEqual(Listing.objects.get(pk=555).thumb_url, "https://i.etsystatic.com/a_170.jpg")
        sync.save_listing({**LISTING, "images": []})
        self.assertEqual(Listing.objects.get(pk=555).thumb_url, "")

    def test_a_listing_state_that_fails_doesnt_stop_the_sync(self):
        fake = FakeEtsy()
        fake.listing_fail = {"expired"}
        run = sync.run(client(connected(), fake))
        self.assertTrue(run.ok)
        self.assertIn("Expired listings not pulled", run.message)
        self.assertEqual(Listing.objects.count(), 2)

    def test_moving_pull_date_earlier_backfills_even_if_a_sync_is_running(self):
        conn = connected()
        self.assertTrue(sync.run(client(conn, FakeEtsy())).ok)
        self.client.post(reverse("etsy_settings"), {"pull_since": "2025-01-01", "sync_every_minutes": "60"})
        conn = EtsyConnection.load()
        self.assertEqual((str(conn.backfill_from), conn.sync_requested), ("2025-01-01", True))
        self.assertTrue(conn.access_token)                                  # tokens untouched by the save
        fake = FakeEtsy()
        run = sync.run(client(conn, fake))
        receipts_call = next(u for _m, u, _h, _f in fake.calls if "/receipts?" in u)
        start = int(parse_qs(urlparse(receipts_call).query)["min_last_modified"][0])
        self.assertEqual(start, 1735689600)                                 # 2025-01-01 00:00 UTC
        self.assertIn("Backfilled orders from", run.message)
        self.assertIsNone(EtsyConnection.load().backfill_from)              # done, cleared
        # A request made while a sync runs isn't lost: that run started without it
        stale = EtsyConnection.load()
        EtsyConnection.objects.filter(pk=stale.pk).update(backfill_from="2024-06-01")
        self.assertTrue(sync.run(client(stale, FakeEtsy())).ok)
        self.assertEqual(str(EtsyConnection.load().backfill_from), "2024-06-01")
        # The same date again doesn't re-pull; the checkbox does
        self.client.post(reverse("etsy_settings"), {"pull_since": "2025-01-01", "sync_every_minutes": "60"})
        EtsyConnection.objects.update(backfill_from=None)
        self.client.post(reverse("etsy_settings"), {"pull_since": "2026-06-01", "sync_every_minutes": "60"})
        self.assertIsNone(EtsyConnection.load().backfill_from)
        self.client.post(reverse("etsy_settings"), {"pull_since": "2026-06-01", "sync_every_minutes": "60", "repull": "on"})
        self.assertEqual(str(EtsyConnection.load().backfill_from), "2026-06-01")

    def test_canceled_and_missing_payments_dont_stop_the_sync(self):
        canceled = {**RECEIPT, "receipt_id": 3500000002, "status": "Canceled",
                    "transactions": [{**RECEIPT["transactions"][0], "transaction_id": 9002}]}
        no_payment = {**RECEIPT, "receipt_id": 3500000003,
                      "transactions": [{**RECEIPT["transactions"][0], "transaction_id": 9003}]}
        fake = FakeEtsy(receipts=[RECEIPT, canceled, no_payment], payment_404={3500000002, 3500000003})
        run = sync.run(client(connected(), fake))
        self.assertTrue(run.ok, run.message)
        asked = [u for _m, u, _h, _f in fake.calls if u.endswith("/payments")]
        self.assertFalse(any("3500000002" in u for u in asked))           # canceled: never asked
        self.assertTrue(Receipt.objects.get(pk=3500000003).payment_missing)
        self.assertEqual(LedgerEntry.objects.count(), 3)                     # the run carried on
        fake.calls.clear()
        fake.receipts = [RECEIPT]          # 3500000003 unchanged since: its missing payment isn't asked for again
        sync.run(client(EtsyConnection.load(), fake))
        self.assertFalse(any("3500000003/payments" in u for _m, u, _h, _f in fake.calls))

    def test_lapsed_sign_in_is_reported(self):
        conn = connected(expires_at=timezone.now() - timedelta(hours=1))
        fake = FakeEtsy()
        fake.token_status = 400
        run = sync.run(client(conn, fake))
        self.assertFalse(run.ok)
        self.assertIn("lapsed", run.message)


class AnalysisTests(TempData):
    def setUp(self):
        super().setUp()
        sync.save_receipt(RECEIPT)
        sync.save_payment(PAYMENT)
        for e in LEDGER:
            sync.save_ledger(e)
        sync.link_renewals()
        pla = Supply.objects.create(name="PLA", category="filament", unit="g")
        Purchase.objects.create(supply=pla, quantity=D("1000"), total_paid=D("20"))
        mailer = Supply.objects.create(name="Mailer", category="packaging")
        Purchase.objects.create(supply=mailer, quantity=D("10"), total_paid=D("3"))
        level = Supply.objects.create(name="Level", category="kit")
        Purchase.objects.create(supply=level, quantity=D("10"), total_paid=D("5"))
        KitLine.objects.create(supply=level, quantity=D("1"))
        pkg = Package.objects.create(name="Mailer", label_cost=D("4.00"))
        PackageLine.objects.create(package=pkg, supply=mailer, quantity=D("1"))
        self.product = Product.objects.create(name="Minifig", listing_id=555, package=pkg, shipping_charged=D("3.99"))
        self.small = Variant.objects.create(product=self.product, name="3 figs", price=D("7"))
        self.big = Variant.objects.create(product=self.product, name="9 figs", price=D("12"))
        RecipeRow.objects.create(product=self.product, supply=pla, base_qty=D("50"))   # $1.00 each

    def test_auto_match_by_variant_name_and_actual_fees(self):
        res = analysis.Analyzer().order(Receipt.objects.get())
        ir = res.items[0]
        self.assertEqual((ir.variant, ir.how), (self.big, "auto"))
        lines = {ln.label: ln.amount for ln in res.breakdown.lines}
        self.assertEqual(lines["Items"], D("12.00"))
        self.assertEqual(lines["Cost: Minifig · 9 figs"], D("-2.00"))         # 2 × $1.00
        self.assertEqual(lines["Order kit"], D("-0.50"))
        self.assertEqual(lines["Packaging"], D("-0.30"))
        self.assertEqual(lines["Shipping label"], D("-4.00"))
        self.assertEqual(lines["Etsy transaction fee"], D("-1.04"))            # actual, from the ledger
        self.assertEqual(lines["Listing renewal"], D("-0.40"))                 # actual, tied by listing + time
        self.assertEqual(lines["Payment processing"], D("-0.76"))              # actual, from the payment
        self.assertEqual(len([ln for ln in res.breakdown.lines if ln.amount and ln.amount > 0]), 2)  # sale credit isn't a fee
        # 12 + 3.99 − 2 − 0.5 − 0.3 − 4 − 1.04 − 0.40 − 0.76
        self.assertEqual(res.profit, D("6.99"))
        self.assertEqual(res.fees, D("-2.20"))
        # Shipping is kept apart: revenue is item sales, and shipping net = 3.99 charged − 4.00 label
        self.assertEqual((res.revenue, res.shipping_net, res.product_profit), (D("12.00"), D("-0.01"), D("7.00")))
        self.assertEqual(round(res.margin, 4), D("0.5833"))
        self.assertEqual(res.flags, [])

    def test_owner_link_beats_auto_and_estimates_without_ledger(self):
        ItemLink.objects.create(listing_id=555, match="Size: 9 figs", variant=self.small)
        LedgerEntry.objects.all().delete()
        res = analysis.Analyzer().order(Receipt.objects.get())
        self.assertEqual((res.items[0].variant, res.items[0].how), (self.small, "linked"))
        lines = {ln.label: ln.amount for ln in res.breakdown.lines}
        self.assertEqual(lines["Etsy transaction fee"], D("-0.78"))            # 6.5% of the 12.00 in items
        self.assertEqual(lines["Etsy transaction fee on shipping"], D("-0.26"))  # 6.5% of 3.99: a product cost
        self.assertEqual(res.shipping_net, D("-0.01"))                         # 3.99 paid − 4.00 label
        self.assertTrue(res.label_estimated)
        self.assertEqual(lines["Listing renewal"], D("-0.40"))                 # 2 sold
        self.assertIn("fees estimated", res.flags)

    def test_product_without_recipe_is_not_free(self):
        RecipeRow.objects.all().delete()
        res = analysis.Analyzer().order(Receipt.objects.get())
        self.assertIsNone(res.items[0].unit_cost)
        self.assertIn("no recipe", res.flags)
        self.assertIsNone({ln.label: ln.amount for ln in res.breakdown.lines}["Cost: Minifig · 9 figs"])

    def test_fee_refunds_net_and_tax_is_ignored(self):
        sync.save_ledger({"entry_id": 10, "amount": 50, "currency": "USD", "description": "transaction_refund",
                          "ledger_type": "transaction_refund", "reference_type": "transaction", "reference_id": "9001",
                          "created_timestamp": 1764000200})
        sync.save_ledger({"entry_id": 11, "amount": -100, "currency": "USD", "description": "sales_tax",
                          "ledger_type": "sales_tax", "reference_type": "receipt", "reference_id": 3500000001,
                          "created_timestamp": 1764000200})
        lines = {ln.label: ln.amount for ln in analysis.Analyzer().order(Receipt.objects.get()).breakdown.lines}
        self.assertEqual(lines["Etsy transaction fee"], D("-0.54"))            # −1.04 + 0.50 refunded
        self.assertNotIn("sales tax", " ".join(lines).lower())

    def test_ledger_types_are_classified(self):
        from . import ledger
        self.assertEqual(ledger.classify("offsite_ads_fee_refund")[0::2], (ledger.ORDER_FEE, True))
        self.assertEqual(ledger.classify("sales_tax")[0], ledger.NOT_A_FEE)
        self.assertEqual(ledger.classify("DISBURSE2")[0], ledger.NOT_A_FEE)
        self.assertEqual(ledger.classify("PAYMENT_PROCESSING_FEE")[0], ledger.NOT_A_FEE)
        self.assertEqual(ledger.classify("prolist")[0], ledger.OVERHEAD)
        self.assertEqual(ledger.classify("something_new")[0], ledger.UNKNOWN)

    def test_renewals_go_one_per_order(self):
        second = {**RECEIPT, "receipt_id": 3500000005, "created_timestamp": 1764000500,
                  "transactions": [{**RECEIPT["transactions"][0], "transaction_id": 9005}]}
        sync.save_receipt(second)
        sync.save_ledger({"entry_id": 20, "amount": -20, "currency": "USD", "description": "renew_sold_auto",
                          "ledger_type": "renew_sold_auto", "reference_type": "listing", "reference_id": 555,
                          "created_timestamp": 1764000090})     # closest to the FIRST order…
        sync.link_renewals()
        self.assertEqual(LedgerEntry.objects.get(pk=20).receipt_id, 3500000005)   # …which already has its one

    def test_canceled_order_is_shown_but_not_counted(self):
        Receipt.objects.filter(pk=RECEIPT["receipt_id"]).update(status="Canceled")
        res = analysis.Analyzer().order(Receipt.objects.get())
        self.assertFalse(res.counted)
        self.assertEqual((res.profit, res.flags), (D("0"), ["canceled"]))
        page = self.client.get(reverse("orders") + "?period=all")
        self.assertEqual(page.context["totals"]["count"], 0)
        self.assertEqual(page.context["totals"]["canceled"], 1)

    def two_item_order(self):
        """The receipt plus a vinyl mount that ships in a box: size 2, but cheaper to ship than the mailer."""
        box = Supply.objects.create(name="Box", category="packaging")
        Purchase.objects.create(supply=box, quantity=D("10"), total_paid=D("10"))
        self.box = Package.objects.create(name="Box", label_cost=D("3.00"), size=2)
        PackageLine.objects.create(package=self.box, supply=box, quantity=D("1"))
        vinyl = Product.objects.create(name="Vinyl", listing_id=556, package=self.box)
        Variant.objects.create(product=vinyl, name="Standard", price=D("15"))
        r = dict(RECEIPT, transactions=RECEIPT["transactions"] + [{
            "transaction_id": 9002, "listing_id": 556, "title": "Vinyl Record Mount", "quantity": 1,
            "price": m(1500), "shipping_cost": m(0), "sku": "", "variations": []}])
        return sync.save_receipt(r)

    def test_multi_item_order_ships_in_the_largest_package(self):
        rc = self.two_item_order()                       # before the Analyzer, which loads products once
        res = analysis.Analyzer().order(rc)
        lines = {ln.label: (ln.amount, ln.detail) for ln in res.breakdown.lines}
        self.assertEqual([ir.how for ir in res.items], ["auto", "auto"])
        self.assertEqual(lines["Packaging"][0], D("-1.00"))                    # the box, though the mailer costs more
        self.assertIn("largest", lines["Packaging"][1])
        self.assertEqual(lines["Shipping label"][0], D("-3.00"))
        self.assertEqual((res.package, res.package_how), (self.box, "auto"))
        Package.objects.filter(pk=self.box.pk).update(size=None)               # no sizes: the dearest wins, as before
        res = analysis.Analyzer().order(Receipt.objects.get())
        self.assertEqual(res.package.name, "Mailer")

    def test_owner_can_pick_an_orders_package(self):
        rc = self.two_item_order()
        mailer = Package.objects.get(name="Mailer")
        OrderPackage.objects.create(receipt_id=rc.pk, package=mailer)
        res = analysis.Analyzer().order(Receipt.objects.get())
        lines = {ln.label: (ln.amount, ln.detail) for ln in res.breakdown.lines}
        self.assertEqual(lines["Packaging"], (D("-0.30"), "Mailer (chosen for this order)"))
        self.assertEqual(lines["Shipping label"][0], D("-4.00"))
        self.assertEqual((res.package_how, res.auto_package), ("chosen", self.box))

    def test_unlinked_item_is_flagged(self):
        self.product.listing_id = None
        self.product.save()
        res = analysis.Analyzer().order(Receipt.objects.get())
        self.assertIsNone(res.items[0].variant)
        self.assertIn("item not linked", res.flags)


class ViewTests(AnalysisTests):
    def test_pages_render(self):
        r = Receipt.objects.get()
        for url in [reverse("orders"), reverse("orders") + "?month=2025-11", reverse("order", args=[r.pk]),
                    reverse("etsy")]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_link_from_order_page(self):
        self.client.post(reverse("link_item"), {"listing_id": "555", "match": "Size: 9 figs",
                                                "variant": str(self.small.pk), "next": "/orders/"})
        self.assertEqual(ItemLink.objects.get().variant, self.small)

    def test_keys_connect_and_callback(self):
        self.client.post(reverse("etsy_keys"), {"keystring": "key123", "shared_secret": "secret456"})
        resp = self.client.post(reverse("etsy_connect"))
        self.assertTrue(resp["Location"].startswith(etsy.AUTHORIZE_URL))
        state = parse_qs(urlparse(resp["Location"]).query)["state"][0]
        fake = FakeEtsy()
        with mock.patch("orders.views.Client", lambda conn: etsy.Client(conn, transport=fake, sleep=lambda s: None)):
            self.client.get(reverse("etsy_callback"), {"code": "abc", "state": state})
        conn = EtsyConnection.load()
        self.assertTrue(conn.connected)
        self.assertTrue(conn.sync_requested)
        self.assertEqual(conn.shop_name, "3DMountables")

    def test_keys_never_exported(self):
        from costing import portability
        connected()
        blob = json.dumps(portability.snapshot())
        self.assertNotIn("secret456", blob)
        self.assertNotIn("refresh-1", blob)


class ShippingAndWindowTests(AnalysisTests):
    def test_free_shipping_label_is_a_product_cost(self):
        Receipt.objects.filter(pk=RECEIPT["receipt_id"]).update(shipping=D("0"))
        res = analysis.Analyzer().order(Receipt.objects.get())
        lines = {ln.label: ln for ln in res.breakdown.lines}
        self.assertTrue(res.free_shipping)
        self.assertEqual((lines["Shipping label"].amount, lines["Shipping label"].group), (D("-4.00"), ""))
        self.assertEqual(res.shipping_net, D("0"))
        self.assertEqual(res.product_profit, res.profit)                    # all of it hits the margin
        page = self.client.get(reverse("orders") + "?period=all")
        self.assertContains(page, "free shipping")

    def test_etsy_bought_label_is_tied_by_ship_time_and_counts_as_actual(self):
        ship_time = RECEIPT["created_timestamp"] + 3600
        sync.save_receipt(dict(RECEIPT, shipments=[{"tracking_code": "9400111", "shipment_notification_timestamp": ship_time}]))
        for entry_id, typ, amount, ts in ((50, "shipping_labels", -512, ship_time - 20), (51, "shipping_label_insurance", -270, ship_time + 900)):
            sync.save_ledger({"entry_id": entry_id, "ledger_id": 9, "amount": amount, "currency": "USD", "description": typ,
                              "ledger_type": typ, "reference_type": "shipping_label", "reference_id": 777,
                              "created_timestamp": ts})
        self.assertEqual(sync.link_etsy_labels(), 2)
        res = analysis.Analyzer().order(Receipt.objects.get())
        lines = {ln.label: (ln.amount, ln.detail) for ln in res.breakdown.lines}
        self.assertEqual(lines["Shipping label"], (D("-7.82"), "actual, bought on Etsy"))   # label + insurance
        self.assertFalse(res.label_estimated)
        self.assertNotIn("unknown ledger type", res.flags)

    def test_share_and_save_and_transfers_are_classified(self):
        from . import ledger
        self.assertEqual(ledger.classify("SELLER_DRIVEN_TRAFFIC_CREDIT")[:2], (ledger.ORDER_FEE, "Share & Save credit"))
        self.assertEqual(ledger.classify("sdt_credit_reversal")[0], ledger.ORDER_FEE)
        self.assertEqual(ledger.classify("RECOUP")[0], ledger.NOT_A_FEE)
        self.assertEqual(ledger.classify("billing_payment")[0], ledger.NOT_A_FEE)
        self.assertEqual(ledger.classify("shipping_labels")[0], ledger.LABEL)

    def test_etsy_ads_and_monthly_summary(self):
        created = Receipt.objects.get().created
        sync.save_ledger({"entry_id": 60, "ledger_id": 9, "amount": -150, "currency": "USD", "description": "Etsy Ads",
                          "ledger_type": "prolist", "reference_type": "prolist", "reference_id": 1,
                          "created_timestamp": int(created.timestamp()) + 60})
        rc = Receipt.objects.get()
        month = timezone.localtime(rc.created).strftime("%Y-%m")
        res = analysis.Analyzer().orders(analysis.receipts_qs())
        rows = analysis.monthly(res, analysis.overhead())
        row = next(r for r in rows if r["month"] == month)
        self.assertEqual((row["orders"], row["etsy_ads"], row["discount"], row["items_gross"]), (1, D("-1.50"), D("4.00"), D("16.00")))
        self.assertEqual(row["profit_after_overhead"], row["profit"] - D("1.50"))
        page = self.client.get(reverse("orders") + "?period=all")
        self.assertEqual(page.context["totals"]["etsy_ads"], D("-1.50"))
        self.assertContains(page, "Etsy Ads")

    def test_windows_match_etsy(self):
        from datetime import date
        from . import periods
        today = date(2026, 12, 1)
        r = lambda p, **kw: periods.date_range(p, today=today, **kw)
        self.assertEqual(r("today"), (today, today))
        self.assertEqual(r("yesterday"), (date(2026, 11, 30), date(2026, 11, 30)))
        self.assertEqual(r("last7"), (date(2026, 11, 25), today))
        self.assertEqual(r("last30"), (date(2026, 11, 2), today))
        self.assertEqual(r("this_month"), (date(2026, 12, 1), today))
        self.assertEqual(r("this_year"), (date(2026, 1, 1), today))
        self.assertEqual(r("last_year"), (date(2025, 1, 1), date(2025, 12, 31)))
        self.assertEqual(r("all"), (None, None))
        created = timezone.localtime(Receipt.objects.get().created).date()
        for q, count in ((f"?period=custom&start={created}&end={created}", 1), ("?period=custom&start=2099-01-01", 0),
                         ("?period=last_n&n=1", 1), (f"?month={created:%Y-%m}", 1), ("?period=today", 0), ("?period=bogus", 0)):
            page = self.client.get(reverse("orders") + q)
            self.assertEqual(page.context["totals"]["count"], count, q)
        self.assertEqual(self.client.get(reverse("orders")).context["period"], "last30")


class FilamentAndPriceTests(AnalysisTests):
    """Filament is switched on per test (use_filament), so the inherited AnalysisTests keep their numbers."""
    def use_filament(self):
        from costing.models import ColorFilament
        self.pla = Supply.objects.get(name="PLA")                                    # $0.02/g
        silk = Supply.objects.create(name="Silk", category="filament", unit="g")
        Purchase.objects.create(supply=silk, quantity=D("1000"), total_paid=D("50"))  # $0.05/g
        ColorFilament.objects.create(color="Black", supply=self.pla)
        ColorFilament.objects.create(color="Gold", supply=silk)
        Variant.objects.filter(pk=self.big.pk).update(filament_g=D("25"))

    def lines(self):
        res = analysis.Analyzer().order(Receipt.objects.get())
        return res, {ln.label: (ln.amount, ln.detail) for ln in res.breakdown.lines}

    def test_filament_is_costed_by_the_colour_ordered(self):
        self.use_filament()
        res, lines = self.lines()                                               # bought in Black
        self.assertEqual(res.items[0].color, "Black")
        self.assertEqual(lines["Cost: Minifig · 9 figs"][0], D("-3.00"))       # 2 × (1.00 recipe + 25 g × 0.02)
        self.assertIn("Black filament", lines["Cost: Minifig · 9 figs"][1])
        gold = [dict(v, formatted_value="Gold") if v["formatted_name"] == "Primary color" else v
                for v in RECEIPT["transactions"][0]["variations"]]
        sync.save_receipt(dict(RECEIPT, transactions=[dict(RECEIPT["transactions"][0], variations=gold)]))
        res, lines = self.lines()
        self.assertEqual(lines["Cost: Minifig · 9 figs"][0], D("-4.50"))       # 2 × (1.00 + 25 g × 0.05 silk)

    def test_plate_colour_isnt_the_filament_colour_and_unmapped_colours_are_flagged(self):
        self.use_filament()
        from types import SimpleNamespace
        item = SimpleNamespace(variations=[{"formatted_name": "Plate Insert Color", "formatted_value": "White"},
                                           {"formatted_name": "Color", "formatted_value": "Orange"}])
        self.assertEqual(analysis.item_color(item), "Orange")
        from costing import engine
        r = engine.Context().evaluate(self.product, Variant.objects.get(pk=self.big.pk), "Orange")   # no rule, no "*"
        self.assertIn("supply price missing", r.flags)
        opts = engine.Context().filament_options(Variant.objects.get(pk=self.big.pk))
        self.assertEqual([(o["color"], o["cost"]) for o in opts], [("Black", D("0.50")), ("Gold", D("1.25"))])

    def test_prices_follow_the_etsy_listing(self):
        fake = FakeEtsy()
        run = sync.run(client(connected(), fake))
        self.assertTrue(run.ok, run.message)
        self.assertIn("1 price(s) set from Etsy", run.message)                 # 3 figs was already $7
        big, small = Variant.objects.get(pk=self.big.pk), Variant.objects.get(pk=self.small.pk)
        self.assertEqual((big.price, small.price), (D("15.00"), D("7.00")))
        self.assertTrue(big.price_synced and small.price_synced)
        fake2 = FakeEtsy()
        sync.run(client(EtsyConnection.load(), fake2))                          # listing unchanged: no new fetch
        self.assertFalse([u for _m, u, _h, _f in fake2.calls if "/inventory" in u])

    def test_pages_take_grams_and_colour_rules(self):
        self.use_filament()
        from costing.models import ColorFilament
        page = self.client.get(reverse("product", args=[self.product.pk]) + f"?v={self.big.pk}")
        self.assertContains(page, "Filament (25 g) by colour")
        self.client.post(reverse("product_variants", args=[self.product.pk]), {
            f"var-{self.small.pk}-name": "3 figs", f"var-{self.small.pk}-price": "7", f"var-{self.small.pk}-filament": "12.5",
            f"var-{self.small.pk}-upp": "1", f"var-{self.big.pk}-name": "9 figs", f"var-{self.big.pk}-price": "12",
            f"var-{self.big.pk}-filament": "26.26", f"var-{self.big.pk}-upp": "1"})
        self.assertEqual(Variant.objects.get(pk=self.big.pk).filament_g, D("26.26"))
        self.client.post(reverse("color_filament_save"), {"color": "*", "supply": str(self.pla.pk)})
        self.client.post(reverse("color_filament_save"), {"color": "black", "supply": str(self.pla.pk)})  # same rule, any case
        self.assertEqual(ColorFilament.objects.count(), 3)
        self.assertContains(self.client.get(reverse("supplies")), "every other colour")


class PhotoAndPackageViewTests(AnalysisTests):
    def test_listing_photos_show_on_products_orders_and_unlinked(self):
        sync.save_listing(LISTING)
        thumb, full = "https://i.etsystatic.com/a_170.jpg", "https://i.etsystatic.com/a_570.jpg"
        r = Receipt.objects.get()
        self.assertContains(self.client.get(reverse("products")), thumb)
        self.assertContains(self.client.get(reverse("product", args=[self.product.pk])), full)
        self.assertContains(self.client.get(reverse("orders") + "?period=all"), thumb)
        self.assertContains(self.client.get(reverse("order", args=[r.pk])), thumb)
        self.product.listing_id = None                                         # now unlinked: shows on the Etsy page
        self.product.save()
        self.assertContains(self.client.get(reverse("etsy")), thumb)

    def test_pick_a_package_on_the_order_page_and_go_back_to_automatic(self):
        r = Receipt.objects.get()
        other = Package.objects.create(name="Padded box", size=3)
        self.client.post(reverse("order_package", args=[r.pk]), {"package": str(other.pk)})
        self.assertEqual(OrderPackage.objects.get(receipt_id=r.pk).package, other)
        page = self.client.get(reverse("order", args=[r.pk]))
        self.assertContains(page, "You picked this package")
        self.assertContains(page, "Automatic (Mailer)")
        self.client.post(reverse("order_package", args=[r.pk]), {"package": ""})
        self.assertFalse(OrderPackage.objects.exists())
        resp = self.client.post(reverse("order_package", args=[r.pk]), {"package": "99999"})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(OrderPackage.objects.exists())

    def test_order_package_and_size_survive_export_and_import(self):
        import io
        from costing import portability
        mailer = Package.objects.get(name="Mailer")
        Package.objects.filter(pk=mailer.pk).update(size=3)
        OrderPackage.objects.create(receipt_id=Receipt.objects.get().pk, package=mailer, note="two in one mailer")
        blob = portability.build_zip()
        OrderPackage.objects.all().delete()
        portability.import_zip(io.BytesIO(blob))
        choice = OrderPackage.objects.get()
        self.assertEqual((choice.package.name, choice.package.size, choice.note), ("Mailer", 3, "two in one mailer"))


PS_HEADER = "Created Date,Recipient,Email,Tracking Number,Cost,Status,Batch,Label Size,Saved Package,Ship From,Tracking Status,Source"
PS_ROWS = [
    # on Etsy's record of the order: matched by tracking number
    '11/24/25 3:08 PM EST,Pat Buyer,pat@example.com,9400 1000 0000 0000 0000 01,5.52,Purchased,Pat Buyer,4x6,Bubble Mailer 4 Oz.,Home,Delivered,Etsy',
    # no tracking on Etsy, same recipient two days later: matched by name and date; refunded, so not counted
    '11/26/25 9:00 AM EST,PAT  buyer,pat@example.com,LM123456789US,14.99,Refunded,Pat Buyer,4x6,"6"" Cube 1 Lb (Modified)",Home,Delivered,Etsy',
    # someone else, long before: no order here
    '1/2/25 11:16 PM EST,Sam Other,sam@example.com,9400100000000000000009,4.80,Purchased,Sam Other,4x6,Small Box 8oz,Home,Delivered,',
    # no tracking number: skipped
    '1/3/25 10:00 AM EST,Sam Other,sam@example.com,,4.80,Purchased,Sam Other,4x6,Small Box 8oz,Home,Delivered,',
]
PS_CSV = ("\n".join([PS_HEADER] + PS_ROWS) + "\n").encode()


class PirateShipTests(AnalysisTests):
    def setUp(self):
        super().setUp()
        sync.save_receipt(dict(RECEIPT, shipments=[{"carrier_name": "USPS", "tracking_code": "9400100000000000000001"}]))
        Package.objects.filter(name="Mailer").update(pirate_ship_names="Bubble Mailer 4 Oz.\n8.5 x 11 Bubble Mailer 4 oz.")

    def test_import_matches_by_tracking_then_name_and_date(self):
        rep = pirateship.import_file(PS_CSV, "shipments.csv")
        self.assertEqual((rep["rows"], rep["new"], rep["skipped_no_tracking"]), (4, 3, 1))
        self.assertEqual((rep["matched_by_tracking"], rep["matched_by_name_and_date"], rep["unmatched"], rep["refunded"]),
                         (1, 1, 1, 1))
        a = Shipment.objects.get(tracking="9400100000000000000001")
        self.assertEqual((a.receipt_id, a.match, a.cost, a.saved_package), (RECEIPT["receipt_id"], "tracking", D("5.52"),
                                                                             "Bubble Mailer 4 Oz."))
        self.assertEqual(Shipment.objects.get(tracking="LM123456789US").match, "name+date")
        mailer = next(g for g in rep["saved_packages"] if g["saved_package"] == "Bubble Mailer 4 Oz.")
        self.assertEqual((mailer["package"], mailer["median_cost"]), ("Mailer", "5.52"))
        again = pirateship.import_file(PS_CSV, "shipments.csv")             # re-import: updated, not doubled
        self.assertEqual((again["new"], again["updated"], Shipment.objects.count()), (0, 3, 3))

    def test_names_emails_and_addresses_are_not_kept(self):
        from costing import portability
        pirateship.import_file(PS_CSV, "shipments.csv")
        stored = json.dumps(list(Shipment.objects.values()), default=str) + json.dumps(portability.snapshot(), default=str)
        for secret in ("Pat", "pat@example.com", "Sam Other", "Home"):
            self.assertNotIn(secret, stored)
        self.assertEqual(Shipment.objects.get(tracking="LM123456789US").name_key, pirateship.name_key("Pat Buyer"))

    def test_actual_label_cost_and_package_from_the_label(self):
        Product.objects.filter(pk=self.product.pk).update(package=None)     # the item has no package of its own
        pirateship.import_file(PS_CSV, "shipments.csv")
        res = analysis.Analyzer().order(Receipt.objects.get())
        lines = {ln.label: (ln.amount, ln.detail) for ln in res.breakdown.lines}
        self.assertEqual(lines["Shipping label"], (D("-5.52"), "actual, Pirate Ship"))   # the refund isn't counted
        self.assertFalse(res.label_estimated)
        self.assertEqual(lines["Packaging"], (D("-0.30"), "Mailer (from the Pirate Ship label)"))
        self.assertEqual((res.package_how, len(res.labels)), ("pirate_ship", 2))
        self.assertNotIn("no package", res.flags)
        box = Package.objects.create(name="Box")                           # the owner's pick still wins
        OrderPackage.objects.create(receipt_id=RECEIPT["receipt_id"], package=box)
        self.assertEqual(analysis.Analyzer().order(Receipt.objects.get()).package_how, "chosen")

    def test_xlsx_export_and_bad_files(self):
        from openpyxl import Workbook
        import csv as csvmod, io
        wb = Workbook()
        for n, row in enumerate(csvmod.reader(io.StringIO(PS_CSV.decode()))):
            wb.active.append([float(v) if n and i == 4 and v else v for i, v in enumerate(row)])   # costs as numbers
        buf = io.BytesIO()
        wb.save(buf)
        rep = pirateship.import_file(buf.getvalue(), "Pirate Ship shipments.xlsx")
        self.assertEqual((rep["new"], rep["matched_by_tracking"]), (3, 1))
        with self.assertRaises(pirateship.PirateShipError):
            pirateship.import_file(b"Date,Type,Description,Total,Balance\n1/1/25,Label,x,-4.33,0\n", "transactions.csv")
        self.assertEqual(Package.ps_key('  6" Cube 8oz  (Modified) '), '6" cube 8oz')

    def test_labels_for_orders_pulled_later_match_on_the_next_sync(self):
        Receipt.objects.all().delete()
        pirateship.import_file(PS_CSV, "shipments.csv")
        self.assertEqual(Shipment.objects.exclude(receipt_id=None).count(), 0)
        fake = FakeEtsy(receipts=[dict(RECEIPT, shipments=[{"tracking_code": "9400100000000000000001"}])])
        self.assertTrue(sync.run(client(connected(), fake)).ok)
        self.assertEqual(Shipment.objects.get(tracking="9400100000000000000001").match, "tracking")

    def test_upload_page_and_order_page(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.assertEqual(self.client.get(reverse("pirate_ship")).status_code, 200)
        resp = self.client.post(reverse("pirate_ship"), {"export": SimpleUploadedFile("s.csv", PS_CSV, "text/csv")})
        self.assertEqual(resp.status_code, 302)
        page = self.client.get(reverse("pirate_ship"))
        self.assertContains(page, "Bubble Mailer 4 Oz.")
        self.assertContains(page, "9400100000000000000009")                # the unmatched one is listed
        self.assertNotContains(page, "Sam Other")
        self.assertContains(self.client.get(reverse("order", args=[RECEIPT["receipt_id"]])), "9400100000000000000001")
        bad = self.client.post(reverse("pirate_ship"), {"export": SimpleUploadedFile("t.csv", b"a,b\n1,2\n")}, follow=True)
        self.assertContains(bad, "shipment export")


class SalesTests(AnalysisTests):
    """Sales by product: each line's share of its order, and pace from the day an item went on sale."""
    def setUp(self):
        super().setUp()
        self.belt = Product.objects.create(name="Belt rack", listing_id=777)
        Variant.objects.create(product=self.belt, name="Standard", price=D("6"))

    def all_rows(self, first=None, last=None):
        from . import sales
        return {g.name: g for g in sales.by_product(analysis.Analyzer().orders(analysis.receipts_qs()), first, last)}

    def test_one_row_per_product_with_its_sales(self):
        rows = self.all_rows()
        mini = rows["Minifig"]
        self.assertEqual((mini.orders, mini.units, mini.revenue, mini.profit), (1, 2, D("12.00"), D("7.00")))
        self.assertEqual(mini.share, 1)
        self.assertEqual(rows["Belt rack"].orders, 0)            # listed though it hasn't sold
        sold = timezone.localtime(Receipt.objects.get().created).date()
        self.assertEqual(mini.since, sold)                        # no listing date yet: its first sale
        self.assertEqual(mini.days, (timezone.localdate() - sold).days + 1)
        self.assertEqual(mini.pace, D(30) / mini.days)
        self.assertEqual(mini.rank, 1)

    def test_a_two_item_order_is_split_by_price(self):
        two = dict(RECEIPT, receipt_id=3500000002, total_price=m(1800), discount_amt=m(0), subtotal=m(1800),
                   transactions=[dict(RECEIPT["transactions"][0], transaction_id=9101, quantity=1, price=m(1200)),
                                 {"transaction_id": 9102, "listing_id": 777, "title": "Belt rack", "quantity": 1,
                                  "price": m(600), "shipping_cost": m(0), "sku": "", "variations": []},
                                 {"transaction_id": 9103, "listing_id": 999, "title": "Custom thing", "quantity": 1,
                                  "price": m(0), "shipping_cost": m(0), "sku": "", "variations": []}])
        sync.save_receipt(two)
        res = analysis.Analyzer().order(Receipt.objects.get(pk=3500000002))
        rows = self.all_rows()
        self.assertEqual(rows["Belt rack"].revenue, D("6.00"))
        self.assertEqual(rows["Minifig"].revenue, D("24.00"))    # 12 from each order
        self.assertEqual(round(rows["Belt rack"].profit, 6), round(res.product_profit / 3, 6))
        self.assertIn("Custom thing", rows)                       # unlinked lines still show up
        self.assertIsNone(rows["Custom thing"].product)

    def test_pace_counts_from_the_listing_date(self):
        from datetime import date
        sold = timezone.localtime(Receipt.objects.get().created).date()
        listed = sold - timedelta(days=9)
        sync.save_listing(dict(LISTING, original_creation_timestamp=int(
            timezone.make_aware(timezone.datetime.combine(listed, timezone.datetime.min.time())).timestamp()) + 3600))
        self.assertEqual(timezone.localtime(Listing.objects.get(pk=555).created).date(), listed)
        first = date(sold.year - 1, 1, 1)
        mini = self.all_rows(first, sold)["Minifig"]
        self.assertEqual((mini.since, mini.days, mini.partial), (listed, 10, True))
        self.assertEqual(mini.pace, D(3))                         # 1 order in 10 days on sale
        full = self.all_rows(listed + timedelta(days=5), sold)["Minifig"]
        self.assertEqual((full.days, full.partial), (5, False))

    def test_product_detail_by_size_colour_and_month(self):
        from . import sales
        every = analysis.Analyzer().orders(analysis.receipts_qs())
        d = sales.product_detail(self.product, every, {r.receipt.pk for r in every}, None, None)
        self.assertEqual([(g.name, g.units) for g in d["by_size"]], [("9 figs", 2)])
        self.assertEqual([(g.name, g.orders) for g in d["by_color"]], [("Black", 1)])
        self.assertEqual(d["history"][-1].orders, 1)              # newest month first; its first month last
        self.assertEqual(d["history"][-1].share, 1)
        self.assertEqual((d["rank"], d["ranked"]), (1, 1))

    def test_pages_render_with_windows_and_sorts(self):
        for url in [reverse("products"), reverse("products") + "?period=all&sort=pace",
                    reverse("products") + "?period=last_n&n=5&sort=name&show=all",
                    reverse("product", args=[self.product.pk]) + "?period=all",
                    reverse("product", args=[self.belt.pk]) + "?period=last_year"]:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
        self.assertContains(self.client.get(reverse("products") + "?period=all"), "2 sizes")


class PackingSlipTests(AnalysisTests):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("orders.packing.thumbnail", return_value=None)     # never fetch listing photos
        patcher.start()
        self.addCleanup(patcher.stop)

    SLIP_FIELDS = {"formatted_address": "Pat Buyer\n1 Main St\nALBANY, NY 12207-1234\nUnited States",
                   "payment_method": "cc", "buyer_email": "pat@example.com", "message_from_buyer": "Black plate please",
                   "total_vat_cost": m(0)}

    def save(self, **extra):
        tx = dict(RECEIPT["transactions"][0], shipping_method="USPS First-Class Mail",
                  expected_ship_date=1764600000, **extra.pop("tx", {}))
        sync.save_receipt(dict(RECEIPT, **self.SLIP_FIELDS, transactions=[tx], **extra))
        return Receipt.objects.get(pk=RECEIPT["receipt_id"])

    def test_every_etsy_field_is_on_the_slip(self):
        from . import packing
        sl = packing.build(self.save(), shop_name="3DMountables")
        self.assertEqual(sl.ship_to, ["Pat Buyer", "1 Main St", "ALBANY, NY 12207-1234", "United States"])
        self.assertEqual((sl.shop_url, sl.shipping_method, sl.payment, sl.buyer),
                         ("3dmountables.etsy.com", "USPS First-Class Mail", "Paid via Etsy Payments", ["pat@example.com"]))
        self.assertEqual(sl.ship_by, packing.local_date(1764600000))
        self.assertEqual(sl.order_date, timezone.localtime(Receipt.objects.get().created).date())
        self.assertEqual([(i.title, i.options, i.quantity, i.price) for i in sl.items],
                         [("Minifigure Wall Display", ["Size: 9 figs", "Primary color: Black"], 2, D("8.00"))])
        self.assertEqual([(t, v) for t, v, _ in sl.totals],
                         [("Item total", D("16.00")), ("Shop discount", D("-4.00")), ("Subtotal", D("12.00")),
                          ("Tax", D("1.00")), ("Shipping total", D("3.99")), ("Order total", D("16.99"))])
        self.assertEqual(sl.notes, [("Note from buyer", "Black plate please")])
        self.assertTrue(sl.show_prices)

    def test_free_shipping_shows_the_discount_like_etsy(self):
        from . import packing
        rc = self.save(total_shipping_cost=m(0), grandtotal=m(1300), tx={"shipping_cost": m(847)})
        totals = {t: v for t, v, _ in packing.build(rc, shop_name="x").totals}
        self.assertEqual((totals["Shipping total"], totals["Shipping discount"], totals["Order total"]),
                         (D("8.47"), D("-8.47"), D("13.00")))
        # what Etsy's API actually sends for a free-shipping order: $0 everywhere
        rc = self.save(total_shipping_cost=m(0), grandtotal=m(1300))
        totals = {t: v for t, v, _ in packing.build(rc, shop_name="x").totals}
        self.assertEqual(totals["Shipping total"], D("0.00"))
        self.assertNotIn("Shipping discount", totals)

    def test_gift_orders_hide_prices_and_print_the_message(self):
        from costing.models import ShopSettings
        from . import packing
        rc = self.save(is_gift=True, gift_message="Happy birthday!")
        sl = packing.build(rc, shop_name="x")
        self.assertFalse(sl.show_prices)
        self.assertIn(("Gift message", "Happy birthday!"), sl.notes)
        ShopSettings.objects.update(slip_gift_prices=True)
        self.assertTrue(packing.build(rc, shop_name="x").show_prices)

    def test_pdf_is_4x6_and_long_orders_continue(self):
        import io
        from PIL import Image
        from . import packing
        sl = packing.build(self.save(), shop_name="3DMountables")
        img = io.BytesIO()
        Image.new("RGB", (400, 100), "black").save(img, "PNG")
        img.seek(0)
        logo = packing.logo_png(img)
        one = packing.render([sl], logo)
        self.assertTrue(one.startswith(b"%PDF"))
        self.assertTrue(b"/MediaBox [0 0 288 432]" in one, "slip should be 4 x 6 in (288 x 432 pt)")
        sl.items = sl.items * 12
        sl.items[0] = packing.SlipItem("Emoji \U0001F381 and – dash ®", ["Personalization: Sam"], 1, D("5"), None)
        pages = packing.render([sl, sl]).count(b"/Type /Page\n")
        self.assertGreater(pages, 3, f"{pages} labels")
        with self.assertRaises(packing.SlipError):
            packing.render([])
        with self.assertRaises(packing.SlipError):
            packing.logo_png(io.BytesIO(b"not an image"))

    def test_labels_fit_their_content_between_the_shortest_and_longest(self):
        from . import packing
        sl = packing.build(self.save(), shop_name="3DMountables")

        def heights(*args):
            pdf, hs = packing.layout(*args)
            self.assertEqual(pdf.pages_count, len(hs))
            self.assertEqual([p.dimensions()[1] for p in pdf.pages.values()], hs)   # each label is its height
            return hs
        short = heights([sl], "", 3, 6)
        self.assertEqual(len(short), 1)
        self.assertTrue(216 <= short[0] < 432, short)                  # cut to its content
        self.assertEqual(heights([sl], "", 4, 6), [max(288.0, short[0])])
        self.assertEqual(heights([sl], "", 6, 6), [432.0])             # fixed 4 x 6 labels
        sl.items = sl.items * 14
        long = heights([sl, sl], "", 3, 6)
        self.assertGreater(len(long), 3)
        self.assertTrue(all(216 <= h <= 432 for h in long), long)
        self.assertEqual(packing.lengths(1, 99), (144.0, 864.0))         # 2 in shortest, 12 in longest

    def test_short_slips_grow_to_fill_a_fixed_label(self):
        from . import packing
        sl = packing.build(self.save(), shop_name="3DMountables")
        pdf, hs = packing.layout([sl], "", 6, 6)
        self.assertEqual((pdf.pages_count, hs), (1, [432.0]))
        self.assertGreater(sl.scale, 1.05)                               # drawn bigger, still one label
        self.assertLessEqual(sl.scale, packing.MAX_SCALE)
        self.assertLessEqual(pdf.ends[0] + packing.M, 432.0)
        self.assertEqual([p.dimensions() for p in pdf.pages.values()], [(288.0, 432.0)])

    def test_two_items_squeeze_onto_one_label_and_more_spread_out_big(self):
        from . import packing
        rc = self.save()
        for n in range(1, 30):                       # the fewest options that make two items too long at normal size
            tall = packing.SlipItem("Minifigure Wall Display", [f"Option {i}: value" for i in range(n)], 2, D("8"), 555)
            two = packing.build(rc, shop_name="3DMountables")
            two.items = [tall, tall]
            pdf, hs = packing.layout([two], "", 6, 6)
            if two.scale < 1.0:
                break
        self.assertTrue(packing.MIN_SCALE <= two.scale < 1.0, two.scale)
        self.assertEqual((pdf.pages_count, hs), (1, [432.0]))            # squeezed onto one label
        three = packing.build(rc, shop_name="3DMountables")
        three.items = [tall, tall, tall]                                 # three different items: never squeezed
        pdf, hs = packing.layout([three], "", 6, 6)
        self.assertGreater(three.scale, 1.0)                             # spread out big ...
        labels = pdf.pages_count
        self.assertGreater(labels, 1)
        self.assertEqual(set(hs), {432.0})
        three.scale = 1.0                                                # ... on no more labels than at normal size
        self.assertEqual(packing.draw_all([three], None, 432.0, None).pages_count, labels)

    def test_slip_pages_and_the_unshipped_batch(self):
        rc = self.save()
        r = self.client.get(reverse("packing_slip", args=[rc.pk]))
        self.assertEqual((r.status_code, r["Content-Type"], r["Cache-Control"]), (200, "application/pdf", "no-store"))
        self.assertEqual(self.client.get(reverse("packing_slips")).status_code, 302)      # shipped already
        Receipt.objects.filter(pk=rc.pk).update(is_shipped=False)
        r = self.client.get(reverse("packing_slips"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertEqual(self.client.get(reverse("packing_slips") + f"?ids={rc.pk}").status_code, 200)
        self.assertEqual(self.client.get(reverse("packing_slips") + f"?id={rc.pk}&id={rc.pk}").status_code, 200)
        self.assertEqual(self.client.get(reverse("packing_slips") + "?id=").status_code, 302)   # nothing ticked
        page = self.client.get(reverse("orders") + "?period=all")
        self.assertContains(page, "1 to ship")
        self.assertContains(page, f'name="id" value="{rc.pk}" data-unshipped')
        Receipt.objects.filter(pk=rc.pk).update(status="Canceled")
        self.assertEqual(self.client.get(reverse("packing_slips")).status_code, 302)

    def test_settings_page_saves_slip_fields_and_logo(self):
        import io
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        from costing.models import ShopSettings
        buf = io.BytesIO()
        Image.new("RGBA", (300, 80), (0, 0, 0, 255)).save(buf, "PNG")
        form = {f: str(getattr(ShopSettings.load(), f)) for f in
                ["transaction_pct", "processing_pct", "processing_fixed", "listing_fee", "offsite_ads_pct",
                 "offsite_ads_cap", "share_save_pct", "sales_tax_pct"]}
        form.update(slip_from="Shop\n1 Road", slip_coupon_title="15% OFF", slip_coupon_text="Code COMEBACK",
                    slip_min_inches="4", slip_max_inches="6",
                    slip_photos="on", slip_logo=SimpleUploadedFile("logo.png", buf.getvalue(), "image/png"))
        r = self.client.post(reverse("settings"), form)
        self.assertEqual(r.status_code, 302, r.context and r.context["form"].errors)
        s = ShopSettings.load()
        self.assertEqual((s.slip_from, s.slip_coupon_title, s.slip_photos, s.slip_gift_prices),
                         ("Shop\n1 Road", "15% OFF", True, False))
        self.assertTrue(s.slip_logo)
        self.assertContains(self.client.get(reverse("settings")), "data:image/png;base64,")


class LoopTests(TempData):
    def test_tick_runs_requested_sync_and_nightly_export(self):
        connected(sync_requested=True)
        cmd = etsy_sync_cmd.Command()
        with mock.patch.object(sync, "run", return_value=SyncRun(ok=True, started=timezone.now())) as fake_run, \
                mock.patch.object(etsy_sync_cmd.timezone, "localtime",
                                  side_effect=lambda v=None: timezone.now().replace(hour=4)):
            cmd.tick()
        fake_run.assert_called_once()
        self.assertFalse(EtsyConnection.load().sync_requested)
        import os
        self.assertTrue(any(n.startswith("nightly_") for n in os.listdir(self.tmp)))
