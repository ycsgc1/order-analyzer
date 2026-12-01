from django.conf import settings
from django.http import HttpResponse
from django.urls import include, path, re_path
from django.views.static import serve


def healthz(request):
    return HttpResponse("ok", content_type="text/plain")


urlpatterns = [
    path("healthz", healthz),
    path("", include("costing.urls")),
    path("", include("orders.urls")),
    path("", include("connector.urls")),
    # Small single-user app: Django serves its own static files and photos (no separate web server).
    # Only the media folder is exposed, never the database or backups beside it.
    re_path(r"^static/(?P<path>.*)$", serve, {"document_root": settings.STATIC_DIR}),
    re_path(r"^media/(?P<path>photos/.*)$", serve, {"document_root": settings.MEDIA_ROOT}),
]
