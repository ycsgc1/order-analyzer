"""Read-only Etsy Open API v3 client: OAuth sign-in (PKCE) and GET requests.

The only non-GET requests are the token exchanges. The sign-in asks for read scopes only, so the
app cannot change the shop.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

API = "https://api.etsy.com/v3/application"
AUTHORIZE_URL = "https://www.etsy.com/oauth/connect"
TOKEN_URL = "https://api.etsy.com/v3/public/oauth/token"
SCOPES = ["shops_r", "listings_r", "transactions_r", "billing_r"]
USER_AGENT = "3DMountables-order-analyzer/1.0"
PAGE = 100            # Etsy's maximum page size
SPACING = 0.12        # seconds between calls; Etsy allows about 10 per second


class EtsyError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def urllib_transport(method, url, headers, form):
    """Return (status, body bytes, response headers)."""
    data = urllib.parse.urlencode(form).encode() if form else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)
    except urllib.error.URLError as e:
        raise EtsyError(f"Couldn't reach Etsy: {e.reason}")


def explain(status, body) -> str:
    if isinstance(body, dict):
        return f"HTTP {status}: {body.get('error_description') or body.get('error') or body}"
    return f"HTTP {status}: {str(body)[:300]}"


def app_keys(conn) -> tuple[str, str]:
    key = settings.ETSY_KEYSTRING or conn.keystring
    secret = settings.ETSY_SHARED_SECRET or conn.shared_secret
    if not key or not secret:
        raise EtsyError("The Etsy app keys aren't set yet. Add them on the Etsy page.")
    return key, secret


class Client:
    def __init__(self, conn, transport=urllib_transport, sleep=time.sleep):
        self.conn = conn
        self.transport = transport
        self.sleep = sleep

    # ------------------------------------------------------------ http
    def request(self, method, url, headers=None, form=None):
        hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
        for attempt in range(5):
            status, raw, resp_headers = self.transport(method, url, hdrs, form)
            if status == 429 and attempt < 4:
                wait = resp_headers.get("retry-after") or resp_headers.get("Retry-After")
                self.sleep(float(wait) if wait else 2 ** attempt)
                continue
            break
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = raw.decode(errors="replace")
        return status, body

    # ------------------------------------------------------------ sign-in
    def authorize_url(self, redirect_uri: str) -> str:
        key, _ = app_keys(self.conn)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.conn.pending_verifier = verifier
        self.conn.pending_state = secrets.token_urlsafe(24)
        self.conn.save(update_fields=["pending_verifier", "pending_state"])
        query = urllib.parse.urlencode({
            "response_type": "code", "client_id": key, "redirect_uri": redirect_uri, "scope": " ".join(SCOPES),
            "state": self.conn.pending_state, "code_challenge": challenge, "code_challenge_method": "S256",
        }, quote_via=urllib.parse.quote)
        return f"{AUTHORIZE_URL}?{query}"

    def finish(self, query: dict, redirect_uri: str):
        """Handle Etsy's redirect back (`query` holds code/state or error)."""
        if query.get("error"):
            raise EtsyError(f"Etsy didn't allow the sign-in: {query.get('error_description') or query['error']}")
        if not self.conn.pending_state or query.get("state") != self.conn.pending_state:
            raise EtsyError("That sign-in link is out of date. Click Connect again.")
        if not query.get("code"):
            raise EtsyError("Etsy's reply had no sign-in code. Click Connect again.")
        key, secret = app_keys(self.conn)
        status, body = self.request("POST", TOKEN_URL, {"x-api-key": f"{key}:{secret}"}, {
            "grant_type": "authorization_code", "client_id": key, "redirect_uri": redirect_uri,
            "code": query["code"], "code_verifier": self.conn.pending_verifier})
        if status != 200:
            raise EtsyError(f"Etsy refused the sign-in code. {explain(status, body)}")
        self.conn.pending_state = self.conn.pending_verifier = ""
        self._store(body)
        self.conn.scopes = " ".join(SCOPES)
        self.conn.connected_at = timezone.now()
        self.conn.shop_id = None
        self.conn.save()
        me = self.get("users/me")
        self.conn.shop_id = me.get("shop_id")
        if not self.conn.shop_id:
            raise EtsyError("That Etsy account has no shop.")
        shop = self.get(f"shops/{self.conn.shop_id}")
        self.conn.shop_name = shop.get("shop_name", "")
        self.conn.save()

    def _store(self, body):
        self.conn.access_token = body["access_token"]
        self.conn.refresh_token = body.get("refresh_token") or self.conn.refresh_token
        self.conn.expires_at = timezone.now() + timedelta(seconds=int(body.get("expires_in", 3600)))
        self.conn.user_id = int(body["access_token"].split(".")[0])

    def token(self) -> str:
        if not self.conn.refresh_token:
            raise EtsyError("Not connected to Etsy yet.")
        if not self.conn.expires_at or self.conn.expires_at - timedelta(seconds=60) < timezone.now():
            key, secret = app_keys(self.conn)
            status, body = self.request("POST", TOKEN_URL, {"x-api-key": f"{key}:{secret}"}, {
                "grant_type": "refresh_token", "client_id": key, "refresh_token": self.conn.refresh_token})
            if status != 200:
                raise EtsyError("The Etsy sign-in has lapsed (it does after 90 days unused). "
                                f"Click Connect on the Etsy page. {explain(status, body)}")
            self._store(body)
            self.conn.save(update_fields=["access_token", "refresh_token", "expires_at", "user_id"])
        return self.conn.access_token

    # ------------------------------------------------------------ api
    def get(self, path: str, params: dict | None = None) -> dict:
        """GET one page. `path` is relative to /v3/application; "{shop_id}" is filled in."""
        key, secret = app_keys(self.conn)
        if "{shop_id}" in path:
            if not self.conn.shop_id:
                raise EtsyError("No shop on record yet. Click Connect on the Etsy page.")
            path = path.replace("{shop_id}", str(self.conn.shop_id))
        url = f"{API}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"x-api-key": f"{key}:{secret}", "Authorization": f"Bearer {self.token()}"}
        self.sleep(SPACING)
        status, body = self.request("GET", url, headers)
        if status != 200:
            raise EtsyError(f"GET {path} failed. {explain(status, body)}", status=status)
        return body

    def get_all(self, path: str, params: dict | None = None) -> list[dict]:
        """Follow Etsy's limit/offset paging and return every result."""
        params = {k: v for k, v in (params or {}).items() if k not in ("limit", "offset")}
        results, offset = [], 0
        while True:
            page = self.get(path, {**params, "limit": PAGE, "offset": offset})
            batch = page.get("results", [])
            results += batch
            offset += len(batch)
            if not batch or offset >= page.get("count", 0):
                return results
