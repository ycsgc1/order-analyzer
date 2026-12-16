# Deploying Order Analyzer on sabelmore-core

The app runs as a **TrueNAS Custom App** with two containers from one image:
- **web** serves the pages on port 30230.
- **sync** pulls from Etsy every hour and writes the nightly export.

Requests come in through Cloudflare (orange cloud), then NPM, then an Authentik Proxy provider,
then the app. This is the same pattern as `links.sabelmore.com` (homelab reference §15).

## 1. Data folder

TrueNAS → System → Shell:

```sh
mkdir -p /mnt/HDDs/Applications/order-analyzer
chown 568:568 /mnt/HDDs/Applications/order-analyzer
```

`Applications` has 3-month snapshots. The app also writes a nightly export zip into `backups/` there.

## 2. Install the app

TrueNAS → Apps → Discover Apps → ⋮ → **Install via YAML**:
- Name it `order-analyzer`.
- Paste [truenas-app.yaml](truenas-app.yaml).

If port **30230** is taken, the install says so. Change the left side of `30230:8000`, and change
the same number in steps 4 and 5.

Check that http://192.168.100.100:30230 opens on the LAN, or the NAS's Tailscale name on port
30230 from anywhere.

## 3. Bring over the current data

The NAS copy starts empty. On the Backup page, **Import**
`3D Mountables/order-analyzer/data/backups/migration_2026-11-30.zip` (in AI-Sandbox) and tick
"Replace all current data". That brings over the products, supplies, recipe rows and settings
entered so far.

## 4. Cloudflare

Zone `sabelmore.com` → DNS → add a `CNAME` record:
- name `orders`, target `sabelmore.com`
- **Proxied (orange)**: grey subdomains are blocked by the firewall.

## 5. Authentik and NPM

Copy what `links.sabelmore.com` does.

1. **Authentik → Applications → Providers → Create → Proxy Provider**
   - Name: `order-analyzer`
   - Mode: **Proxy**
   - External host: `https://orders.sabelmore.com`
   - Internal host: `http://192.168.100.100:30230`
   - Use the same authorization flow as the links provider.
2. **Authentik → Applications → Create**
   - Name `Order Analyzer`, slug `order-analyzer`, provider `order-analyzer`
   - Bind it to the **admin group only**.
3. **Authentik → Outposts:** add the application to the embedded outpost.
4. **NPM → Proxy Hosts → Add** `orders.sabelmore.com`
   - Use the **same forward target as the `links.sabelmore.com` host** (the Authentik outpost).
   - Block Common Exploits and Force SSL on, with the same certificate setup.
   - Advanced tab: the standard header and buffer block from reference §5.
5. Check that https://orders.sabelmore.com asks for the Google sign-in and then shows the app.

## 6. Connect Etsy

1. At https://www.etsy.com/developers/your-apps, open your app and add the callback URL
   **`https://orders.sabelmore.com/etsy/callback`** (exactly).
2. In the app, open the **Etsy** page:
   1. Paste the **keystring** and **shared secret**, then Save keys. They're stored in the NAS
      database and never exported.
   2. Set **Pull orders from** if you want something other than the last 90 days.
   3. Click **Connect to Etsy** and allow access. It asks for read-only permission to the shop,
      listings, transactions and billing.
3. The first sync starts within a minute. Refresh the Etsy page to see it under "Recent syncs".
4. Link listings to products under "Order items not linked". For the minifig display, link each
   "Size: …" value to its size variant.

Tokens refresh on their own. If the app sits unused for 90 days, click Connect again.

## 7. Claude connector (optional)

1. In the app, open **Claude** and click **Create key**. Copy the line it shows (only once).
2. Add that line to `AI-Sandbox/_secrets/llc-books/tokens.env`.
3. Start a new Claude Code session in the `3D Mountables` folder and approve the
   **order-analyzer** MCP server. `3D Mountables/.mcp.json` already points at
   `http://100.72.86.71:30230/mcp`.

## Updating

1. Tag a release (`git tag -a v0.9.3 -m … && git push origin v0.9.3`). GitHub Actions tests it,
   builds the image, starts it and checks it, and only then publishes `:0.9.3` and `:latest`.
2. Redeploy the app so it pulls `:latest` and recreates both containers. Either:
   - **TrueNAS → System → Shell:** `midclt call -job app.redeploy order-analyzer`, or
   - **Apps → Configuration → Manage Container Images → Pull Image** (`ghcr.io/ycsgc1/order-analyzer`,
     tag `latest`), then **Apps → order-analyzer → Edit → Save**.
   Migrations run when the web container starts. The footer of every page shows the version.

**Stop → Start does not update** (checked 2026-12-16): it restarts the existing containers on the
image they were made from. TrueNAS's "Update available" badge isn't reliable for a moving tag either.
Until 0.9.1 the YAML pinned each version instead (`:0.9.0` and earlier); pinning still works: change
both tags to the new release and Save.

## Rolling back

Edit the app and replace `:latest` on both services with the previous release tag (e.g. `:0.9.0`),
then Save. Every release stays published under its own tag. Put `:latest` back once a fixed release is out. To undo data
changes, use Backup → Import with a nightly or safety zip from `backups/`.
