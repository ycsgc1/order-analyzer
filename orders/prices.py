"""Variant prices from the Etsy listings: each option's regular (nominal) price, before any sale.

The sync pulls each active listing's inventory (every option combination and its price) when the
listing has changed. Each combination is matched to a costed variant exactly like an order line
(your links first, then the listing ID and option name), and the variant takes the lowest price
among its combinations. Etsy is the source: a price changed there replaces the one here.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace

from django.utils import timezone

from costing.models import Variant

from . import analysis
from .models import Listing

CENT = Decimal("0.01")


def _money(m) -> Decimal | None:
    if not isinstance(m, dict) or m.get("amount") is None:
        return None
    return (Decimal(m["amount"]) / Decimal(m.get("divisor") or 1)).quantize(CENT)


def offerings(inventory: dict) -> list[tuple[list[str], list[dict], Decimal]]:
    """-> (pairs, variations, price) for each enabled option combination that has a price."""
    out = []
    for prod in (inventory or {}).get("products") or []:
        if prod.get("is_deleted"):
            continue
        pairs, variations = [], []
        for pv in prod.get("property_values") or []:
            name = (pv.get("property_name") or "").strip()
            for value in pv.get("values") or []:
                value = str(value).strip()
                pairs.append(f"{name}: {value}")
                variations.append({"formatted_name": name, "formatted_value": value})
        for off in prod.get("offerings") or []:
            if off.get("is_deleted") or off.get("is_enabled") is False:
                continue
            price = _money(off.get("price"))
            if price is not None:
                out.append((pairs, variations, price))
    return out


def apply_etsy_prices() -> int:
    """Set each matched variant's price from the active listings. Returns how many prices changed."""
    an = analysis.Analyzer()
    found = defaultdict(list)
    for li in Listing.objects.filter(state="active").exclude(inventory={}):
        for pairs, variations, price in offerings(li.inventory):
            variant, _how = an.match(SimpleNamespace(listing_id=li.listing_id, pairs=pairs, variations=variations))
            if variant is not None:
                found[variant.pk].append(price)
    now, changed = timezone.now(), 0
    current = dict(Variant.objects.filter(pk__in=found).values_list("pk", "price"))
    for vid, prices in found.items():
        price = min(prices)
        changed += current.get(vid) != price
        Variant.objects.filter(pk=vid).update(price=price, price_synced=now)
    return changed
