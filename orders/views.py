from collections import Counter
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.http import HttpResponse
from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from costing.models import Package, Product, Variant

from . import analysis, ledger, packing, periods, pirateship
from .etsy import Client, EtsyError
from .models import (EtsyConnection, ItemLink, LedgerEntry, Listing, OrderPackage, Receipt, ReceiptItem, Shipment,
                     SyncRun)


def redirect_uri(request) -> str:
    return settings.ETSY_REDIRECT_URI or request.build_absolute_uri(reverse("etsy_callback"))


def variant_choices():
    return [(p, list(p.variants.all())) for p in Product.objects.prefetch_related("variants")]


# ---------------------------------------------------------------- orders
def orders(request):
    g = request.GET
    w = periods.select(analysis.receipts_qs(), g.get("period", ""), g.get("start"), g.get("end"), g.get("n"),
                       g.get("month", ""))
    results = analysis.Analyzer().orders(w.qs)
    totals = analysis.totals(results)
    over = analysis.overhead(w.first, w.last)
    totals["overhead"] = over["total"]
    totals["etsy_ads"] = over["by_type"].get("Etsy Ads (charged daily)", analysis.ZERO)
    totals["after_overhead"] = totals["profit"] + over["total"]
    return render(request, "orders/orders.html", {
        "results": results, "totals": totals, "range_label": w.label, "period": w.period,
        "periods": periods.PERIODS, "n": w.n or 100, "start": g.get("start", ""), "end": g.get("end", ""),
        "conn": EtsyConnection.load(), "unlinked": sum(1 for r in results if "item not linked" in r.flags),
        "to_pack": len(packing.open_orders()),
    })


def order(request, pk):
    receipt = get_object_or_404(analysis.receipts_qs(), pk=pk)
    result = analysis.Analyzer().order(receipt)
    return render(request, "orders/order.html", {
        "r": result, "receipt": receipt, "variant_choices": variant_choices(),
        "ledger": receipt.ledger.all(), "payments": receipt.payments.all(),
        "packages": Package.objects.order_by("size", "name"),
    })


@require_POST
def order_package(request, pk):
    receipt = get_object_or_404(Receipt, pk=pk)
    raw = request.POST.get("package", "").strip()
    if not raw:
        OrderPackage.objects.filter(receipt_id=receipt.pk).delete()
        messages.success(request, "Back to automatic: the largest package among this order's items.")
    else:
        try:
            package = Package.objects.get(pk=int(raw))
        except (ValueError, Package.DoesNotExist):
            messages.error(request, "That package doesn't exist any more.")
            return redirect(reverse("order", args=[pk]) + "#package")
        OrderPackage.objects.update_or_create(receipt_id=receipt.pk, defaults={"package": package})
        messages.success(request, f"This order now ships in {package.name}.")
    return redirect(reverse("order", args=[pk]) + "#package")


@require_POST
def link_item(request):
    try:
        listing_id = int(request.POST["listing_id"])
        variant = get_object_or_404(Variant, pk=int(request.POST["variant"]))
    except (KeyError, ValueError):
        messages.error(request, "Pick a product variant first.")
        return redirect(request.POST.get("next") or "orders")
    match = request.POST.get("match", "").strip()
    ItemLink.objects.update_or_create(listing_id=listing_id, match=match, defaults={"variant": variant})
    scope = f"items with “{match}”" if match else "every item"
    messages.success(request, f"Linked {scope} from that listing to {variant}. All its orders now use it.")
    return redirect(request.POST.get("next") or "orders")


@require_POST
def unlink(request, pk):
    ItemLink.objects.filter(pk=pk).delete()
    messages.success(request, "Link removed.")
    return redirect(reverse("etsy") + "#links")


# ---------------------------------------------------------------- packing slips
def pdf_response(data: bytes, name: str) -> HttpResponse:
    resp = HttpResponse(data, content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="{name}"'
    resp["Cache-Control"] = "no-store"          # buyer addresses: never cached by a browser or proxy
    return resp


def packing_slip(request, pk):
    receipt = get_object_or_404(Receipt.objects.prefetch_related("items"), pk=pk)
    return pdf_response(packing.pdf_for([receipt]), f"packing-slip-{pk}.pdf")


MAX_SLIPS = 300


def packing_slips(request):
    """The ticked orders (?id=1&id=2, or ?ids=1,2), oldest first; with none given, every paid order
    not yet shipped."""
    raw = request.GET.getlist("id") + request.GET.get("ids", "").split(",")
    ids = list(dict.fromkeys(int(x) for x in raw if x.strip().isdigit()))[:MAX_SLIPS]
    if "id" in request.GET and not ids:
        messages.info(request, "Tick the orders you want packing slips for.")
        return redirect("orders")
    if ids:
        receipts = list(Receipt.objects.filter(pk__in=ids).prefetch_related("items").order_by("created"))
    else:
        receipts = packing.open_orders()
    if not receipts:
        messages.info(request, "No orders are waiting to ship.")
        return redirect("orders")
    return pdf_response(packing.pdf_for(receipts), f"packing-slips-{timezone.localdate():%Y-%m-%d}.pdf")


# ---------------------------------------------------------------- pirate ship
def pirate_ship(request):
    if request.method == "POST":
        upload = request.FILES.get("export")
        if not upload:
            messages.error(request, "Choose the export file first.")
            return redirect("pirate_ship")
        try:
            rep = pirateship.import_file(upload.read(), upload.name)
        except pirateship.PirateShipError as e:
            messages.error(request, str(e))
        else:
            on_orders = rep["matched_by_tracking"] + rep["matched_by_name_and_date"]
            messages.success(request, f"Read {rep['rows']} labels ({rep['new']} new, {rep['updated']} updated). "
                                      f"{on_orders} are matched to orders here; {rep['unmatched']} aren't (yet).")
        return redirect("pirate_ship")
    return render(request, "orders/pirate_ship.html", {
        "s": pirateship.summary(), "unmatched": Shipment.objects.filter(receipt_id=None)[:300],
        "conn": EtsyConnection.load(),
    })


# ---------------------------------------------------------------- etsy connection
def etsy(request):
    conn = EtsyConnection.load()
    unlinked = analysis.Analyzer()
    pending = {}
    for it in ReceiptItem.objects.select_related("receipt").order_by("-receipt__created"):
        if it.listing_id and unlinked.match(it)[0] is None:
            entry = pending.setdefault(it.listing_id, {"title": it.title, "count": 0, "pairs": Counter(), "example": it})
            entry["count"] += it.quantity
            entry["pairs"].update(it.pairs)
    for entry in pending.values():
        entry["pairs"] = [p for p, _ in entry["pairs"].most_common(12)]
    ledger_types = list(LedgerEntry.objects.values("ledger_type", "reference_type")
                        .annotate(n=Count("pk"), tied=Count("receipt"), total=Sum("amount")).order_by("-n")[:40])
    for t in ledger_types:
        t["meaning"] = ledger.describe(t["ledger_type"])
    return render(request, "orders/etsy.html", {
        "conn": conn, "keys_from_env": bool(settings.ETSY_KEYSTRING and settings.ETSY_SHARED_SECRET),
        "keys_set": bool((settings.ETSY_KEYSTRING or conn.keystring) and (settings.ETSY_SHARED_SECRET or conn.shared_secret)),
        "redirect_uri": redirect_uri(request), "runs": SyncRun.objects.all()[:15],
        "pending": sorted(pending.items(), key=lambda kv: -kv[1]["count"]),
        "variant_choices": variant_choices(), "links": ItemLink.objects.select_related("variant__product"),
        "ledger_types": ledger_types, "ledger_recent": LedgerEntry.objects.all()[:40],
        "receipt_count": Receipt.objects.count(), "listing_titles": dict(Listing.objects.values_list("listing_id", "title")),
        "oldest_order": Receipt.objects.order_by("created").values_list("created", flat=True).first(),
    })


@require_POST
def etsy_keys(request):
    conn = EtsyConnection.load()
    key = request.POST.get("keystring", "").strip()
    secret = request.POST.get("shared_secret", "").strip()
    if not key or not secret:
        messages.error(request, "Both the keystring and the shared secret are needed.")
    else:
        conn.keystring, conn.shared_secret = key, secret
        conn.save(update_fields=["keystring", "shared_secret"])
        messages.success(request, "Etsy app keys saved. Now click Connect.")
    return redirect("etsy")


@require_POST
def etsy_settings(request):
    conn = EtsyConnection.load()
    raw = request.POST.get("pull_since", "").strip()
    try:
        since = date.fromisoformat(raw) if raw else None
        every = max(15, int(request.POST.get("sync_every_minutes") or 60))
    except ValueError:
        messages.error(request, "That date or interval didn't read right.")
        return redirect("etsy")
    oldest = Receipt.objects.order_by("created").values_list("created", flat=True).first()
    earlier = since and (oldest is None or since < timezone.localtime(oldest).date())
    fields = {"pull_since": since, "sync_every_minutes": every}
    msg = "Saved."
    if earlier or request.POST.get("repull"):
        # Queue a backfill. It's its own field, so a sync that's running now can't overwrite it.
        start = since or (timezone.localdate() - timedelta(days=90))
        fields.update(backfill_from=start, sync_requested=True)
        msg += f" Pulling every order from {start:%b %-d, %Y}; it starts within a minute."
    EtsyConnection.objects.filter(pk=conn.pk).update(**fields)   # only these fields: never clobber sign-in tokens
    messages.success(request, msg)
    return redirect("etsy")


@require_POST
def etsy_connect(request):
    conn = EtsyConnection.load()
    try:
        url = Client(conn).authorize_url(redirect_uri(request))
    except EtsyError as e:
        messages.error(request, str(e))
        return redirect("etsy")
    return redirect(url)


def etsy_callback(request):
    conn = EtsyConnection.load()
    try:
        Client(conn).finish(request.GET.dict(), redirect_uri(request))
    except EtsyError as e:
        messages.error(request, str(e))
    else:
        conn.sync_requested = True
        conn.save(update_fields=["sync_requested"])
        messages.success(request, f"Connected to {conn.shop_name or 'your shop'}. The first sync starts within a minute.")
    return redirect("etsy")


@require_POST
def etsy_sync_now(request):
    conn = EtsyConnection.load()
    conn.sync_requested = True
    conn.save(update_fields=["sync_requested"])
    messages.success(request, "Sync requested. The sync service picks it up within a minute; refresh to see it.")
    return redirect("etsy")


@require_POST
def etsy_disconnect(request):
    conn = EtsyConnection.load()
    conn.access_token = conn.refresh_token = ""
    conn.expires_at = None
    conn.save()
    messages.success(request, "Disconnected. Orders already pulled stay here.")
    return redirect("etsy")
