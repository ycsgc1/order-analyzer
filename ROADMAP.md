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

## Next

- [ ] **Check the fee matching against real data.** After the first sync, look at the Etsy page's
      "Ledger check":
      - confirm which ledger types are fees and that they link to orders
      - confirm the Offsite Ads entries
      - confirm that ledger amounts are in cents
      - tune `FEE_WORDS` / `is_fee` in `orders/analysis.py` if anything's off
- [ ] **Pirate Ship labels.** Pirate Ship has no API. Import its Shipments export (CSV) and match
      by Etsy order number, falling back to tracking number. This replaces the label estimate with
      the real cost, including later USPS adjustments.
- [ ] **Multi-item quotes.** A calculator for any mix of items in one order.
- [ ] **Monthly view.** Profit by month and by product from real orders.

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
