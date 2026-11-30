"""Photo uploads: shrunk to 1600 px, re-saved as JPEG without EXIF (drops phone GPS and camera data)."""
import io
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SIDE = 1600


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
