"""Photo uploads: shrunk to 1600 px, re-saved as JPEG without EXIF (drops phone GPS and camera data)."""
import io
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SIDE = 1600
MAX_DOWNLOAD = 10 * 1024 * 1024


class PhotoError(ValueError):
    pass


def process(upload) -> ContentFile:
    try:
        img = Image.open(upload)
        img.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise PhotoError("That file isn't a photo this app can read. Use JPEG, PNG or WebP.")
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        flat = Image.new("RGB", img.size, "white")
        flat.paste(img, mask=img.getchannel("A"))
        img = flat
    else:
        img = img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85, optimize=True)   # no exif= argument, so none is written
    return ContentFile(out.getvalue(), name=f"{uuid.uuid4().hex}.jpg")


def check_public_url(url: str):
    """Only https links to public internet hosts. The app sits on the home network, so a link to a
    private, loopback, link-local or Tailscale (CGNAT) address is refused rather than fetched."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        raise PhotoError("Use an https:// link to an image on a public website.")
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        raise PhotoError(f"Couldn't find the website {u.hostname}.")
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise PhotoError(f"{u.hostname} isn't a public website, so the app won't fetch from it.")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> io.BytesIO:
    """Download an image from a public https link (redirects are checked too), at most 10 MB."""
    check_public_url(url)
    opener = urllib.request.build_opener(_CheckedRedirects)
    req = urllib.request.Request(url, headers={"User-Agent": "OrderAnalyzer photo fetch", "Accept": "image/*"})
    try:
        with opener.open(req, timeout=20) as resp:
            data = resp.read(MAX_DOWNLOAD + 1)
    except PhotoError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise PhotoError(f"Couldn't download that photo: {getattr(e, 'reason', e)}")
    if len(data) > MAX_DOWNLOAD:
        raise PhotoError("That file is over 10 MB.")
    return io.BytesIO(data)


MAX_UPLOAD = 15 * 1024 * 1024


def decode_base64(data: str) -> io.BytesIO:
    """An image sent as base64 (the connector's way of uploading a file)."""
    import base64
    import binascii
    if len(data) > MAX_UPLOAD * 4 // 3 + 4:
        raise PhotoError("That file is over 15 MB.")
    try:
        raw = base64.b64decode(data.split(",", 1)[1] if data.startswith("data:") else data, validate=True)
    except (binascii.Error, ValueError):
        raise PhotoError("image_base64 isn't valid base64.")
    return io.BytesIO(raw)


def set_photo(obj, upload):
    content = process(upload)
    obj.photo.save(content.name, content, save=True)
    sweep()


def clear_photo(obj):
    obj.photo = ""
    obj.save(update_fields=["photo"])
    sweep()


def referenced() -> set[str]:
    from .models import Product, Supply
    names = set()
    for model in (Product, Supply):
        names |= set(model.objects.exclude(photo="").values_list("photo", flat=True))
    return names


def sweep():
    """Delete photo files that no record points at (after a replace, delete or import)."""
    keep = referenced()
    folder = Path(settings.MEDIA_ROOT) / "photos"
    folder.mkdir(parents=True, exist_ok=True)
    for f in folder.iterdir():
        if f.is_file() and f"photos/{f.name}" not in keep:
            f.unlink()
