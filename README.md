# Order Analyzer

The 3D Mountables profit tool. It answers two questions:

1. **What does each item really cost, and what's left after Etsy?** (Products, Supplies,
   Packaging.) Unit cost from supply purchases and per-size recipes, item profit, and the profit on
   a one-item order.
2. **What did each real order make?** (Orders, Etsy.) Orders, payments and fees are pulled from
   the Etsy API. Each order line is matched to its costed variant to give per-order profit.

It started as the unit cost calculator (plan: `../14-unit-cost-calculator-plan.md`). It runs on
sabelmore-core as a TrueNAS custom app at **https://orders.sabelmore.com**, behind Authentik. See
[deploy/DEPLOY.md](deploy/DEPLOY.md). What's next is in [ROADMAP.md](ROADMAP.md).

## Using it

| Page | What it's for |
|---|---|
| **Orders** | Every Etsy order with revenue, Etsy's fees, costs, profit and margin, filterable by month. Open one for the full breakdown and to link its items. **Packing slips:** 4 × 6 in label PDFs (short slips drawn bigger to fill the label; continuous paper can use shorter slips), with every field on Etsy's own slip: one order from its page, or tick orders on the Orders page (or take all unshipped). |
| **Products** | One row per product (sizes inside, like Etsy) with its sales in any order window: orders, units, item sales, share, product profit, margin and pace (orders per 30 days on sale), sortable; plus price, unit cost and estimated margin. Open one for its sales by size, colour and month, its pace rank, and the cost breakdowns per size. |
| **Supplies** | Things you buy. A purchase records quantity and the total paid including tax and shipping; the newest purchase sets the cost per unit. |
| **Packaging** | The order kit (once per order) and packages: mailer or box, packing material, and a typical label cost. |
| **Etsy** | Connect, sync, link listings to products, and check what Etsy's ledger sends. |
| **Settings** | Etsy fee rates; optional filament waste, electricity and labour (blank ones are left out); the packing slip's logo, return address, coupon and footer. |
| **Backup** | Export everything as one zip (JSON + CSVs + photos), or import one. |
| **Claude** | Keys for the Claude connector, and a log of every change Claude made through it. |

The **sale bar** at the top of every page sets the shop-wide sale % and the Offsite Ads and
Share & Save switches for the Products numbers.

### How order profit is worked out

- **Money in:** items after discounts, plus shipping charged and any gift wrap, minus refunds.
  Sales tax isn't counted because Etsy passes it to the state.
- **Etsy fees:**
  - **Actual** when the sync has them: the payment's processing fee, and the ledger's fee entries
    tied to the order (transaction, shipping transaction, extra quantity, Offsite Ads, buyer fee,
    and fee refunds).
  - Sold-listing renewals are tied to the order that sold the listing at that time, because Etsy
    files them under the listing.
  - Which ledger types count is listed in `orders/ledger.py`. It was built from the shop's real
    ledger.
  - Sales tax, payouts and Etsy Ads (daily `prolist` charges) are not order fees.
  - With no ledger data, fees are **estimated** from Settings and the order is flagged "fees
    estimated".
  - The **Etsy page's "Ledger check"** shows every type and how it's counted.
- **Costs:**
  - Each item's unit cost × quantity. An item is matched by your link, or automatically when a
    product has its Etsy listing ID and either one variant or a variant named like the Etsy option.
  - The order kit, once per order.
  - Packaging and the shipping label. The package is, in order: the one you picked for that order;
    the one its Pirate Ship label's saved package maps to; or the **largest** of its items'
    packages (by size rank, then cost). The label is the **actual Pirate Ship cost** when a label
    is matched to the order (refunded labels don't count), otherwise the package's typical label
    cost.
- **Shipping is kept apart** (owner's choice): **margin is product profit over item sales**, and every
  Etsy fee (including its cut of the shipping money) is a product cost. *Shipping net* = shipping
  the buyer paid − its label. On **free-shipping** orders the label is a product cost and there's no
  shipping net. A label is *actual* when a Pirate Ship label or an Etsy-bought label is matched,
  otherwise the package's typical cost, marked with *. *Total profit* = product profit + shipping
  net. Packaging stays a product cost.
- **Filament** is grams per item on each variant (purge included), costed by the colour the order
  was bought in: Supplies → *Filament by colour* says which filament each colour uses (Black, White,
  Gold…, and * for the rest). **Prices** follow the Etsy listings: each option's regular price, set
  on every sync.
- **Orders page windows** match Etsy's order views (Today, Yesterday, Last 7/30 days, This month,
  This year, Last year, All time), plus the last N orders and custom dates; shop time zone.
- **Pirate Ship:** import the shipment-history export (Reports → View All Shipments → Export,
  CSV or XLSX) on the Pirate Ship page. Labels match orders by tracking number (Pirate Ship sends
  it to Etsy), else by recipient and date. Names, emails and addresses aren't kept; only a one-way
  key of the name, for matching. Re-import any time; matching re-runs after every sync.
- **Photos:** products, order items and unlinked listings show the Etsy listing's main photo
  (pulled by the sync for active, sold-out, expired and inactive listings) unless you upload your
  own.

## Claude connector (MCP)

Claude Code can read the app and make logged edits through an MCP connector at `/mcp`.

- **Can read:** everything, including `product_sales` (sales and pace by product for any window, or
  one product by size, colour and month).
- **Can do:** add supplies and purchases, fill in recipes, set prices and variants, update product
  details, link Etsy listings, set up packages (with their Pirate Ship saved-package names) and the
  order kit, pick an order's package, import Pirate Ship labels, set a product or supply photo
  (public https link or an uploaded file), and start a sync. `tools/mcp-call.py` calls the
  connector from a shell (handy right after an update, before Claude Code reloads its tools).
- **Settings:** `update_settings` changes the optional cost rates (filament waste, electricity,
  printer watts, labour), the packing-slip settings (logo, return address, coupon, footer) and, when
  the owner asks, the Etsy fee rates and the sale %.
- **Packing slips:** `packing_slip` shows what an order's slip prints, with the buyer's details
  masked unless asked for.
- **Can't do:** delete anything or touch the Etsy connection. Photo links must be public https sites; private and home-network addresses are
  refused.
- **Log:** every edit shows on the **Claude** page with its before and after values.

**Setup:**
1. On the Claude page, create a key.
2. Add it to `AI-Sandbox/_secrets/llc-books/tokens.env` as `ORDER_ANALYZER_MCP_KEY=oa_…`.
3. Start a Claude Code session in the `3D Mountables` folder and approve the **order-analyzer**
   server.

How it connects:
- `3D Mountables/.mcp.json` points Claude Code at `http://100.72.86.71:30230/mcp`. That's the
  NAS over Tailscale, because Authentik on the public domain blocks keys.
- [`tools/mcp-headers.sh`](tools/mcp-headers.sh) reads the key at connect time, so it's never
  stored in a config file.
- To cut access, revoke the key on the Claude page.

## Data

- **On the NAS** everything is in `/mnt/HDDs/Applications/order-analyzer` (the container's
  `/data`): the SQLite database, photos, safety copies, and a **nightly export zip** at 3 a.m.
  (the last 14 are kept). The `Applications` dataset has 3-month snapshots.
- **Export** (Backup page) is one zip:
  - `unit-costs.json` holds every costing record and your item links.
  - `csv/` has the same tables plus `costs-summary.csv`, `orders.csv` and `order-items.csv`
    with computed profit.
  - `photos/` holds the photos.
- **Import** replaces the costing data and links. It saves a safety copy first. Orders are never
  in the import because the sync pulls them again.
- **Never exported:** the Etsy keys and sign-in tokens. They stay in the NAS database.

## Running it locally

For development. **The NAS is the live copy:** a local run uses its own `data/` folder, which is
not the NAS data.

```bash
uv sync                                    # Python 3.12+; makes .venv
uv run python manage.py migrate
uv run python manage.py runserver 8766     # http://localhost:8766
uv run python manage.py etsy_sync          # one Etsy pull (needs the Etsy page set up locally)
uv run python manage.py test               # 45 tests: costing maths, recipes, export round-trip,
                                           # Etsy sign-in, sync, fee matching, connector, pages
```

After changing dependencies in `pyproject.toml`, refresh the pinned list the image installs from:
`uv export --frozen --no-hashes --no-dev --no-emit-project -o requirements.txt`.

## Releasing

- Push to `main`: GitHub Actions tests it, then builds `ghcr.io/ycsgc1/order-analyzer:main`.
- Tag `vX.Y.Z`: the image is tagged `:X.Y.Z` and `:latest`. The NAS runs `:latest`, so update the
  TrueNAS app to pull it.

## Code map

| Path | What |
|---|---|
| `costing/calc.py` | All the money maths: pure functions, no database |
| `costing/engine.py` | Costing data → calc inputs (latest purchase prices, recipe rules, packages) |
| `costing/portability.py` | Export and import zip |
| `orders/etsy.py` | Read-only Etsy API client (OAuth with PKCE, paging, rate limits) |
| `orders/sync.py` | Pulls receipts, payments, ledger entries and listings; upserts by Etsy ID |
| `orders/analysis.py` | Matches order lines to variants and builds each order's profit |
| `connector/` | The MCP endpoint (`views.py`), its tools (`tools.py`), keys and the change log |
| `orders/management/commands/etsy_sync.py` | One sync, or `--loop` for the sync container (plus nightly export) |
| `Dockerfile`, `docker/entrypoint.sh` | The image: `web` or `sync` |
| `deploy/` | TrueNAS app YAML and the deploy steps |
