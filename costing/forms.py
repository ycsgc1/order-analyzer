from django import forms

from .models import Package, Product, Purchase, ShopSettings, Supply


class SupplyForm(forms.ModelForm):
    class Meta:
        model = Supply
        fields = ["name", "category", "unit", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 2})}


class PurchaseForm(forms.ModelForm):
    class Meta:
        model = Purchase
        fields = ["date", "vendor", "quantity", "total_paid", "notes"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"})}

    def clean_quantity(self):
        q = self.cleaned_data["quantity"]
        if q is not None and q <= 0:
            raise forms.ValidationError("Quantity has to be more than 0.")
        return q

    def clean_total_paid(self):
        t = self.cleaned_data["total_paid"]
        if t is not None and t < 0:
            raise forms.ValidationError("Can't be negative.")
        return t


class PackageForm(forms.ModelForm):
    class Meta:
        model = Package
        fields = ["name", "size", "label_cost", "pirate_ship_names", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 2}), "pirate_ship_names": forms.Textarea(attrs={"rows": 3})}


class NewProductForm(forms.ModelForm):
    class Meta:
        model = Product
        fields = ["name", "category", "listing_id"]


class ProductForm(forms.ModelForm):
    class Meta:
        model = Product
        fields = ["name", "listing_id", "category", "shipping_charged", "package", "sale_pct_override",
                  "active", "no_materials", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}


class SettingsForm(forms.ModelForm):
    FEES = ["transaction_pct", "processing_pct", "processing_fixed", "listing_fee", "offsite_ads_pct",
            "offsite_ads_cap", "share_save_pct", "sales_tax_pct"]
    OPTIONAL = ["filament_waste_pct", "electricity_rate", "printer_watts", "labour_rate"]
    SLIP = ["slip_from", "slip_coupon_title", "slip_coupon_text", "slip_footer", "slip_min_inches", "slip_max_inches",
            "slip_photos", "slip_gift_prices"]

    class Meta:
        model = ShopSettings
        fields = ["transaction_pct", "processing_pct", "processing_fixed", "listing_fee", "offsite_ads_pct",
                  "offsite_ads_cap", "share_save_pct", "sales_tax_pct",
                  "filament_waste_pct", "electricity_rate", "printer_watts", "labour_rate",
                  "slip_from", "slip_coupon_title", "slip_coupon_text", "slip_footer", "slip_min_inches", "slip_max_inches",
                  "slip_photos", "slip_gift_prices"]
        widgets = {"slip_from": forms.Textarea(attrs={"rows": 5}), "slip_footer": forms.Textarea(attrs={"rows": 2})}

    def fee_fields(self):
        return [self[f] for f in self.FEES]

    def optional_fields(self):
        return [self[f] for f in self.OPTIONAL]

    def slip_fields(self):
        return [self[f] for f in self.SLIP]
