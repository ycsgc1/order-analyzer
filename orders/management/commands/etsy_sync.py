"""Pull from Etsy once, or keep doing it (the Docker `sync` service runs `--loop`).

    python manage.py etsy_sync          # one sync now
    python manage.py etsy_sync --loop   # every N minutes (set on the Etsy page), plus "Sync now"
                                        # requests and a nightly export zip into data/backups/

The loop checks every 30 seconds, so "Sync now" on the Etsy page starts within a minute.
"""
import time
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from costing import portability
from orders import sync
from orders.models import EtsyConnection, SyncRun

TICK = 30
EXPORT_HOUR = 3          # nightly export after 3 a.m. local time
KEEP_EXPORTS = 14


def nightly_export(conn, now):
    local = timezone.localtime(now)
    if local.hour < EXPORT_HOUR or conn.last_export_on == local.date():
        return None
    path = portability.save_safety_backup(prefix="nightly")
    olds = sorted(Path(settings.BACKUP_DIR).glob("nightly_*.zip"))
    for old in olds[:-KEEP_EXPORTS]:
        old.unlink()
    conn.last_export_on = local.date()
    conn.save(update_fields=["last_export_on"])
    return path


class Command(BaseCommand):
    help = "Pull orders, payments, fees and listings from Etsy."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true", help="keep running (for the sync service)")

    def handle(self, *args, **opts):
        if not opts["loop"]:
            r = sync.run(trigger="manual")
            self.stdout.write(f"{'OK' if r.ok else 'FAILED'}: {r.receipts} orders, {r.payments} payments, "
                              f"{r.ledger} ledger entries, {r.listings} listings. {r.message}")
            return
        self.stdout.write("Etsy sync loop started.")
        while True:
            close_old_connections()
            try:
                self.tick()
            except Exception as e:          # never let one bad tick kill the service
                self.stderr.write(f"sync loop error: {e!r}")
            time.sleep(TICK)

    def tick(self):
        now = timezone.now()
        conn = EtsyConnection.load()
        path = nightly_export(conn, now)
        if path:
            self.stdout.write(f"Nightly export saved: {path.name}")
        if not conn.connected:
            return
        last = SyncRun.objects.filter(finished__isnull=False).first()
        due = last is None or last.started + timedelta(minutes=conn.sync_every_minutes) <= now
        if conn.sync_requested or due:
            trigger = "button" if conn.sync_requested else "schedule"
            EtsyConnection.objects.filter(pk=conn.pk).update(sync_requested=False)
            r = sync.run(trigger=trigger)
            self.stdout.write(f"[{timezone.localtime(r.started):%Y-%m-%d %H:%M}] {'ok' if r.ok else 'FAILED'}: "
                              f"{r.receipts} orders, {r.payments} payments, {r.ledger} ledger, {r.listings} listings"
                              + (f" · {r.message}" if r.message else ""))
