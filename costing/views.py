from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Max
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.http import require_POST

from . import engine, photos, portability
from .forms import NewProductForm, PackageForm, ProductForm, PurchaseForm, SettingsForm, SupplyForm
from .models import (ColorFilament, KitLine, Package, PackageLine, Product, Purchase, RecipeCell, RecipeRow,
                     ShopSettings, Supply, Variant)


# ---------------------------------------------------------------- helpers
class Bad(ValueError):
    """A user-facing input problem."""


def dec(raw, label, blank_ok=True, minimum=Decimal("0"), maximum=None):
    raw = (raw or "").strip().replace("$", "").replace(",", "").replace("%", "")
    if raw == "":
        if blank_ok:
            return None
        raise Bad(f"{label} is needed.")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise Bad(f"{label}: “{raw}” isn't a number.")
    if not value.is_finite() or (minimum is not None and value < minimum):
        raise Bad(f"{label} can't be negative.")
    if maximum is not None and value > maximum:
        raise Bad(f"{label} can't be more than {maximum}.")
    return value


def whole(raw, label, default, minimum=0):
    raw = (raw or "").strip()
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise Bad(f"{label}: “{raw}” isn't a whole number.")
    if value < minimum:
        raise Bad(f"{label} has to be at least {minimum}.")
    return value


def back(request, fallback):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return redirect(nxt)
    return redirect(fallback)


def supply_choices():
    groups = {}
    for s in Supply.objects.all():
        groups.setdefault(s.get_category_display(), []).append(s)
    return list(groups.items())


def form_errors(form):
    parts = []
    for f, errs in form.errors.items():
        label = form[f].label if f in form.fields else ""
        parts.append(f"{label}: {' '.join(errs)}" if label else " ".join(errs))
    return " ".join(parts)


def save_lines(request, existing, make):
    """Shared editor for order-kit and package lines: supply + quantity rows, a delete box, one new row."""
    valid = set(Supply.objects.values_list("id", flat=True))
    for line in existing:
        p = f"line-{line.id}-"
        if request.POST.get(p + "delete"):
            line.delete()
            continue
        chosen = whole(request.POST.get(p + "supply"), "Supply", line.supply_id)
        if chosen not in valid:
            raise Bad("That supply no longer exists.")
        line.supply_id = chosen
        line.quantity = dec(request.POST.get(p + "qty"), f"{line.supply.name} quantity", blank_ok=False)
        line.save()
    new = request.POST.get("new-supply")
    if new:
        qty = dec(request.POST.get("new-qty"), "Quantity") or Decimal("1")
        make(get_object_or_404(Supply, pk=new), qty)


# ---------------------------------------------------------------- top bar
@require_POST
def scenario(request):
    s = ShopSettings.load()
    try:
        s.sale_pct = dec(request.POST.get("sale_pct"), "Sale %", maximum=Decimal("100")) or Decimal("0")
    except Bad as e:
        messages.error(request, str(e))
        return back(request, "products")
    s.offsite_ads_on = bool(request.POST.get("offsite_ads_on"))
    s.share_save_on = bool(request.POST.get("share_save_on"))
    s.save()
    return back(request, "products")


# ---------------------------------------------------------------- products
def span(values):
    """(lowest, highest) of the values that are set, or None."""
    vals = [v for v in values if v is not None]
    return (min(vals), max(vals)) if vals else None


def costing_summary(results) -> dict:
    """Product id -> its variants' costing, collapsed into one row (ranges across sizes)."""
    by = {}
    for r in results:
        by.setdefault(r.product.pk, []).append(r)
    out = {}
    for pid, rs in by.items():
        flags = []
        for r in rs:
            flags += [f for f in r.flags if f not in flags]
        out[pid] = {
            "variants": len(rs), "first": rs[0], "flags": flags, "ready": sum(1 for r in rs if not r.flags),
            "price": span(r.price for r in rs), "sale_price": span(r.sale_price for r in rs),
            "sale_pct": rs[0].sale_pct,
            "cost": span(None if "no recipe" in r.flags else r.cost.total for r in rs),
            "margin": span(r.item.margin if r.item else None for r in rs),
            "order_profit": span(r.order.profit if r.order else None for r in rs),
        }
    return out


def period_args(request) -> dict:
    g = request.GET
    return {k: g.get(k) for k in ("period", "n", "start", "end", "month") if g.get(k)}


def products(request):
    from orders import analysis, periods, sales        # late import: orders depends on costing
    ctx = engine.Context()
    g = request.GET
    show_all = g.get("show") == "all"
    costing = costing_summary(ctx.all_results(include_inactive=show_all))
    w = periods.select(analysis.receipts_qs(), g.get("period", ""), g.get("start"), g.get("end"), g.get("n"),
                       g.get("month", ""))
    results = analysis.Analyzer().orders(w.qs)
    rows = sales.by_product(results, w.first, w.last, include_hidden=show_all)
    sort = g.get("sort") if g.get("sort") in sales.SORT_LABELS else sales.DEFAULT_SORT
    rows = sales.sort_rows(rows, sort)
    for row in rows:
        row.costing = costing.get(row.product.pk) if row.product else None
    counted = [r for r in results if r.counted]
    total = {"orders": len(counted), "units": sum(r.units for r in counted),
             "revenue": sum((r.revenue for r in counted), analysis.ZERO),
             "profit": sum((r.product_profit for r in counted), analysis.ZERO)}
    total["margin"] = total["profit"] / total["revenue"] if total["revenue"] else None
    keep = period_args(request)
    return render(request, "costing/products.html", {
        "rows": rows, "total": total, "show_all": show_all, "ctx": ctx,
        "ready": sum(c["ready"] for c in costing.values()), "variants": sum(c["variants"] for c in costing.values()),
        "hidden": Product.objects.filter(active=False).count(), "new_form": NewProductForm(),
        "range_label": w.label, "period": w.period, "periods": periods.PERIODS, "n": w.n or 100,
        "start": g.get("start", ""), "end": g.get("end", ""), "sort": sort, "sorts": sales.SORTS,
        "keep": urlencode(keep), "show_query": urlencode({**keep, "sort": sort, "show": "all"}),
        "hide_query": urlencode({**keep, "sort": sort}),
    })


@require_POST
def product_new(request):
    form = NewProductForm(request.POST)
    if not form.is_valid():
        messages.error(request, form_errors(form))
        return redirect("products")
    product = form.save()
    Variant.objects.create(product=product, name="Standard")
    messages.success(request, f"Added {product.name}. Set its price, recipe and package below.")
    return redirect("product", pk=product.pk)


def product(request, pk):
    product = get_object_or_404(Product.objects.prefetch_related("variants", "rows__cells", "rows__supply"), pk=pk)
    ctx = engine.Context()
    variants = list(product.variants.all())
    results = [ctx.evaluate(product, v) for v in variants]
    try:
        chosen = next(r for r in results if str(r.variant.pk) == request.GET.get("v"))
    except StopIteration:
        chosen = results[0] if results else None

    pairs = {}
    if chosen and chosen.item_sale:
        pairs = {"item": list(zip(chosen.item_sale.lines, chosen.item_regular.lines)),
                 "order": list(zip(chosen.order_sale.lines, chosen.order_regular.lines))}

    single = len(variants) == 1
    grid = []
    for row in product.rows.all():
        cells = {c.variant_id: c.quantity for c in row.cells.all()}
        if single:
            grid.append({"row": row, "base": cells.get(variants[0].id, row.base_qty), "cells": []})
        else:
            grid.append({"row": row, "base": row.base_qty, "cells": [(v, cells.get(v.id)) for v in variants]})

    from orders import analysis, periods, sales        # late import: orders depends on costing
    g = request.GET
    w = periods.select(analysis.receipts_qs(), g.get("period", ""), g.get("start"), g.get("end"), g.get("n"),
                       g.get("month", ""))
    window_ids = {r.pk for r in w.qs} if isinstance(w.qs, list) else set(w.qs.values_list("pk", flat=True))
    every = analysis.Analyzer().orders(analysis.receipts_qs())
    detail = sales.product_detail(product, every, window_ids, w.first, w.last)

    return render(request, "costing/product.html", {
        "sales": detail, "range_label": w.label, "period": w.period, "periods": periods.PERIODS,
        "n": w.n or 100, "start": g.get("start", ""), "end": g.get("end", ""), "v": g.get("v", ""),
        "keep": urlencode(period_args(request)),
        "product": product, "variants": variants, "results": results, "chosen": chosen, "pairs": pairs,
        "single": single, "grid": grid, "supplies": supply_choices(), "packages": Package.objects.all(),
        "form": ProductForm(instance=product), "ctx": ctx,
        "filament_options": ctx.filament_options(chosen.variant) if chosen else [],
        "used_supplies": {g["row"].supply_id for g in grid},
    })


@require_POST
def product_details(request, pk):
    product = get_object_or_404(Product, pk=pk)
    form = ProductForm(request.POST, instance=product)
    if form.is_valid():
        form.save()
        messages.success(request, "Saved.")
    else:
        messages.error(request, form_errors(form))
    return redirect(reverse("product", args=[pk]) + "#details")


@require_POST
def product_variants(request, pk):
    product = get_object_or_404(Product, pk=pk)
    packages = set(Package.objects.values_list("id", flat=True))

    def fill(v, p):
        v.name = (request.POST.get(p + "name") or "").strip() or "Standard"
        v.price = dec(request.POST.get(p + "price"), f"{v.name} price")
        v.filament_g = dec(request.POST.get(p + "filament"), f"{v.name} filament grams")
        v.units_per_plate = whole(request.POST.get(p + "upp"), f"{v.name} units per plate", 1, minimum=1)
        v.print_hours_per_plate = dec(request.POST.get(p + "hours"), f"{v.name} print hours")
        v.labour_minutes = dec(request.POST.get(p + "labour"), f"{v.name} labour minutes")
        pkg = request.POST.get(p + "package")
        v.package_id = int(pkg) if pkg and int(pkg) in packages else None
        v.sort = whole(request.POST.get(p + "sort"), f"{v.name} sort position", v.sort, minimum=-999)

    try:
        with transaction.atomic():
            for v in list(product.variants.all()):
                p = f"var-{v.id}-"
                if request.POST.get(p + "delete"):
                    v.delete()
                    continue
                fill(v, p)
                v.save()
            if (request.POST.get("new-name") or "").strip():
                v = Variant(product=product)
                fill(v, "new-")
                if not request.POST.get("new-sort"):
                    v.sort = (product.variants.aggregate(m=Max("sort"))["m"] or 0) + 1
                v.save()
            if not product.variants.exists():
                raise Bad("A product needs at least one variant, so the last one wasn't removed.")
    except Bad as e:
        messages.error(request, str(e))
    else:
        messages.success(request, "Variants saved.")
    return redirect(reverse("product", args=[pk]) + "#variants")


@require_POST
def product_recipe(request, pk):
    product = get_object_or_404(Product, pk=pk)
    variants = list(product.variants.all())
    single = len(variants) == 1
    try:
        with transaction.atomic():
            for row in list(product.rows.select_related("supply")):
                p = f"row-{row.id}-"
                if request.POST.get(p + "delete"):
                    row.delete()
                    continue
                row.per_plate = bool(request.POST.get(p + "perplate"))
                row.base_qty = dec(request.POST.get(p + "base"), row.supply.name)
                row.save()
                if single:
                    row.cells.all().delete()    # one variant: the single column is the base amount
                    continue
                for v in variants:
                    qty = dec(request.POST.get(f"{p}v{v.id}"), f"{row.supply.name} for {v.name}")
                    if qty is None:
                        RecipeCell.objects.filter(row=row, variant=v).delete()
                    else:
                        RecipeCell.objects.update_or_create(row=row, variant=v, defaults={"quantity": qty})
            new = request.POST.get("new-supply")
            if new:
                supply = get_object_or_404(Supply, pk=new)
                if product.rows.filter(supply=supply).exists():
                    raise Bad(f"{supply.name} is already in the recipe. Change its row instead.")
                row = RecipeRow.objects.create(
                    product=product, supply=supply, per_plate=bool(request.POST.get("new-perplate")),
                    base_qty=dec(request.POST.get("new-base"), supply.name),
                    sort=(product.rows.aggregate(m=Max("sort"))["m"] or 0) + 1)
                if not single:
                    for v in variants:
                        qty = dec(request.POST.get(f"new-v{v.id}"), f"{supply.name} for {v.name}")
                        if qty is not None:
                            RecipeCell.objects.create(row=row, variant=v, quantity=qty)
    except Bad as e:
        messages.error(request, str(e))
    else:
        messages.success(request, "Recipe saved.")
    return redirect(reverse("product", args=[pk]) + "#recipe")


@require_POST
def product_duplicate(request, pk):
    src = get_object_or_404(Product.objects.prefetch_related("variants", "rows__cells"), pk=pk)
    with transaction.atomic():
        copy = Product.objects.create(
            name=f"{src.name} (copy)", category=src.category, shipping_charged=src.shipping_charged,
            package=src.package, sale_pct_override=src.sale_pct_override, notes=src.notes)
        vmap = {}
        for v in src.variants.all():
            vmap[v.id] = Variant.objects.create(
                product=copy, name=v.name, sort=v.sort, price=v.price, units_per_plate=v.units_per_plate,
                print_hours_per_plate=v.print_hours_per_plate, labour_minutes=v.labour_minutes, package=v.package)
        for row in src.rows.all():
            new = RecipeRow.objects.create(product=copy, supply_id=row.supply_id, per_plate=row.per_plate,
                                           base_qty=row.base_qty, sort=row.sort)
            for c in row.cells.all():
                RecipeCell.objects.create(row=new, variant=vmap[c.variant_id], quantity=c.quantity)
    messages.success(request, f"Copied {src.name}, without its photo or listing ID. Rename it below.")
    return redirect("product", pk=copy.pk)


@require_POST
def product_delete(request, pk):
    product = get_object_or_404(Product, pk=pk)
    name = product.name
    product.delete()
    photos.sweep()
    messages.success(request, f"Deleted {name}.")
    return redirect("products")


# ---------------------------------------------------------------- photos
@require_POST
def photo(request, kind, pk):
    model = {"product": Product, "supply": Supply}.get(kind)
    if model is None:
        raise Http404
    obj = get_object_or_404(model, pk=pk)
    if request.POST.get("remove"):
        photos.clear_photo(obj)
        messages.success(request, "Photo removed.")
    elif request.FILES.get("photo"):
        try:
            photos.set_photo(obj, request.FILES["photo"])
            messages.success(request, "Photo saved.")
        except photos.PhotoError as e:
            messages.error(request, str(e))
    return redirect(kind, pk=pk)


# ---------------------------------------------------------------- supplies
def supplies(request):
    if request.method == "POST":
        form = SupplyForm(request.POST)
        if form.is_valid():
            s = form.save()
            messages.success(request, f"Added {s.name}. Record what you paid for it below.")
            return redirect("supply", pk=s.pk)
        messages.error(request, form_errors(form))
    ctx = engine.Context()
    groups = {}
    for s in ctx.supplies.values():
        s.cost = ctx.supply_cost[s.id]
        s.last = ctx.latest.get(s.id)
        s.used = s.recipe_rows.count() + s.package_lines.count() + s.kit_lines.count()
        groups.setdefault(s.get_category_display(), []).append(s)
    rules = list(ColorFilament.objects.select_related("supply"))
    for r in rules:
        r.per_g = ctx.supply_cost.get(r.supply_id)
    rules.sort(key=lambda r: (r.color == ColorFilament.OTHER, r.color.lower()))
    return render(request, "costing/supplies.html", {
        "groups": list(groups.items()), "form": SupplyForm(), "color_rules": rules,
        "filament_supplies": Supply.objects.filter(category="filament").order_by("name"),
    })


@require_POST
def color_filament_save(request):
    color = " ".join((request.POST.get("color") or "").split())
    try:
        supply = Supply.objects.get(pk=int(request.POST.get("supply") or 0))
    except (ValueError, Supply.DoesNotExist):
        supply = None
    if not color or supply is None:
        messages.error(request, "Give a colour (or *) and the filament it's printed in.")
    else:
        existing = ColorFilament.objects.filter(color__iexact=color).first()
        if existing:
            existing.supply = supply
            existing.save()
        else:
            ColorFilament.objects.create(color=color, supply=supply)
        messages.success(request, f"{'Every other colour' if color == '*' else color} is costed as {supply.name}.")
    return redirect(reverse("supplies") + "#filament-colors")


@require_POST
def color_filament_delete(request, pk):
    ColorFilament.objects.filter(pk=pk).delete()
    messages.success(request, "Colour rule removed.")
    return redirect(reverse("supplies") + "#filament-colors")


def supply(request, pk):
    s = get_object_or_404(Supply, pk=pk)
    last = s.latest_purchase()
    return render(request, "costing/supply.html", {
        "supply": s, "form": SupplyForm(instance=s), "purchase_form": PurchaseForm(),
        "purchases": s.purchases.all(), "unit_cost": last.unit_cost if last else None,
        "in_products": Product.objects.filter(rows__supply=s).distinct(),
        "in_packages": Package.objects.filter(lines__supply=s).distinct(),
        "in_kit": s.kit_lines.exists(),
    })


@require_POST
def supply_update(request, pk):
    s = get_object_or_404(Supply, pk=pk)
    form = SupplyForm(request.POST, instance=s)
    if form.is_valid():
        form.save()
        messages.success(request, "Saved.")
    else:
        messages.error(request, form_errors(form))
    return redirect("supply", pk=pk)


@require_POST
def supply_delete(request, pk):
    s = get_object_or_404(Supply, pk=pk)
    if s.recipe_rows.exists() or s.package_lines.exists() or s.kit_lines.exists():
        messages.error(request, f"{s.name} is still used (see “Used in”). Take it out of those first.")
        return redirect("supply", pk=pk)
    s.delete()
    photos.sweep()
    messages.success(request, f"Deleted {s.name}.")
    return redirect("supplies")


@require_POST
def purchase_add(request, pk):
    s = get_object_or_404(Supply, pk=pk)
    form = PurchaseForm(request.POST)
    if form.is_valid():
        p = form.save(commit=False)
        p.supply = s
        p.save()
        messages.success(request, f"Purchase saved: {s.name} now costs ${p.unit_cost:.4f} per {s.unit}.")
    else:
        messages.error(request, form_errors(form))
    return redirect("supply", pk=pk)


def purchase_edit(request, pk):
    p = get_object_or_404(Purchase, pk=pk)
    form = PurchaseForm(request.POST or None, instance=p)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Purchase updated.")
        return redirect("supply", pk=p.supply_id)
    return render(request, "costing/purchase_edit.html", {"form": form, "purchase": p})


@require_POST
def purchase_delete(request, pk):
    p = get_object_or_404(Purchase, pk=pk)
    p.delete()
    messages.success(request, "Purchase deleted.")
    return redirect("supply", pk=p.supply_id)


# ---------------------------------------------------------------- packaging
def packaging(request):
    ctx = engine.Context()
    packages = list(ctx.packages.values())
    for pkg in packages:
        pkg.used = pkg.product_set.count() + pkg.variant_set.count()
        pkg.total = pkg.breakdown.total + (pkg.label_cost or 0)
    return render(request, "costing/packaging.html", {
        "ctx": ctx, "kit_lines": KitLine.objects.select_related("supply"), "packages": packages,
        "supplies": supply_choices(), "package_form": PackageForm(),
    })


@require_POST
def kit_save(request):
    try:
        with transaction.atomic():
            save_lines(request, list(KitLine.objects.select_related("supply")),
                       lambda s, q: KitLine.objects.create(supply=s, quantity=q))
    except Bad as e:
        messages.error(request, str(e))
    else:
        messages.success(request, "Order kit saved.")
    return redirect(reverse("packaging") + "#kit")


@require_POST
def package_new(request):
    form = PackageForm(request.POST)
    if form.is_valid():
        pkg = form.save()
        messages.success(request, f"Added {pkg.name}. Add the mailer or box it uses below.")
        return redirect("package", pk=pkg.pk)
    messages.error(request, form_errors(form))
    return redirect("packaging")


def package(request, pk):
    pkg = get_object_or_404(Package, pk=pk)
    ctx = engine.Context()
    return render(request, "costing/package.html", {
        "pkg": pkg, "bd": ctx.packages[pkg.id].breakdown, "form": PackageForm(instance=pkg),
        "lines": pkg.lines.select_related("supply"), "supplies": supply_choices(),
        "products": Product.objects.filter(package=pkg),
        "variants": Variant.objects.filter(package=pkg).select_related("product"),
    })


@require_POST
def package_update(request, pk):
    pkg = get_object_or_404(Package, pk=pk)
    form = PackageForm(request.POST, instance=pkg)
    try:
        if not form.is_valid():
            raise Bad(form_errors(form))
        with transaction.atomic():
            form.save()
            save_lines(request, list(pkg.lines.select_related("supply")),
                       lambda s, q: PackageLine.objects.create(package=pkg, supply=s, quantity=q))
    except Bad as e:
        messages.error(request, str(e))
    else:
        messages.success(request, "Package saved.")
    return redirect("package", pk=pk)


@require_POST
def package_delete(request, pk):
    pkg = get_object_or_404(Package, pk=pk)
    pkg.delete()
    messages.success(request, f"Deleted {pkg.name}. Products that shipped in it now have no package.")
    return redirect("packaging")


# ---------------------------------------------------------------- settings
def settings_page(request):
    from orders import packing                      # late import: orders depends on costing
    s = ShopSettings.load()
    form = SettingsForm(request.POST or None, instance=s)
    if request.method == "POST":
        if form.is_valid():
            s = form.save(commit=False)
            if request.POST.get("slip_logo_remove"):
                s.slip_logo = ""
            elif request.FILES.get("slip_logo"):
                try:
                    s.slip_logo = packing.logo_png(request.FILES["slip_logo"])
                except packing.SlipError as e:
                    messages.error(request, str(e))
                    return redirect("settings")
            s.save()
            messages.success(request, "Settings saved.")
            return redirect("settings")
        messages.error(request, form_errors(form))
    return render(request, "costing/settings.html", {"form": form, "slip_logo": s.slip_logo})


# ---------------------------------------------------------------- backup
def backup(request):
    files = sorted(Path(settings.BACKUP_DIR).glob("*.zip"), reverse=True)
    return render(request, "costing/backup.html", {"files": files[:20], "data_dir": settings.DATA_DIR})


def backup_export(request):
    resp = HttpResponse(portability.build_zip(), content_type="application/zip")
    resp["Content-Disposition"] = f'attachment; filename="{portability.export_filename()}"'
    return resp


@require_POST
def backup_import(request):
    upload = request.FILES.get("file")
    if not upload:
        messages.error(request, "Choose an export zip first.")
    elif not request.POST.get("confirm"):
        messages.error(request, "Tick the box to confirm that all current data gets replaced.")
    else:
        try:
            result = portability.import_zip(upload)
        except portability.ImportError_ as e:
            messages.error(request, str(e))
        else:
            c = result["counts"]
            msg = (f"Imported {c['products']} products, {c['variants']} variants, {c['supplies']} supplies and "
                   f"{c['purchases']} purchases. Your previous data was saved as {result['backup'].name}.")
            if result["missing_photos"]:
                msg += f" {len(result['missing_photos'])} photo(s) were missing from the zip and were skipped."
            messages.success(request, msg)
    return redirect("backup")


def backup_download(request, name):
    path = Path(settings.BACKUP_DIR) / name
    if "/" in name or not name.endswith(".zip") or not path.is_file():
        raise Http404
    return FileResponse(path.open("rb"), as_attachment=True, filename=name)
