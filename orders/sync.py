"""Pulls orders, payments, ledger entries and listings from Etsy into the database.

Each run picks up where the last one stopped (with a 2-day overlap), so it's safe to run as often as
you like: everything is upserted by Etsy's own ids.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .etsy import Client, EtsyError
from . import ledger
from .models import EtsyConnection, LedgerEntry, Listing, Payment, Receipt, ReceiptItem, SyncRun

log = logging.getLogger("orders.sync")
OVERLAP = timedelta(days=2)
FIRST_PULL = timedelta(days=90)
LEDGER_WINDOW = timedelta(days=30)
CENT = Decimal("0.01")
LISTING_STATES = ("active", "sold_out", "expired", "inactive")


def money(m) -> Decimal | None:
    """Etsy money object {"amount": 1299, "divisor": 100, "currency_code": "USD"} -> Decimal('12.99')."""
    if not isinstance(m, dict) or m.get("amount") is None:
        return None
    return (Decimal(m["amount"]) / Decimal(m.get("divisor") or 1)).quantize(CENT)


def stamp(v) -> datetime | None:
    return datetime.fromtimestamp(int(v), tz=UTC) if v else None


def save_receipt(r: dict) -> Receipt:
    refunds = [money(x.get("amount")) for x in (r.get("refunds") or [])]
    rec, _ = Receipt.objects.update_or_create(receipt_id=r["receipt_id"], defaults={
        "created": stamp(r.get("created_timestamp") or r.get("create_timestamp")),
        "updated": stamp(r.get("updated_timestamp") or r.get("update_timestamp")),
        "status": r.get("status") or "",
        "is_paid": bool(r.get("is_paid")),
        "is_shipped": bool(r.get("is_shipped")),
        "buyer_name": (r.get("name") or "")[:200],
        "city": (r.get("city") or "")[:100],
        "state": (r.get("state") or "")[:60],
        "country": (r.get("country_iso") or "")[:10],
        "currency": (r.get("grandtotal") or {}).get("currency_code") or "USD",
        "items_total": money(r.get("total_price")),
        "discount": money(r.get("discount_amt")),
        "subtotal": money(r.get("subtotal")),
        "shipping": money(r.get("total_shipping_cost")),
        "tax": money(r.get("total_tax_cost")),
        "gift_wrap": money(r.get("gift_wrap_price")),
        "grandtotal": money(r.get("grandtotal")),
        "refunded": sum((x for x in refunds if x), Decimal("0")) if refunds else None,
        "raw": r,
    })
    for t in r.get("transactions") or []:
        ReceiptItem.objects.update_or_create(transaction_id=t["transaction_id"], defaults={
            "receipt": rec,
            "listing_id": t.get("listing_id"),
            "title": (t.get("title") or "")[:300],
            "quantity": t.get("quantity") or 1,
            "price": money(t.get("price")),
            "shipping_cost": money(t.get("shipping_cost")),
            "variations": [{"formatted_name": v.get("formatted_name", ""), "formatted_value": v.get("formatted_value", "")}
                           for v in (t.get("variations") or [])],
            "sku": (t.get("sku") or "")[:100],
        })
    return rec


def save_payment(p: dict) -> Payment | None:
    if not Receipt.objects.filter(pk=p.get("receipt_id")).exists():
        return None
    obj, _ = Payment.objects.update_or_create(payment_id=p["payment_id"], defaults={
        "receipt_id": p["receipt_id"],
        "status": p.get("status") or "",
        "amount_gross": money(p.get("amount_gross")),
        "amount_fees": money(p.get("amount_fees")),
        "amount_net": money(p.get("amount_net")),
        "adjusted_gross": money(p.get("adjusted_gross")),
        "adjusted_fees": money(p.get("adjusted_fees")),
        "adjusted_net": money(p.get("adjusted_net")),
        "raw": p,
    })
    return obj


def link_receipt(reference_type: str, reference_id) -> int | None:
    """Ledger entries point at a receipt, a transaction (order line) or a listing. Find the order."""
    if not reference_id:
        return None
    kind = (reference_type or "").lower()
    if "listing" in kind:
        return None
    if Receipt.objects.filter(pk=reference_id).exists():
        return reference_id
    item = ReceiptItem.objects.filter(pk=reference_id).values_list("receipt_id", flat=True).first()
    return item


def save_ledger(e: dict) -> LedgerEntry:
    # Ledger amounts are whole cents (no divisor), unlike the money objects elsewhere.
    amount = e.get("amount")
    ref = e.get("reference_id")
    try:
        ref = int(ref) if ref not in (None, "") else None
    except (TypeError, ValueError):
        ref = None
    obj, _ = LedgerEntry.objects.update_or_create(entry_id=e["entry_id"], defaults={
        "created": stamp(e.get("created_timestamp") or e.get("create_date")) or timezone.now(),
        "ledger_type": (e.get("ledger_type") or "")[:80],
        "description": (e.get("description") or "")[:300],
        "amount": (Decimal(amount) / 100).quantize(CENT) if amount is not None else None,
        "currency": (e.get("currency") or "")[:5],
        "reference_type": (e.get("reference_type") or "")[:60],
        "reference_id": ref,
        "receipt_id": link_receipt(e.get("reference_type"), ref),
        "raw": e,
    })
    return obj


def link_renewals() -> int:
    """Etsy ties a sold listing's $0.20 renewal to the LISTING, not the order. Tie each one to the
    order that sold that listing closest in time (within a day), at most one per matching order line."""
    linked = 0
    pending = (LedgerEntry.objects.filter(ledger_type__in=ledger.RENEWALS, receipt__isnull=True,
                                          reference_id__isnull=False).order_by("created"))
    for e in pending:
        window = (e.created - timedelta(days=1), e.created + timedelta(days=1))
        items = (ReceiptItem.objects.filter(listing_id=e.reference_id, receipt__created__range=window)
                 .select_related("receipt"))
        for it in sorted(items, key=lambda i: abs(i.receipt.created - e.created)):
            used = LedgerEntry.objects.filter(receipt=it.receipt, ledger_type__in=ledger.RENEWALS,
                                              reference_id=e.reference_id).count()
            lines = ReceiptItem.objects.filter(receipt=it.receipt, listing_id=e.reference_id).count()
            if used < lines:
                LedgerEntry.objects.filter(pk=e.pk).update(receipt=it.receipt)
                linked += 1
                break
    return linked


LABEL_TYPES = set(ledger.LABELS) | {t + "_refund" for t in ledger.LABELS}
LABEL_WINDOW = timedelta(days=1)


def link_etsy_labels() -> int:
    """Labels bought on Etsy point at the label, not the order. Buying one marks the order shipped,
    so tie each to the order whose shipment was recorded closest in time (within a day), one label
    per shipment. Insurance and refunds follow the label with the same reference id."""
    pending = list(LedgerEntry.objects.filter(receipt__isnull=True, ledger_type__in=LABEL_TYPES).order_by("created"))
    if not pending:
        return 0
    shipped, per_receipt = [], Counter()
    for rid, raw in Receipt.objects.values_list("receipt_id", "raw"):
        for sh in (raw or {}).get("shipments") or []:
            ts = stamp(sh.get("shipment_notification_timestamp"))
            if ts:
                shipped.append((ts, rid))
                per_receipt[rid] += 1
    tied = LedgerEntry.objects.filter(ledger_type__in=LABEL_TYPES).exclude(receipt=None)
    by_ref = {ref: rid for ref, rid in tied.exclude(reference_id=None).values_list("reference_id", "receipt_id")}
    used = Counter(tied.filter(ledger_type__in=("shipping_labels", "shipping_label")).values_list("receipt_id", flat=True))
    plain = [e for e in pending if e.ledger_type in ("shipping_labels", "shipping_label")]
    linked = 0
    for e in plain + [e for e in pending if e not in plain]:
        rid = by_ref.get(e.reference_id) if e.reference_id else None
        if rid is None:
            near = sorted((abs(ts - e.created), r) for ts, r in shipped if abs(ts - e.created) <= LABEL_WINDOW)
            rid = next((r for _d, r in near if used[r] < per_receipt[r]), None)
            if rid is not None and e in plain:
                used[rid] += 1
        if rid is not None:
            LedgerEntry.objects.filter(pk=e.pk).update(receipt_id=rid)
            if e.reference_id:
                by_ref[e.reference_id] = rid
            linked += 1
    return linked


def main_image(li: dict) -> dict | None:
    """The listing's first photo (lowest rank), from `includes=Images`."""
    images = [i for i in (li.get("images") or []) if isinstance(i, dict)]
    return min(images, key=lambda i: i.get("rank") or 999) if images else None


def save_listing(li: dict) -> Listing:
    defaults = {
        "title": (li.get("title") or "")[:300],
        "state": li.get("state") or "",
        "url": (li.get("url") or "")[:500],
        "price": money(li.get("price")),
        "updated": stamp(li.get("updated_timestamp") or li.get("last_modified_timestamp")),
    }
    made = stamp(li.get("original_creation_timestamp") or li.get("creation_timestamp"))
    if made:
        defaults["created"] = made
    if "images" in li:          # only when Etsy sent images, so a reply without them keeps the old photo
        img = main_image(li) or {}
        full = img.get("url_570xN") or img.get("url_fullxfull") or ""
        defaults["image_url"] = full[:500]
        defaults["thumb_url"] = (img.get("url_170x135") or img.get("url_75x75") or full)[:500]
    obj, _ = Listing.objects.update_or_create(listing_id=li["listing_id"], defaults=defaults)
    return obj


def run(client: Client | None = None, trigger="schedule") -> SyncRun:
    conn = client.conn if client else EtsyConnection.load()
    client = client or Client(conn)
    result = SyncRun.objects.create(trigger=trigger)
    notes = []
    now = timezone.now()
    try:
        client.token()   # fail fast if not connected

        # 1. Orders changed since the last run
        if conn.receipts_synced_to:
            start = conn.receipts_synced_to - OVERLAP
        elif conn.pull_since:
            start = datetime.combine(conn.pull_since, datetime.min.time(), tzinfo=UTC)
        else:
            start = now - FIRST_PULL
        backfill = None
        if conn.backfill_from:               # the owner moved "Pull orders from" earlier, or asked for a re-pull
            backfill = datetime.combine(conn.backfill_from, datetime.min.time(), tzinfo=UTC)
            start = min(start, backfill)
        changed = []
        for r in client.get_all("shops/{shop_id}/receipts", {
                "min_last_modified": int(start.timestamp()), "sort_on": "updated", "sort_order": "asc"}):
            with transaction.atomic():
                changed.append(save_receipt(r).receipt_id)
        result.receipts = len(changed)

        # 2. Payments (processing fees, refunds) for those orders, plus any paid order still missing one
        #    Canceled orders have no payment (Etsy answers 404), so they're skipped; a 404 on any other
        #    order is remembered so it isn't asked again; other errors are noted and the run goes on.
        missing = (Receipt.objects.filter(is_paid=True, payments__isnull=True, payment_missing=False)
                   .values_list("receipt_id", flat=True))
        canceled = {r.pk for r in Receipt.objects.filter(pk__in=changed) if r.canceled}
        failed, streak = [], 0
        for rid in dict.fromkeys(changed + list(missing[:300])):
            if rid in canceled:
                continue
            try:
                found = client.get(f"shops/{{shop_id}}/receipts/{rid}/payments").get("results", [])
            except EtsyError as e:
                if e.status == 404:
                    Receipt.objects.filter(pk=rid).update(payment_missing=True)
                    continue
                failed.append((rid, str(e)))
                streak += 1
                if streak >= 10:
                    raise EtsyError(f"Payments: 10 lookups in a row failed; stopping. Last: {e}")
                continue
            streak = 0
            if not found:
                Receipt.objects.filter(pk=rid).update(payment_missing=True)
            for p in found:
                if save_payment(p):
                    result.payments += 1
        if failed:
            notes.append(f"Payments not pulled for {len(failed)} order(s), e.g. {failed[0][0]}: {failed[0][1]}")

        # 3. Ledger: Etsy's fees (transaction, listing, Offsite Ads…). Kept separate so a scope or
        #    permission problem here doesn't stop orders from coming in.
        try:
            lstart = (conn.ledger_synced_to - OVERLAP) if conn.ledger_synced_to else start
            if backfill:
                lstart = min(lstart, backfill)
            while lstart < now:
                lend = min(lstart + LEDGER_WINDOW, now)
                for e in client.get_all("shops/{shop_id}/payment-account/ledger-entries", {
                        "min_created": int(lstart.timestamp()), "max_created": int(lend.timestamp())}):
                    save_ledger(e)
                    result.ledger += 1
                lstart = lend
            link_renewals()
            link_etsy_labels()
            conn.ledger_synced_to = now
        except EtsyError as e:
            notes.append(f"Ledger (fees) not pulled: {e}")

        # 4. Listings with their main photo, for titles and pictures. Sold-out and expired ones too,
        #    so older orders still show what was sold. Each state is tried on its own.
        for state in LISTING_STATES:
            try:
                for li in client.get_all("shops/{shop_id}/listings", {"state": state, "includes": "Images"}):
                    save_listing(li)
                    result.listings += 1
            except EtsyError as e:
                notes.append(f"{state.replace('_', ' ').capitalize()} listings not pulled: {e}")

        # 4b. Option prices: each active listing's inventory when the listing changed, then the
        #     variants' prices follow Etsy (the regular price, before any sale)
        try:
            due = [li for li in Listing.objects.filter(state="active")
                   if not li.inventory_checked or (li.updated and li.updated > li.inventory_checked)]
            for li in due[:80]:
                inv = client.get(f"listings/{li.listing_id}/inventory")
                Listing.objects.filter(pk=li.pk).update(inventory=inv, inventory_checked=now)
            from . import prices
            changed = prices.apply_etsy_prices()
            if changed:
                notes.append(f"{changed} price(s) set from Etsy.")
        except EtsyError as e:
            notes.append(f"Listing prices not pulled: {e}")

        # 5. Pirate Ship labels imported earlier may belong to orders this run just pulled
        try:
            from . import pirateship
            pirateship.match_all()
        except Exception as e:      # never let label matching stop a sync
            notes.append(f"Pirate Ship labels not re-matched: {e!r}")

        conn.receipts_synced_to = now
        conn.save(update_fields=["receipts_synced_to", "ledger_synced_to"])
        if conn.backfill_from:               # done; clear it unless a newer request came in meanwhile
            EtsyConnection.objects.filter(pk=conn.pk, backfill_from=conn.backfill_from).update(backfill_from=None)
            notes.append(f"Backfilled orders from {conn.backfill_from:%b %-d, %Y}.")
        result.ok = True
    except EtsyError as e:
        notes.insert(0, str(e))
        log.warning("Etsy sync failed: %s", e)
    except Exception as e:     # keep the loop alive; the message shows on the Etsy page
        notes.insert(0, f"Unexpected error: {e!r}")
        log.exception("Etsy sync crashed")
    result.message = "\n".join(notes)
    result.finished = timezone.now()
    result.save()
    return result
