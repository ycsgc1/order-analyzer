from django.urls import path

from . import views

urlpatterns = [
    path("orders/", views.orders, name="orders"),
    path("orders/<int:pk>/", views.order, name="order"),
    path("orders/<int:pk>/package", views.order_package, name="order_package"),
    path("orders/<int:pk>/packing-slip.pdf", views.packing_slip, name="packing_slip"),
    path("orders/packing-slips.pdf", views.packing_slips, name="packing_slips"),
    path("orders/link", views.link_item, name="link_item"),
    path("pirate-ship/", views.pirate_ship, name="pirate_ship"),
    path("etsy/", views.etsy, name="etsy"),
    path("etsy/keys", views.etsy_keys, name="etsy_keys"),
    path("etsy/settings", views.etsy_settings, name="etsy_settings"),
    path("etsy/connect", views.etsy_connect, name="etsy_connect"),
    path("etsy/callback", views.etsy_callback, name="etsy_callback"),
    path("etsy/sync", views.etsy_sync_now, name="etsy_sync"),
    path("etsy/disconnect", views.etsy_disconnect, name="etsy_disconnect"),
    path("etsy/links/<int:pk>/delete", views.unlink, name="unlink"),
]
