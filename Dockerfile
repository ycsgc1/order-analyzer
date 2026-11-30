# Order Analyzer: one image, two roles.
#   web   migrate the database, then serve the app on :8000 (waitress)
#   sync  pull from Etsy on a loop, and write a nightly export zip
# All data lives in /data (mount a host folder owned by 568:568, TrueNAS's "apps" user).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ORDER_ANALYZER_DATA_DIR=/data \
    TZ=America/New_York

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY manage.py ./
COPY orderanalyzer ./orderanalyzer
COPY costing ./costing
COPY orders ./orders
COPY docker/entrypoint.sh /usr/local/bin/entrypoint
RUN chmod 0755 /usr/local/bin/entrypoint && mkdir -p /data && chown 568:568 /data

USER 568:568
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"
ENTRYPOINT ["entrypoint"]
CMD ["web"]
