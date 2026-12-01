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

## Next

- [ ] **Pirate Ship labels.** Pirate Ship has no API. Import its shipment-history export
      (Reports → View All Shipments, CSV/XLSX; turn on Order ID, tracking, service, cost, weight
      and dimensions if offered) and match by Etsy order number, falling back to tracking number.
      This replaces the label estimate with the real cost, including later USPS adjustments, and,
      if dimensions are in the export, sets each order's package automatically. Keep only order
      number, tracking, service, package, weight and cost; drop names and addresses. The
      Transactions (billing) export is NOT enough: it only has "<buyer>: 1 Label Batch" and an amount.
- [ ] **Multi-item quotes.** A calculator for any mix of items in one order.
- [ ] **Monthly view.** Profit by month and by product from real orders, minus the shop costs
      that aren't tied to one order: Etsy Ads (`prolist`, $111.73 in the first 90 days of ledger)
      and listing fees and expired-listing renewals.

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
