from .models import ShopSettings


def shop(request):
    """Puts the shop settings (sale %, toggles) on every page for the top bar."""
    return {"shop": ShopSettings.load()}
