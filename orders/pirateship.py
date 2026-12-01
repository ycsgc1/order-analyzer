"""Pirate Ship labels, from its shipment-history export.

Pirate Ship has no API. In Pirate Ship: Reports → View All Shipments → Export (CSV or XLSX).
Each label is matched to its Etsy order:
  1. by tracking number: Pirate Ship sends it to Etsy, and the order's own record keeps it;
  2. otherwise by the recipient (a one-way hash of the name, never the name itself) and the
     date: the closest order placed up to 30 days before the label.
Re-importing is safe: labels are keyed by tracking number. Matching runs again after every
Etsy sync, so labels for orders pulled later still find them.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from costing.models import Package

from .models import CANCELED, Receipt, Shipment

SHOP_TZ = ZoneInfo("America/New_York")     # Pirate Ship writes dates in the account's zone (EST/EDT)
REQUIRED = ("Tracking Number", "Cost", "Created Date")
BEFORE, AFTER = timedelta(days=1), timedelta(days=30)


class PirateShipError(ValueError):
    pass


def norm_tracking(v) -> str:
    return re.sub(r"\s+", "", str(v or "")).upper()


def name_key(name) -> str:
    """A one-way key for a recipient name (letters and digits only, case-free)."""
    clean = re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()
    return hashlib.sha256(clean.encode()).hexdigest()[:24] if clean else ""


def parse_date(v) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=SHOP_TZ)
    s = re.sub(r"\s+[A-Z]{2,4}$", "", str(v or "").strip())      # drop "EST", "EDT"…
    for fmt in ("%m/%d/%y %I:%M %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=SHOP_TZ)
        except ValueError:
            pass
    raise PirateShipError(f"Couldn't read the date {s!r}")


def parse_money(v) -> Decimal:
    try:
        return Decimal(str(v).replace("$", "").replace(",", "").strip()).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise PirateShipError(f"Couldn't read the cost {v!r}")


def read_rows(content: bytes, filename: str = "") -> list[dict]:
    if filename.lower().endswith(".xlsx") or content[:2] == b"PK":
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            rows = list(wb.worksheets[0].iter_rows(values_only=True))
        except Exception:
            raise PirateShipError("That .xlsx file couldn't be read.")
    else:
        rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig", errors="replace"))))
    if not rows:
        raise PirateShipError("The file is empty.")
    header = [str(h or "").strip() for h in rows[0]]
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        raise PirateShipError(f"This isn't Pirate Ship's shipment export (no {', '.join(missing)} column). "
                              "In Pirate Ship: Reports → View All Shipments → Export.")
    return [dict(zip(header, r)) for r in rows[1:] if any(v not in (None, "") for v in r)]


def import_file(content: bytes, filename: str = "") -> dict:
    rows = read_rows(content, filename)
    new = updated = skipped = 0
    for r in rows:
        tracking = norm_tracking(r.get("Tracking Number"))
        if not tracking:
            skipped += 1
            continue
        _obj, created = Shipment.objects.update_or_create(tracking=tracking, defaults={
            "created": parse_date(r.get("Created Date")),
            "cost": parse_money(r.get("Cost")),
            "status": str(r.get("Status") or "").strip()[:40],
            "saved_package": " ".join(str(r.get("Saved Package") or "").split())[:120],
            "source": str(r.get("Source") or "").strip()[:40],
            "name_key": name_key(r.get("Recipient")),
        })
        new += created
        updated += not created
    match_all()
    return {"rows": len(rows), "new": new, "updated": updated, "skipped_no_tracking": skipped, **summary()}


def tracking_index() -> dict[str, int]:
    idx = {}
    for rid, raw in Receipt.objects.values_list("receipt_id", "raw"):
        for s in (raw or {}).get("shipments") or []:
            code = norm_tracking(s.get("tracking_code"))
            if code:
                idx[code] = rid
    return idx


def match_all() -> int:
    """Match labels to orders. Tracking-number matches win and replace name+date ones."""
    idx = tracking_index()
    by_name = defaultdict(list)
    for rid, created, name, status in Receipt.objects.values_list("receipt_id", "created", "buyer_name", "status"):
        if created and (status or "").lower() not in CANCELED:
            by_name[name_key(name)].append((created, rid))
    changed = 0
    for sh in Shipment.objects.exclude(match="tracking"):
        rid, how = idx.get(sh.tracking), "tracking"
        if rid is None and sh.name_key:
            near = [(sh.created - c, r) for c, r in by_name.get(sh.name_key, []) if c - BEFORE <= sh.created <= c + AFTER]
            if near:
                rid, how = min(near)[1], "name+date"
        if rid is None:
            how = ""
        if (sh.receipt_id, sh.match) != (rid, how):
            Shipment.objects.filter(pk=sh.pk).update(receipt_id=rid, match=how)
            changed += 1
    return changed


def package_map() -> dict[str, Package]:
    return {k: p for p in Package.objects.all() for k in p.ps_keys()}


def summary() -> dict:
    ships = list(Shipment.objects.all())
    pmap = package_map()
    groups = defaultdict(list)
    for s in ships:
        groups[s.saved_package or "(none)"].append(s)
    saved = []
    for name, lst in groups.items():
        costs = [s.cost for s in lst if s.counts]
        pkg = pmap.get(Package.ps_key(name))
        saved.append({"saved_package": name, "labels": len(lst), "on_orders": sum(1 for s in lst if s.receipt_id),
                      "median_cost": str(statistics.median(costs)) if costs else None,
                      "package_id": pkg.pk if pkg else None, "package": pkg.name if pkg else None})
    saved.sort(key=lambda e: -e["labels"])
    return {
        "labels": len(ships), "refunded": sum(1 for s in ships if not s.counts),
        "matched_by_tracking": sum(1 for s in ships if s.match == "tracking"),
        "matched_by_name_and_date": sum(1 for s in ships if s.match == "name+date"),
        "unmatched": sum(1 for s in ships if not s.receipt_id),
        "first": min((s.created for s in ships), default=None), "last": max((s.created for s in ships), default=None),
        "saved_packages": saved,
    }
