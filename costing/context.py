from orderanalyzer.version import VERSION

from .models import ShopSettings


def shop(request):
    """Puts the shop settings (sale %, toggles) on every page for the top bar, and the app's version."""
    return {"shop": ShopSettings.load(), "app_version": VERSION}
