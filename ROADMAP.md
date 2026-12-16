# Roadmap

## Done

- **v0.1 (2026-11-15), unit cost calculator:**
  - supplies, purchases and per-size recipes
  - order kit and packages
  - item and one-item-order profit
  - photos, export and import
- **v0.2 (2026-11-30), Order Analyzer:**
  - renamed the app
  - Docker image and TrueNAS app
  - Etsy sign-in and an hourly sync of orders, payments, ledger fees and listings
  - linking order items to products
  - per-order profit with actual or estimated fees
  - nightly export

- **v0.3 (2026-11-30), Claude connector:**
  - an MCP endpoint with read tools and logged edit tools (no deletes)
  - keys managed on the Claude page
  - a Claude Code `.mcp.json` with a headers helper

- **v0.3.1 (2026-11-30), sync fixes from the first real sync:**
  - one missing payment (a canceled order) no longer stops the whole sync
  - canceled orders are shown but left out of totals
  - the TrueNAS YAML pins the image version

- **v0.3.2 (2026-11-30), fee matching checked against the real ledger:**
  - explicit ledger types in `orders/ledger.py`
  - fee refunds counted
  - sold-listing renewals tied to orders
  - readable fee labels, and the Ledger check shows how each type counts

- **v0.4.0 (2026-11-30), photos and package choices:**
  - the sync pulls listings of every state (active, sold out, expired, inactive) with their main
    photo; products, order items and unlinked listings show it unless the owner uploaded their own
  - packages get a size rank: an order with several items is costed in the largest of their
    packages (by size, then cost), and the owner can pick a different package for any one order
  - connector: add/update packages, set the order kit, pick an order's package, set a product or
    supply photo from a public https link (private and home-network addresses refused)

- **v0.5.0 (2026-11-30), Pirate Ship labels:**
  - import the shipment-history export (CSV/XLSX) on a new Pirate Ship page or through the
    connector; the export has no order number, so labels match by tracking number (from Etsy's
    receipt shipments), else by a one-way name key + date (order up to 30 days before the label)
  - matched labels' real cost replaces the label estimate; refunded labels don't count
  - packages list the Pirate Ship saved-package names they stand for; a matched label sets the
    order's package (owner's per-order pick still wins)
  - connector: import_pirate_ship, pirate_ship_summary, package names, labels on get_order,
    set_photo from an uploaded file; tools/mcp-call.py for calling new tools from a shell

- **v0.5.1 (2026-11-30), shipping kept apart; backfill that works:**
  - margin = product profit / item sales; shipping net (charged − labels − Etsy's fee on shipping)
    and total profit shown separately on orders, totals, the connector and the CSV export
  - moving "Pull orders from" earlier queues a backfill (its own field, so a running sync can't
    overwrite it) and starts it within a minute; an earlier date saved before 0.5.1 is queued
    on upgrade

- **v0.5.2 (2026-11-30), no more "database is locked":** SQLite transactions take the write lock
  up front (IMMEDIATE) and the file runs in WAL mode, so the web app, the connector and a long
  sync wait for each other instead of failing (the first January backfill died on this). Products
  can be marked "nothing to cost" (a design fee).

- **v0.6.0 (2026-12-01), Etsy-style windows; free shipping; Etsy-bought labels:**
  - orders page and connector: Today … All time, last N orders, custom dates (default last 30 days)
  - all Etsy fees are product costs; shipping net = shipping paid − label; free-shipping orders put
    the label in product profit and are badged; estimated labels marked *
  - labels bought on Etsy (ledger `shipping_labels`, `shipping_label_insurance`) are tied to the order
    shipped closest in time and count as actual label cost
  - ledger: Share & Save credit and its reversal are order fee credits; RECOUP and billing payments
    are transfers

- **v0.6.1 (2026-12-01), ads and the monthly view:** shop costs not tied to an order (Etsy Ads,
  listing fees, expired renewals) shown per window on the orders page with profit after them;
  connector `monthly_summary` (per month: orders, discounts, free shipping, labels, fees, Offsite Ads,
  Etsy Ads, product/total profit, profit after overhead); order rows carry gross, discount, units,
  label cost, Offsite Ads fee, unit price and unit cost.

- **v0.7.0 (2026-12-02), filament by colour; prices from Etsy:**
  - each variant has filament grams per item (purge included), costed with the filament the
    order's colour is printed in (Supplies → Filament by colour: Black, White, Gold…, * for the
    rest); product pages assume black and list the cost per colour group
  - the sync pulls each active listing's inventory when it changes and sets every matched
    variant's price to Etsy's regular price (before any sale); Etsy is the source
  - connector: set_variant filament_g, set_color_filament; get_product shows grams, colour costs
    and when the price came from Etsy

- **v0.8.0 (2026-12-04), sales by product:**
  - the Products page is one row per product (sizes inside, like Etsy) with its sales in any order
    window (the same windows as Orders): orders, units, item sales, share, product profit, margin
    and **pace** (orders per 30 days on sale), sortable; costs shown as ranges across sizes
  - pace counts from the later of the window start and the day the item went on sale (its listing's
    creation date, now pulled by the sync, or its first sale), so a new item compares fairly
  - each order line gets its share of the order (by price × quantity) of item sales and product profit
  - a product's page shows its sales by size and colour, its pace rank and multiple of the others'
    average, and its whole history by month with its share of the shop
  - connector: `product_sales`

- **v0.8.1 (2026-12-04), settings through the connector:** `update_settings` changes the optional
  cost rates (filament waste, electricity $/kWh, printer watts, labour) and, when the owner asks,
  the Etsy fee rates and the sale %; every change is logged with before/after. The app should work
  for any shop and its AI, so setup can be done end to end through the connector.

- **v0.9.0 (2026-12-15), packing slips for a label printer:**
  - a 4 × 6 in PDF with every field on Etsy's packing slip, built from the order Etsy sent: ship-to,
    scheduled ship date, order number and date, buyer, payment and shipping method, items with their
    options, quantity and price, the totals (free shipping shown as a shipping discount, like Etsy),
    notes from the buyer, gift messages and the seller's note
  - gift orders hide prices, as Etsy does; long orders continue onto more labels, each marked with
    the order number; emoji and other characters the font lacks are dropped instead of printing boxes
  - one order from its page, or every paid, unshipped order in one PDF from the Orders page
  - Settings → Packing slips: logo (black on white prints best), return address, coupon box,
    footer, item photos on/off, prices on gift orders
  - connector: `packing_slip` (buyer details masked unless asked for), slip settings and logo in
    `update_settings`; dates the connector reports are now the shop's local dates, not UTC

- **v0.9.1 (2026-12-15), easier updates:** the TrueNAS YAML tracks `:latest` with
  `pull_policy: always`, so updating is Stop → Start (TrueNAS's update badge can't be trusted for a
  moving tag); the page footer and the connector show the running version. Packing slips print free
  shipping as "Free": checked against three real Etsy slips, every field matches except the buyer's
  own name/username and the pre-discount shipping price, which Etsy's API doesn't send.

- **v0.9.2 (2026-12-15), slips that fit; pick which to print:** each label is as long as its
  content, between Settings' shortest and longest slip (4 and 6 in by default; set both to 6 for
  fixed 4 × 6 labels), continuing on another label past the longest. The PDF is laid out twice, to
  measure and then to draw, and falls back to full-length labels if the two ever differ. The Orders
  page has a tick box per order, "Tick the N to ship", and a Print button for the ticked ones.

- **v0.9.3 (2026-12-15), slips fill the label:** short slips are drawn bigger (up to 1.5×) so they
  fill the shortest length instead of leaving the label half empty; slips that don't fit at normal
  size stay normal and continue on more labels. Default is now fixed 4 × 6 labels (shortest = longest
  = 6 in; 0.9.2's untouched 4–6 setting moves to 6–6). The logo is larger and centred with the shop
  name and Etsy address beneath it; side margins are wider. A thermal-friendly logo (strokes thickened
  so the 203 dpi printer doesn't drop its hairlines) is in the logo kit.

- **v0.9.4 (2026-12-16), two items on one label:** an order of one or two different items that
  doesn't fit one label is drawn smaller (down to 80%, the logo shrinking first) to fit on one; an
  order with more different items runs onto more labels instead, drawn as big as fits on that many
  labels. The totals always stay together on one label.

## Next

- [ ] **Pricing preview.** For a target margin at the sale price (e.g. 25% off), the regular price
      needed, per variant; shown next to the current price.

- [ ] **Pirate Ship refreshes.** Re-import monthly; USPS adjustments show up as changed costs.
- [ ] **Multi-item quotes.** A calculator for any mix of items in one order.
- [ ] **Print straight to the label printer.** The Rollo is a network (IPP) printer; the app could send
      slips to it with one click instead of opening a PDF.
- [ ] **Monthly view page.** The data is in `monthly_summary` (v0.6.1); a page with a chart would help.
- [ ] **Personalization.** Pin boards have a spot for it; Hex has the option but none sold yet.
      Decide how a personalized item is costed (owner, 2026-12-04: "a whole other can of worms").

## Later

- [ ] **Lock the direct port to the connector.** Browsers would have to come through
      orders.sabelmore.com (Authentik), while port 30230 serves only `/mcp` (key) and `/healthz`.
      First check which IP the Authentik outpost's requests arrive from.
- [ ] **Connector on claude.ai and the phone app.** These need a public, OAuth-protected `/mcp`,
      e.g. Authentik as the OAuth provider.

- [ ] **Minifig LEGO plate optimizer** (owner, 2026-11-30). This will be its own tab. It helps
      choose which LEGO plate size to use as the insert for each minifig display size. It would
      compare plate sizes and their prices against how many figures each display holds, and
      factor in what you have on hand, so you can pick the cheapest plate that fits.
- [ ] Supply usage from real orders, for reorder alerts.
- [ ] Optional electricity, labour and filament waste: the fields exist; fill them in when wanted.
