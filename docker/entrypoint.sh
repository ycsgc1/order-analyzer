#!/bin/sh
set -e
case "$1" in
  web)
    python manage.py migrate --noinput
    # NPM sits in front: trust its X-Forwarded-* headers so links and the Etsy callback use https.
    exec waitress-serve --listen=0.0.0.0:8000 --threads=4 \
      --trusted-proxy='*' --trusted-proxy-headers='x-forwarded-for x-forwarded-host x-forwarded-proto' \
      --clear-untrusted-proxy-headers \
      orderanalyzer.wsgi:application
    ;;
  sync)
    # The web container runs the migrations; wait until they're done.
    until python manage.py migrate --check >/dev/null 2>&1; do
      echo "waiting for database migrations…"; sleep 5
    done
    exec python manage.py etsy_sync --loop
    ;;
  *)
    exec "$@"
    ;;
esac
