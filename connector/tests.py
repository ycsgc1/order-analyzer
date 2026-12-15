"""The MCP endpoint: auth, protocol basics, read tools, edit tools and the change log."""
import io
import json
import shutil
import tempfile
from decimal import Decimal as D
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse

from PIL import Image

from costing import photos
from costing.models import KitLine, Package, PackageLine, Product, Purchase, RecipeCell, RecipeRow, Supply, Variant
from orders import sync
from orders.models import ItemLink, OrderPackage
from orders.tests import RECEIPT

from .models import AccessKey, Change


class MCPTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.tmp, BACKUP_DIR=self.tmp,
                                          CSRF_TRUSTED_ORIGINS=["https://orders.example"])
        self.override.enable()
        self.key, self.raw = AccessKey.issue("test")
        self.pla = Supply.objects.create(name="PLA", category="filament", unit="g")
        Purchase.objects.create(supply=self.pla, quantity=D("1000"), total_paid=D("20"))
        self.p = Product.objects.create(name="Minifig", listing_id=555)
        self.v3 = Variant.objects.create(product=self.p, name="3 figs", price=D("7"))
        self.v9 = Variant.objects.create(product=self.p, name="9 figs", price=D("12"))
        self.n = 0

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def rpc(self, method, params=None, key=None, **headers):
        self.n += 1
        body = {"jsonrpc": "2.0", "id": self.n, "method": method}
        if params is not None:
            body["params"] = params
        return self.client.post(reverse("mcp"), json.dumps(body), content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {key or self.raw}", **headers)

    def call(self, tool_name, /, **args):
        r = self.rpc("tools/call", {"name": tool_name, "arguments": args}).json()["result"]
        text = r["content"][0]["text"]
        return (json.loads(text) if not r["isError"] else text), r["isError"]

    # ------------------------------------------------------------ protocol and auth
    def test_version_is_the_same_everywhere(self):
        import re
        from pathlib import Path
        from orderanalyzer.version import VERSION
        pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
        self.assertEqual(re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1), VERSION)
        init = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "1"}}).json()["result"]
        self.assertEqual(init["serverInfo"]["version"], VERSION)
        self.assertContains(self.client.get(reverse("products")), f"Order Analyzer v{VERSION}")

    def test_needs_a_valid_key_and_never_asks_for_oauth(self):
        r = self.rpc("tools/list", key="oa_wrong")
        self.assertEqual(r.status_code, 401)
        self.assertNotIn("WWW-Authenticate", r)
        self.key.revoked = True
        self.key.save()
        self.assertEqual(self.rpc("tools/list").status_code, 401)

    def test_refuses_cross_site_browsers(self):
        r = self.rpc("tools/list", HTTP_ORIGIN="https://evil.example")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.rpc("tools/list", HTTP_ORIGIN="https://orders.example").status_code, 200)

    def test_initialize_list_and_notifications(self):
        init = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "1"}}).json()["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertIn("tools", init["capabilities"])
        note = self.client.post(reverse("mcp"), json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                                content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {self.raw}")
        self.assertEqual(note.status_code, 202)
        names = {t["name"] for t in self.rpc("tools/list").json()["result"]["tools"]}
        self.assertTrue({"overview", "get_product", "add_purchase", "set_recipe", "link_listing"} <= names)
        self.assertFalse(any("delete" in n for n in names))
        self.assertEqual(self.client.get(reverse("mcp")).status_code, 405)

    # ------------------------------------------------------------ reads
    def test_read_tools_run(self):
        for tool_name, args in [("overview", {}), ("monthly_summary", {}), ("list_products", {}), ("get_product", {"product_id": self.p.pk}),
                           ("list_supplies", {}), ("get_supply", {"supply_id": self.pla.pk}), ("get_packaging", {}),
                           ("list_orders", {}), ("list_unlinked_items", {}), ("etsy_status", {}),
                           ("get_settings", {}), ("list_changes", {}), ("product_sales", {}),
                           ("product_sales", {"period": "all", "sort": "pace"}),
                           ("product_sales", {"product_id": self.p.pk, "period": "last_year"})]:
            data, err = self.call(tool_name, **args)
            self.assertFalse(err, f"{tool_name}: {data}")
        data, err = self.call("get_product", product_id=99999)
        self.assertTrue(err)
        self.assertIn("No product", data)

    # ------------------------------------------------------------ edits
    def test_packing_slip_masks_buyer_details_and_slip_settings_update(self):
        import base64
        import io
        from PIL import Image
        from costing.models import ShopSettings
        from orders import sync
        from orders.tests import RECEIPT
        sync.save_receipt(dict(RECEIPT, formatted_address="Pat Buyer\n1 Main St", buyer_email="pat@example.com"))
        data, err = self.call("packing_slip", receipt_id=RECEIPT["receipt_id"])
        self.assertFalse(err, data)
        self.assertEqual(data["ship_to"], ["<9 characters>", "<9 characters>"])
        self.assertNotIn("pat@example.com", json.dumps(data))
        self.assertIn("formatted_address", data["etsy_fields"]["receipt"])
        data, _ = self.call("packing_slip", receipt_id=RECEIPT["receipt_id"], include_personal=True)
        self.assertEqual(data["ship_to"], ["Pat Buyer", "1 Main St"])
        buf = io.BytesIO()
        Image.new("L", (200, 50), 0).save(buf, "PNG")
        data, err = self.call("update_settings", slip_min_inches=6, slip_max_inches="6")
        self.assertFalse(err, data)
        self.assertEqual(data["changed"], {"slip_min_inches": "6.00", "slip_max_inches": "6.00"})
        data, err = self.call("update_settings", slip_from="Shop\n1 Road", slip_photos=False,
                              slip_logo_base64=base64.b64encode(buf.getvalue()).decode())
        self.assertFalse(err, data)
        s = ShopSettings.load()
        self.assertEqual((s.slip_from, s.slip_photos, bool(s.slip_logo)), ("Shop\n1 Road", False, True))
        self.assertEqual(data["settings"]["slip_logo"], "set")
        self.assertTrue(self.call("update_settings", slip_logo_base64="bm90IGFuIGltYWdl")[1])
        self.assertFalse(self.call("update_settings", slip_logo_base64="")[1])
        self.assertEqual(ShopSettings.load().slip_logo, "")

    def test_update_settings_is_checked_and_logged(self):
        from costing.models import ShopSettings
        data, err = self.call("update_settings", electricity_rate="0.343", printer_watts=210)
        self.assertFalse(err, data)
        s = ShopSettings.load()
        self.assertEqual((s.electricity_rate, s.printer_watts), (D("0.343"), D("210")))
        self.assertEqual(data["changed"], {"electricity_rate": "0.3430", "printer_watts": "210.0"})
        change = Change.objects.get(tool="update_settings")
        self.assertEqual(change.before, {"electricity_rate": None, "printer_watts": None})
        self.assertEqual(self.call("update_settings", printer_watts=None)[0]["changed"], {"printer_watts": None})
        for bad in ({"transaction_pct": None}, {"sale_pct": 150}, {"labour_rate": -1}, {"processing_fixed": "0.255"}, {}):
            data, err = self.call("update_settings", **bad)
            self.assertTrue(err, bad)
        self.assertEqual(ShopSettings.load().transaction_pct, D("6.5"))
        data, err = self.call("update_settings", share_save_on=True, sale_pct=20)
        self.assertFalse(err, data)
        self.assertEqual((ShopSettings.load().share_save_on, ShopSettings.load().sale_pct), (True, D("20")))

    def test_supply_and_purchase_are_logged(self):
        data, err = self.call("add_supply", name="LEGO plate 1x8", unit="each", category="lego")
        self.assertFalse(err, data)
        data, err = self.call("add_purchase", supply_id=data["supply_id"], quantity=20, total_paid="6.00", vendor="BrickLink")
        self.assertFalse(err, data)
        self.assertEqual(data["cost_per_unit"], "0.3000")
        self.assertEqual(Change.objects.count(), 2)
        self.assertEqual(Change.objects.first().key, self.key)
        _, err = self.call("add_supply", name="lego plate 1X8", unit="each")
        self.assertTrue(err)                                        # duplicate name refused

    def test_recipe_with_overrides_and_bad_variant(self):
        data, err = self.call("set_recipe", product_id=self.p.pk, supply_id=self.pla.pk, all_variants=30,
                              per_variant={str(self.v9.pk): 60})
        self.assertFalse(err, data)
        self.assertEqual(data["unit_costs_now"], {"3 figs": "0.60", "9 figs": "1.20"})
        row = RecipeRow.objects.get()
        self.assertEqual(RecipeCell.objects.get(row=row).quantity, D("60"))
        self.call("set_recipe", product_id=self.p.pk, supply_id=self.pla.pk, per_variant={str(self.v9.pk): None})
        self.assertFalse(RecipeCell.objects.exists())               # override removed, row kept
        _, err = self.call("set_recipe", product_id=self.p.pk, supply_id=self.pla.pk, per_variant={"424242": 5})
        self.assertTrue(err)
        self.assertEqual(Change.objects.filter(tool="set_recipe").count(), 2)   # the failed call logged nothing

    def test_variant_product_and_link(self):
        data, err = self.call("set_variant", product_id=self.p.pk, name="5 figs", price="9", units_per_plate=4)
        self.assertFalse(err, data)
        self.assertEqual(Variant.objects.get(pk=data["variant_id"]).units_per_plate, 4)
        data, err = self.call("set_variant", product_id=self.p.pk, variant_id=self.v3.pk, price=None)
        self.assertIsNone(Variant.objects.get(pk=self.v3.pk).price)
        _, err = self.call("set_variant", product_id=self.p.pk, variant_id=self.v3.pk, price=-1)
        self.assertTrue(err)
        pkg = Package.objects.create(name="Mailer")
        data, err = self.call("update_product", product_id=self.p.pk, shipping_charged="3.99", package_id=pkg.pk)
        self.assertFalse(err, data)
        self.assertEqual(Product.objects.get(pk=self.p.pk).shipping_charged, D("3.99"))
        _, err = self.call("update_product", product_id=self.p.pk, sale_pct_override=10)
        self.assertTrue(err)                                        # the sale % isn't editable here
        data, err = self.call("link_listing", listing_id=555, variant_id=self.v9.pk, match="Size: 9 figs")
        self.assertFalse(err, data)
        self.assertEqual(ItemLink.objects.get().variant, self.v9)

    def test_packages_kit_and_an_orders_package(self):
        mailer = Supply.objects.create(name="Mailer", category="packaging")
        Purchase.objects.create(supply=mailer, quantity=D("100"), total_paid=D("31"))
        level = Supply.objects.create(name="Level", category="kit")
        Purchase.objects.create(supply=level, quantity=D("500"), total_paid=D("41.50"))
        data, err = self.call("add_package", name="Bubble mailer 8.5x12", size=1, label_cost="4.10",
                              contents=[{"supply_id": mailer.pk, "quantity": 1}])
        self.assertFalse(err, data)
        self.assertEqual((data["size"], data["cost_now"]), (1, "0.31"))
        pkg_id = data["package_id"]
        _, err = self.call("add_package", name="bubble MAILER 8.5x12")
        self.assertTrue(err)                                        # duplicate name refused
        _, err = self.call("add_package", name="Box", contents=[{"supply_id": mailer.pk}])
        self.assertTrue(err)                                        # a line needs a quantity
        self.assertFalse(Package.objects.filter(name="Box").exists())   # and nothing was half-saved
        _, err = self.call("update_package", package_id=pkg_id, size=0)
        self.assertTrue(err)
        data, err = self.call("update_package", package_id=pkg_id, size=2, label_cost=None,
                              contents=[{"supply_id": mailer.pk, "quantity": 2}])
        self.assertFalse(err, data)
        pkg = Package.objects.get(pk=pkg_id)
        self.assertEqual((pkg.size, pkg.label_cost, PackageLine.objects.get().quantity), (2, None, D("2")))
        data, err = self.call("set_order_kit", contents=[{"supply_id": level.pk, "quantity": 1}])
        self.assertFalse(err, data)
        self.assertEqual((KitLine.objects.get().supply, data["cost_per_order_now"]), (level, "0.08"))

        sync.save_receipt(RECEIPT)
        rid = RECEIPT["receipt_id"]
        data, err = self.call("set_order_package", receipt_id=rid, package_id=pkg_id, note="two figs, one mailer")
        self.assertFalse(err, data)
        self.assertEqual((data["package"], data["package_how"]), ("Bubble mailer 8.5x12", "chosen"))
        data, err = self.call("set_order_package", receipt_id=rid, package_id=None)
        self.assertFalse(err, data)
        self.assertFalse(OrderPackage.objects.exists())
        _, err = self.call("set_order_package", receipt_id=1, package_id=pkg_id)
        self.assertTrue(err)
        self.assertEqual(Change.objects.filter(tool__in=["add_package", "update_package", "set_order_kit",
                                                          "set_order_package"]).count(), 5)
        data, _ = self.call("get_packaging")
        self.assertEqual(data["packages"][0]["size"], 2)

    def test_set_photo_from_a_public_link_only(self):
        buf = io.BytesIO()
        Image.new("RGB", (40, 30), (200, 0, 0)).save(buf, "PNG")
        with mock.patch("costing.photos.fetch", return_value=io.BytesIO(buf.getvalue())) as fetch:
            data, err = self.call("set_photo", kind="supply", id=self.pla.pk, image_url="https://example.com/pla.png")
        self.assertFalse(err, data)
        fetch.assert_called_once_with("https://example.com/pla.png")
        self.assertTrue(Supply.objects.get(pk=self.pla.pk).photo.name.startswith("photos/"))
        self.assertEqual(Change.objects.get(tool="set_photo").after["source"], "https://example.com/pla.png")

        data, err = self.call("set_photo", kind="product", id=self.p.pk, image_url="http://example.com/a.png")
        self.assertTrue(err)
        self.assertIn("https", data)
        for private in ("192.168.100.100", "127.0.0.1", "100.72.86.71", "169.254.169.254", "10.0.0.5"):
            with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", (private, 443))]):
                data, err = self.call("set_photo", kind="product", id=self.p.pk, image_url="https://nas.example/a.png")
            self.assertTrue(err, private)
            self.assertIn("isn't a public website", data)
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 443))]):
            with self.assertRaises(photos.PhotoError):            # a redirect to a private address is refused too
                photos._CheckedRedirects().redirect_request(None, None, 302, "Found", {}, "https://in.example/x")
        self.assertFalse(Product.objects.get(pk=self.p.pk).photo)

    def test_pirate_ship_import_summary_and_package_names(self):
        import base64
        from orders.tests import PS_CSV
        sync.save_receipt(dict(RECEIPT, shipments=[{"tracking_code": "9400100000000000000001"}]))
        pkg = Package.objects.create(name="Small mailer")
        data, err = self.call("update_package", package_id=pkg.pk,
                              pirate_ship_names=["Bubble Mailer 4 Oz.", "  Bubble Mailer 8 Oz. "])
        self.assertFalse(err, data)
        self.assertEqual(data["pirate_ship_names"], ["Bubble Mailer 4 Oz.", "Bubble Mailer 8 Oz."])
        data, err = self.call("import_pirate_ship", file_base64=base64.b64encode(PS_CSV).decode(), filename="s.csv")
        self.assertFalse(err, data)
        self.assertEqual((data["new"], data["matched_by_tracking"], data["matched_by_name_and_date"]), (3, 1, 1))
        _, err = self.call("import_pirate_ship", file_base64="not base64!!")
        self.assertTrue(err)
        data, err = self.call("pirate_ship_summary", include_unmatched=True)
        self.assertFalse(err, data)
        self.assertEqual([u["tracking"] for u in data["unmatched_labels"]], ["9400100000000000000009"])
        self.assertEqual(next(g for g in data["saved_packages"] if g["saved_package"] == "Bubble Mailer 4 Oz.")["package"],
                         "Small mailer")
        data, err = self.call("get_order", receipt_id=RECEIPT["receipt_id"])
        self.assertEqual(len(data["pirate_ship_labels"]), 2)
        self.assertEqual(Change.objects.filter(tool="import_pirate_ship").count(), 1)

    def test_set_photo_from_a_file(self):
        import base64
        buf = io.BytesIO()
        Image.new("RGB", (30, 30), (0, 0, 200)).save(buf, "PNG")
        data, err = self.call("set_photo", kind="supply", id=self.pla.pk,
                              image_base64=base64.b64encode(buf.getvalue()).decode(), source="Insert Card/insert-preview.png")
        self.assertFalse(err, data)
        self.assertEqual(Change.objects.get(tool="set_photo").after["source"], "Insert Card/insert-preview.png")
        _, err = self.call("set_photo", kind="supply", id=self.pla.pk)
        self.assertTrue(err)                                        # neither a link nor a file
        _, err = self.call("set_photo", kind="supply", id=self.pla.pk, image_base64="aGVsbG8=")
        self.assertTrue(err)                                        # not an image

    def test_filament_grams_and_colour_rules(self):
        data, err = self.call("set_variant", product_id=self.p.pk, variant_id=self.v9.pk, filament_g="26.26")
        self.assertFalse(err, data)
        _, err = self.call("set_color_filament", color="Black", supply_id=self.pla.pk)
        self.assertFalse(err)
        mailer = Supply.objects.create(name="Mailer", category="packaging")
        _, err = self.call("set_color_filament", color="White", supply_id=mailer.pk)
        self.assertTrue(err)                                        # only filament supplies
        data, _ = self.call("get_product", product_id=self.p.pk)
        v9 = next(v for v in data["variants"] if v["variant_id"] == self.v9.pk)
        self.assertEqual((v9["filament_g"], v9["filament_by_color"][0]["cost"]), ("26.26", "0.53"))   # 26.26 g × $0.02

    def test_claude_page_shows_new_key_once(self):
        r = self.client.post(reverse("key_new"), {"name": "Mac"})
        self.assertContains(r, "ORDER_ANALYZER_MCP_KEY=oa_")
        self.assertNotContains(self.client.get(reverse("claude")), "ORDER_ANALYZER_MCP_KEY=oa_")
