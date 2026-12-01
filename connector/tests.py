"""The MCP endpoint: auth, protocol basics, read tools, edit tools and the change log."""
import json
import shutil
import tempfile
from decimal import Decimal as D

from django.test import TestCase, override_settings
from django.urls import reverse

from costing.models import Package, Product, Purchase, RecipeCell, RecipeRow, Supply, Variant
from orders.models import ItemLink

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
        for tool_name, args in [("overview", {}), ("list_products", {}), ("get_product", {"product_id": self.p.pk}),
                           ("list_supplies", {}), ("get_supply", {"supply_id": self.pla.pk}), ("get_packaging", {}),
                           ("list_orders", {}), ("list_unlinked_items", {}), ("etsy_status", {}),
                           ("get_settings", {}), ("list_changes", {})]:
            data, err = self.call(tool_name, **args)
            self.assertFalse(err, f"{tool_name}: {data}")
        data, err = self.call("get_product", product_id=99999)
        self.assertTrue(err)
        self.assertIn("No product", data)

    # ------------------------------------------------------------ edits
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

    def test_claude_page_shows_new_key_once(self):
        r = self.client.post(reverse("key_new"), {"name": "Mac"})
        self.assertContains(r, "ORDER_ANALYZER_MCP_KEY=oa_")
        self.assertNotContains(self.client.get(reverse("claude")), "ORDER_ANALYZER_MCP_KEY=oa_")
