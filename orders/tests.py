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

from . import analysis, etsy, sync
from .management.commands import etsy_sync as etsy_sync_cmd
from .models import EtsyConnection, ItemLink, LedgerEntry, Payment, Receipt, ReceiptItem, SyncRun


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
           "url": "https://www.etsy.com/listing/555", "price": m(1200)}


class FakeEtsy:
    """Callable transport. Records every request; `token_status` can make refreshes fail."""

    def __init__(self, receipts=None, payment_404=()):
        self.calls = []
        self.token_status = 200
        self.receipts = receipts or [RECEIPT]
        self.payment_404 = set(payment_404)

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
        if path == "/shops/42/listings":
            return ok({"count": 1, "results": [LISTING]})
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
        self.assertEqual(res.revenue, D("15.99"))
        self.assertEqual(res.flags, [])

    def test_owner_link_beats_auto_and_estimates_without_ledger(self):
        ItemLink.objects.create(listing_id=555, match="Size: 9 figs", variant=self.small)
        LedgerEntry.objects.all().delete()
        res = analysis.Analyzer().order(Receipt.objects.get())
        self.assertEqual((res.items[0].variant, res.items[0].how), (self.small, "linked"))
        lines = {ln.label: ln.amount for ln in res.breakdown.lines}
        self.assertEqual(lines["Etsy transaction fee"], D("-1.04"))            # 6.5% of 15.99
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
        page = self.client.get(reverse("orders"))
        self.assertEqual(page.context["totals"]["count"], 0)
        self.assertEqual(page.context["totals"]["canceled"], 1)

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
