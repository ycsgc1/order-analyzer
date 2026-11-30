from django.urls import path

from . import views

urlpatterns = [
    path("", views.products, name="products"),
    path("scenario", views.scenario, name="scenario"),
    path("products/new", views.product_new, name="product_new"),
    path("products/<int:pk>/", views.product, name="product"),
    path("products/<int:pk>/details", views.product_details, name="product_details"),
    path("products/<int:pk>/variants", views.product_variants, name="product_variants"),
    path("products/<int:pk>/recipe", views.product_recipe, name="product_recipe"),
    path("products/<int:pk>/duplicate", views.product_duplicate, name="product_duplicate"),
    path("products/<int:pk>/delete", views.product_delete, name="product_delete"),
    path("photo/<str:kind>/<int:pk>", views.photo, name="photo"),
    path("supplies/", views.supplies, name="supplies"),
    path("supplies/<int:pk>/", views.supply, name="supply"),
    path("supplies/<int:pk>/update", views.supply_update, name="supply_update"),
    path("supplies/<int:pk>/delete", views.supply_delete, name="supply_delete"),
    path("supplies/<int:pk>/purchases", views.purchase_add, name="purchase_add"),
    path("purchases/<int:pk>/", views.purchase_edit, name="purchase_edit"),
    path("purchases/<int:pk>/delete", views.purchase_delete, name="purchase_delete"),
    path("packaging/", views.packaging, name="packaging"),
    path("packaging/kit", views.kit_save, name="kit_save"),
    path("packaging/new", views.package_new, name="package_new"),
    path("packaging/<int:pk>/", views.package, name="package"),
    path("packaging/<int:pk>/update", views.package_update, name="package_update"),
    path("packaging/<int:pk>/delete", views.package_delete, name="package_delete"),
    path("settings/", views.settings_page, name="settings"),
    path("backup/", views.backup, name="backup"),
    path("backup/export", views.backup_export, name="backup_export"),
    path("backup/import", views.backup_import, name="backup_import"),
    path("backup/files/<str:name>", views.backup_download, name="backup_download"),
]
