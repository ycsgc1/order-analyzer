"""Settings for Order Analyzer.

Everything the app stores lives in ONE folder: the SQLite database, uploaded photos, nightly exports
and safety backups. It's `data/` next to this repo (local runs) or $ORDER_ANALYZER_DATA_DIR (the
Docker image sets /data). The Backup page's export zip carries the same data in plain JSON + CSV.

Environment variables (all optional):
  ORDER_ANALYZER_DATA_DIR         where the data folder is
  ORDER_ANALYZER_TRUSTED_ORIGINS  https origins it's served from, e.g. https://orders.sabelmore.com
  ORDER_ANALYZER_ALLOWED_HOSTS    comma-separated; default allows any host
  ORDER_ANALYZER_DEBUG=1          Django debug pages (never on the NAS)
  ETSY_KEYSTRING, ETSY_SHARED_SECRET  Etsy app keys. If unset, they can be typed into the Etsy page.
  ETSY_REDIRECT_URI               must match a callback registered on the Etsy app,
                                  e.g. https://orders.sabelmore.com/etsy/callback
"""
import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("ORDER_ANALYZER_DATA_DIR", BASE_DIR / "data")).resolve()
MEDIA_ROOT = DATA_DIR / "media"          # photos live in media/photos/
BACKUP_DIR = DATA_DIR / "backups"        # safety copies before imports, and the nightly exports
for _d in (DATA_DIR, MEDIA_ROOT / "photos", BACKUP_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# The key only signs CSRF cookies; it isn't needed to read the data, so it isn't exported or synced.
_key_file = DATA_DIR / ".secret_key"
if not _key_file.exists():
    _key_file.write_text(secrets.token_urlsafe(50))
    _key_file.chmod(0o600)
SECRET_KEY = _key_file.read_text().strip()

DEBUG = os.environ.get("ORDER_ANALYZER_DEBUG") == "1"
ALLOWED_HOSTS = os.environ.get("ORDER_ANALYZER_ALLOWED_HOSTS", "*").split(",")
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get("ORDER_ANALYZER_TRUSTED_ORIGINS", "").split(",") if o]
if CSRF_TRUSTED_ORIGINS:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True

ETSY_KEYSTRING = os.environ.get("ETSY_KEYSTRING", "")
ETSY_SHARED_SECRET = os.environ.get("ETSY_SHARED_SECRET", "")
ETSY_REDIRECT_URI = os.environ.get("ETSY_REDIRECT_URI", "")

INSTALLED_APPS = [
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "costing",
    "orders",
    "connector",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
MESSAGE_STORAGE = "django.contrib.messages.storage.cookie.CookieStorage"

ROOT_URLCONF = "orderanalyzer.urls"
WSGI_APPLICATION = "orderanalyzer.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.messages.context_processors.messages",
                "costing.context.shop",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        # The file name predates the rename; keeping it means old data folders open as-is.
        "NAME": DATA_DIR / "unit-costs.sqlite3",
        # The web and sync containers share the file; wait for each other instead of failing.
        # IMMEDIATE: a transaction takes the write lock up front, so it waits (timeout) instead of
        # failing at once with "database is locked" when it upgrades from read to write while the
        # sync is writing. WAL: pages keep reading while a sync writes.
        "OPTIONS": {"timeout": 30, "transaction_mode": "IMMEDIATE",
                    "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"},
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = os.environ.get("TZ", "America/New_York")
USE_I18N = False

STATIC_URL = "/static/"
STATIC_DIR = BASE_DIR / "costing" / "static"
MEDIA_URL = "/media/"

DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000      # big recipe grids
DATA_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
