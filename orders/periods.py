"""Order date windows, matching Etsy's own order views (Today, Last 7 Days, This month…), plus the
last N orders and a custom window. Days are the shop's days (TIME_ZONE, America/New_York)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from django.utils import timezone

PERIODS = [
    ("today", "Today"), ("yesterday", "Yesterday"), ("last7", "Last 7 days"), ("last30", "Last 30 days"),
    ("this_month", "This month"), ("this_year", "This year"), ("last_year", "Last year"), ("all", "All time"),
    ("last_n", "Last N orders"), ("custom", "Custom dates"),
]
LABELS = dict(PERIODS)
DEFAULT = "last30"


def parse_date(v) -> date | None:
    try:
        return date.fromisoformat(str(v).strip()) if v else None
    except ValueError:
        return None


def date_range(period: str, start: date | None = None, end: date | None = None,
               today: date | None = None) -> tuple[date | None, date | None]:
    """Inclusive first and last day; None = open. "Last 7 days" includes today, like Etsy."""
    today = today or timezone.localdate()
    if period == "today":
        return today, today
    if period == "yesterday":
        y = today - timedelta(days=1)
        return y, y
    if period == "last7":
        return today - timedelta(days=6), today
    if period == "last30":
        return today - timedelta(days=29), today
    if period == "this_month":
        return today.replace(day=1), today
    if period == "this_year":
        return date(today.year, 1, 1), today
    if period == "last_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if period == "custom":
        return start, end
    return None, None                                       # all time (and last_n)


def month_range(value: str) -> tuple[date | None, date | None]:
    try:
        y, m = (int(x) for x in (value or "").split("-"))
        first = date(y, m, 1)
    except ValueError:
        return None, None
    return first, date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)


def apply(qs, first: date | None, last: date | None):
    tz = timezone.get_current_timezone()
    if first:
        qs = qs.filter(created__gte=datetime.combine(first, time.min, tzinfo=tz))
    if last:
        qs = qs.filter(created__lt=datetime.combine(last + timedelta(days=1), time.min, tzinfo=tz))
    return qs


class Window:
    """What a period resolved to: the orders, a description, and the first/last day (None = open)."""
    def __init__(self, qs, label, period, n, first, last):
        self.qs, self.label, self.period, self.n, self.first, self.last = qs, label, period, n, first, last

    def __iter__(self):                       # old callers unpack (qs, label, period, n)
        return iter((self.qs, self.label, self.period, self.n))


def select(qs, period: str = "", start=None, end=None, n=None, month: str = "") -> Window:
    """`qs` must be newest first. For last_n the days are filled in from the orders it picks."""
    start, end = parse_date(start), parse_date(end)
    if month:
        period, (start, end) = "custom", month_range(month)
    period = period if period in LABELS else ("custom" if (start or end) else DEFAULT)
    if period == "last_n":
        n = max(1, min(int(n or 100), 5000))
        picked = list(qs[:n])
        first = timezone.localtime(picked[-1].created).date() if picked else None
        return Window(picked, f"Last {n} orders", period, n, first, timezone.localdate() if picked else None)
    first, last = date_range(period, start, end)
    label = LABELS[period]
    if first or last:
        f = f"{first:%b %-d, %Y}" if first else "the start"
        t = f"{last:%b %-d, %Y}" if last else "today"
        label += f": {f} – {t}" if first != last else f": {first:%b %-d, %Y}"
    return Window(apply(qs, first, last), label, period, n, first, last)
