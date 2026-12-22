from django import forms
from django.forms import inlineformset_factory

from .models import BusinessSettings, Client, Invoice, LineItem


class BootstrapMixin:
    """Add Bootstrap classes to every widget so templates stay simple."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                css = "form-check-input"
            elif isinstance(widget, forms.Select):
                css = "form-select"
            else:
                css = "form-control"
            widget.attrs["class"] = f"{widget.attrs.get('class', '')} {css}".strip()


class ClientForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Client
        fields = ["name", "email", "phone", "kra_pin", "address"]
        widgets = {"address": forms.Textarea(attrs={"rows": 2})}


class InvoiceForm(BootstrapMixin, forms.ModelForm):
    save_as_draft = forms.BooleanField(
        required=False, label="Save as draft (not shared yet)",
        help_text="Unchecked invoices are unpaid and can be shared with the client.",
    )

    class Meta:
        model = Invoice
        fields = ["client", "issue_date", "due_date", "tax_rate", "discount", "notes"]
        widgets = {
            "issue_date": forms.DateInput(attrs={"type": "date"}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # New invoices are issued (shareable) by default. Existing drafts stay drafts until issued.
        self.fields["save_as_draft"].initial = bool(self.instance.pk) and self.instance.status == Invoice.Status.DRAFT
        self.fields["client"].queryset = Client.objects.all()

    def clean(self):
        data = super().clean()
        if data.get("issue_date") and data.get("due_date") and data["due_date"] < data["issue_date"]:
            self.add_error("due_date", "Due date cannot be before the issue date.")
        return data


class LineItemForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = LineItem
        fields = ["description", "quantity", "unit_price"]
        widgets = {
            "description": forms.TextInput(attrs={"placeholder": "Service or product"}),
            "quantity": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "unit_price": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            # Model defaults would make a blank spare row look "changed" and fail validation.
            self.initial["quantity"] = None
            self.initial["unit_price"] = None

    def clean_quantity(self):
        qty = self.cleaned_data.get("quantity")
        if qty is not None and qty <= 0:
            raise forms.ValidationError("Quantity must be greater than zero.")
        return qty

    def clean_unit_price(self):
        price = self.cleaned_data.get("unit_price")
        if price is not None and price < 0:
            raise forms.ValidationError("Price cannot be negative.")
        return price


LineItemFormSet = inlineformset_factory(
    Invoice,
    LineItem,
    form=LineItemForm,
    extra=1,
    min_num=1,
    validate_min=True,
    can_delete=True,
)


class BusinessSettingsForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = BusinessSettings
        fields = [
            "business_name", "email", "phone", "kra_pin", "logo", "signature",
            "kes_per_usd", "show_mpesa", "show_paypal", "paypal_email",
        ]
