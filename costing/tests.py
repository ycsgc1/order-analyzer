import io
import shutil
import tempfile
import zipfile
from decimal import Decimal as D

from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from . import calc, engine, portability
from .models import (KitLine, Package, PackageLine, Product, Purchase, RecipeCell, RecipeRow, ShopSettings, Supply,
                     Variant)


class CalcTests(TestCase):
    rates = calc.Rates()

    def cost(self, amount):
        return calc.unit_cost([calc.Material("Thing", "each", D("1"), D(amount))], self.rates)

    def test_sale_price(self):
        self.assertEqual(calc.sale_price(D("7"), D("25")), D("5.25"))
        self.assertEqual(calc.sale_price(D("9.99"), D("0")), D("9.99"))

    def test_item_profit_default_fees(self):
        b = calc.item_profit(D("10"), self.cost("2"), self.rates)
        # 10 − 2 − 0.65 transaction − 0.30 processing − 0.20 listing
        self.assertEqual(b.profit, D("6.85"))
        self.assertEqual(b.revenue, D("10"))

    def test_one_item_order(self):
        kit = calc.materials_breakdown([calc.Material("Level", "each", D("1"), D("0.50"))])
        pkg = calc.materials_breakdown([calc.Material("Mailer", "each", D("1"), D("0.30"))])
        b = calc.order_profit(D("10"), D("4"), self.cost("2"), kit, pkg, "Mailer", D("4.50"), self.rates)
        # 14 − 2 − 0.50 − 0.30 − 4.50 − 0.91 transaction − (0.42 + 0.25) processing − 0.20 listing
        self.assertEqual(b.profit, D("4.92"))
        self.assertTrue(b.complete)
        # Shipping kept apart: 4 charged − 4.50 label; Etsy's fee on shipping is a product cost
        self.assertEqual((b.shipping_net, b.product_profit, b.revenue), (D("-0.50"), D("5.42"), D("10")))
        self.assertEqual(b.margin, D("0.542"))
        # Free shipping: the label comes out of the product margin
        free = calc.order_profit(D("10"), D("0"), self.cost("2"), kit, pkg, "Mailer", D("4.50"), self.rates)
        self.assertEqual((free.shipping_net, free.product_profit), (D("0"), free.profit))

    def test_offsite_ads_cap_and_share_save(self):
        r = calc.Rates(offsite_ads_on=True, offsite_ads_cap=D("1"), share_save_on=True)
        b = calc.item_profit(D("10"), self.cost("2"), r)
        labels = {ln.label: ln.amount for ln in b.lines}
        self.assertEqual(labels["Offsite Ads fee"], D("-1.00"))      # 15% = 1.50, capped at 1
        self.assertEqual(labels["Share & Save credit"], D("0.40"))

    def test_sales_tax_raises_processing(self):
        r = calc.Rates(sales_tax_pct=D("10"))
        b = calc.item_profit(D("10"), self.cost("0"), r)
        self.assertEqual({ln.label: ln.amount for ln in b.lines}["Payment processing"], D("-0.33"))

    def test_optional_lines_not_counted_until_set(self):
        b = self.cost("2")
        self.assertEqual(b.total, D("2.00"))
        self.assertTrue(all(ln.amount is None for ln in b.lines if ln.optional))
        r = calc.Rates(electricity_rate=D("0.20"), printer_watts=D("150"), labour_rate=D("30"),
                       filament_waste_pct=D("10"))
        mats = [calc.Material("PLA", "g", D("50"), D("0.02"), is_filament=True)]
        b = calc.unit_cost(mats, r, print_hours=D("2"), labour_minutes=D("6"))
        got = {ln.label: ln.amount for ln in b.lines}
        self.assertEqual(got["PLA"], D("1.00"))
        self.assertEqual(got["Filament waste"], D("0.10"))
        self.assertEqual(got["Electricity"], D("0.06"))   # 2 h × 0.15 kW × $0.20
        self.assertEqual(got["Labour"], D("3.00"))
        self.assertEqual(b.total, D("4.16"))

    def test_missing_supply_price_is_flagged(self):
        b = calc.unit_cost([calc.Material("Plate", "each", D("1"), None)], self.rates)
        self.assertFalse(b.complete)
        self.assertEqual(b.total, D("0"))

    def test_a_fee_has_nothing_to_cost(self):
        from costing import engine
        from costing.models import Product, Variant
        fee = Product.objects.create(name="Design Fee", no_materials=True)
        v = Variant.objects.create(product=fee, price=D("25"))
        r = engine.Context().evaluate(fee, v)
        self.assertEqual((r.flags, r.cost.total), ([], D("0")))

    def test_missing_shipping_and_label(self):
        b = calc.order_profit(D("10"), None, self.cost("1"), calc.Breakdown(), calc.Breakdown(), "Mailer", None,
                              self.rates)
        self.assertEqual(len(b.warnings), 2)


class Fixture(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.media, BACKUP_DIR=self.media)
        self.override.enable()
        self.pla = Supply.objects.create(name="PLA", category="filament", unit="g")
        Purchase.objects.create(supply=self.pla, date="2026-01-01", quantity=D("1000"), total_paid=D("30"))
        Purchase.objects.create(supply=self.pla, date="2026-06-01", quantity=D("1000"), total_paid=D("20"))
        self.strip = Supply.objects.create(name="Strips", category="adhesive", unit="pair")
        Purchase.objects.create(supply=self.strip, quantity=D("14"), total_paid=D("14"))
        self.p = Product.objects.create(name="Minifig", shipping_charged=D("4"))
        self.small = Variant.objects.create(product=self.p, name="3", price=D("8"), units_per_plate=4, sort=0)
        self.big = Variant.objects.create(product=self.p, name="9", price=D("12"), sort=1)
        self.row = RecipeRow.objects.create(product=self.p, supply=self.pla, per_plate=True, base_qty=D("100"))
        RecipeCell.objects.create(row=self.row, variant=self.big, quantity=D("60"))
        strips = RecipeRow.objects.create(product=self.p, supply=self.strip, base_qty=D("1"))
        RecipeCell.objects.create(row=strips, variant=self.big, quantity=D("0"))

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.media, ignore_errors=True)


class EngineTests(Fixture):
    def test_recipe_rules(self):
        ctx = engine.Context()
        small = ctx.evaluate(self.p, self.small)
        big = ctx.evaluate(self.p, self.big)
        # small: 100 g per plate ÷ 4 = 25 g at the NEWEST price $0.02/g = 0.50, plus 1 pair at $1
        self.assertEqual(small.cost.total, D("1.50"))
        # big: its own 60 g (plate of 1) = 1.20; strips set to 0 for this variant, so left out
        self.assertEqual(big.cost.total, D("1.20"))

    def test_sale_override_and_flags(self):
        ShopSettings.objects.update_or_create(pk=1, defaults={"sale_pct": D("25")})
        self.p.sale_pct_override = D("10")
        self.p.save()
        r = engine.Context().evaluate(self.p, self.small)
        self.assertEqual(r.sale_price, D("7.20"))
        self.assertIn("no package", r.flags)


class PortabilityTests(Fixture):
    def test_round_trip(self):
        pkg = Package.objects.create(name="Mailer", label_cost=D("4.25"))
        PackageLine.objects.create(package=pkg, supply=self.strip, quantity=D("1"))
        KitLine.objects.create(supply=self.strip, quantity=D("2"))
        before = portability.snapshot()
        blob = portability.build_zip()
        names = zipfile.ZipFile(io.BytesIO(blob)).namelist()
        self.assertIn("csv/costs-summary.csv", names)

        Product.objects.all().delete()
        result = portability.import_zip(io.BytesIO(blob))
        after = portability.snapshot()
        before.pop("exported_at"), after.pop("exported_at")
        self.assertEqual(before, after)
        self.assertTrue(result["backup"].exists())
        result["backup"].unlink()

    def test_rejects_other_zips(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("hello.txt", "hi")
        with self.assertRaises(portability.ImportError_):
            portability.import_zip(buf)


def png_bytes():
    buf = io.BytesIO()
    Image.new("RGBA", (40, 30), (255, 0, 0, 128)).save(buf, "PNG")
    buf.seek(0)
    buf.name = "x.png"
    return buf


class ViewTests(Fixture):
    def test_pages_render(self):
        bare = Product.objects.create(name="Not set up yet")
        Variant.objects.create(product=bare)                     # no price, no recipe, no package
        self.assertEqual(self.client.get(reverse("product", args=[bare.pk])).status_code, 200)
        for url in [reverse("products"), reverse("product", args=[self.p.pk]), reverse("supplies"),
                    reverse("supply", args=[self.pla.pk]), reverse("packaging"), reverse("settings"),
                    reverse("backup")]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_recipe_grid_save(self):
        url = reverse("product_recipe", args=[self.p.pk])
        self.client.post(url, {f"row-{self.row.pk}-base": "80", f"row-{self.row.pk}-perplate": "on",
                               f"row-{self.row.pk}-v{self.big.pk}": "",
                               "new-supply": "", "new-base": ""})
        self.row.refresh_from_db()
        self.assertEqual(self.row.base_qty, D("80"))
        self.assertFalse(self.row.cells.filter(variant=self.big).exists())

    def test_bad_number_is_rejected_without_saving(self):
        url = reverse("product_recipe", args=[self.p.pk])
        r = self.client.post(url, {f"row-{self.row.pk}-base": "lots"}, follow=True)
        self.assertContains(r, "isn&#x27;t a number")
        self.row.refresh_from_db()
        self.assertEqual(self.row.base_qty, D("100"))

    def test_scenario_bar(self):
        self.client.post(reverse("scenario"), {"sale_pct": "30", "offsite_ads_on": "on", "next": "/supplies/"})
        s = ShopSettings.load()
        self.assertEqual(s.sale_pct, D("30"))
        self.assertTrue(s.offsite_ads_on)

    def test_photo_upload_replace_and_remove(self):
        url = reverse("photo", args=["product", self.p.pk])
        self.client.post(url, {"photo": png_bytes()})
        self.p.refresh_from_db()
        first = self.p.photo.name
        self.assertTrue(first.endswith(".jpg"))
        self.client.post(url, {"photo": png_bytes()})
        self.p.refresh_from_db()
        import os
        self.assertFalse(os.path.exists(os.path.join(self.media, first)))   # old file swept
        self.client.post(url, {"remove": "1"})
        self.p.refresh_from_db()
        self.assertEqual(self.p.photo.name, "")

    def test_cannot_delete_supply_in_use(self):
        self.client.post(reverse("supply_delete", args=[self.pla.pk]))
        self.assertTrue(Supply.objects.filter(pk=self.pla.pk).exists())
