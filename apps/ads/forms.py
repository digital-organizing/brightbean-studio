from django import forms

from .models import AdPlan


class AdPlanForm(forms.ModelForm):
    class Meta:
        model = AdPlan
        fields = ["name", "goal", "currency", "total_budget", "vat_rate", "start_date", "end_date"]
        labels = {"total_budget": "Budget (excl. VAT)", "vat_rate": "VAT %"}
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
        }

    def clean_currency(self):
        currency = self.cleaned_data["currency"].strip().upper()
        if not (len(currency) == 3 and currency.isalpha()):
            raise forms.ValidationError("Use a three-letter currency code, such as CHF.")
        return currency

    def clean_total_budget(self):
        budget = self.cleaned_data.get("total_budget")
        if budget is not None and budget < 0:
            raise forms.ValidationError("Enter an amount of zero or more.")
        return budget

    def clean_vat_rate(self):
        rate = self.cleaned_data.get("vat_rate")
        if rate is not None and not 0 <= rate <= 100:
            raise forms.ValidationError("Enter a percentage between 0 and 100.")
        return rate

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("start_date"), cleaned.get("end_date")
        if start and end and end < start:
            self.add_error("end_date", "The end date is before the start date.")
        return cleaned
