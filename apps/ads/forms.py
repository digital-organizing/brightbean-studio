from django import forms

from .models import AdPlan

# Meta's special ad categories. A campaign in one of them is declared as such
# and loses some targeting; it must also name its country.
SPECIAL_AD_CATEGORIES = {
    "ISSUES_ELECTIONS_POLITICS": "Social issues, elections or politics",
    "HOUSING": "Housing",
    "EMPLOYMENT": "Employment",
    "FINANCIAL_PRODUCTS_SERVICES": "Financial products and services",
    "ONLINE_GAMBLING_AND_GAMING": "Online gambling and gaming",
}


class AdPlanForm(forms.ModelForm):
    special_ad_categories = forms.MultipleChoiceField(
        label="Special ad categories",
        required=False,
        choices=list(SPECIAL_AD_CATEGORIES.items()),
        widget=forms.CheckboxSelectMultiple,
        help_text="Declared on every campaign pushed from this plan, as Meta requires for these subjects.",
    )

    class Meta:
        model = AdPlan
        fields = [
            "name",
            "goal",
            "currency",
            "total_budget",
            "vat_rate",
            "start_date",
            "end_date",
            "campaign_prefix",
            "special_ad_categories",
            "notes",
        ]
        labels = {"total_budget": "Budget (excl. VAT)", "vat_rate": "VAT %", "campaign_prefix": "Campaign name prefix"}
        help_texts = {
            "campaign_prefix": "Put before a line's name to name its campaign on the platform, such as 2025_mietpreisinitiative_."
        }
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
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


# The languages a plan can name a page of its own for (``apps.ads.plans.LANGUAGES``).
PAGE_LANGUAGES = {"de": "DE", "fr": "FR", "it": "IT", "en": "EN", "rm": "RM"}


class AdPlanSettingsForm(AdPlanForm):
    """The plan's settings dialog: the plan itself, and what its ads run as.

    A campaign usually runs as one Facebook page, with the Instagram account
    that belongs to it. Where a client has a page per language (a German, a
    French and an Italian one), each language names its own and the others
    fall back to the plan's.
    """

    PAGE_HELP = "The page's ID, a number. Start typing to pick from the pages you can advertise for."
    INSTAGRAM_HELP = (
        "The ID of the Instagram account the ads also run as. Filled in when its page is picked; "
        "empty for Facebook only."
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        saved = self.instance if self.instance and self.instance.pk else None
        for code, label in [("", ""), *PAGE_LANGUAGES.items()]:
            for kind, title, help_text in (
                ("page", "Facebook page" if not code else f"Page for {label}", self.PAGE_HELP),
                ("instagram", "Instagram account" if not code else f"Instagram for {label}", self.INSTAGRAM_HELP),
            ):
                name = f"{kind}_{code}" if code else kind
                self.fields[name] = forms.CharField(label=title, required=False, max_length=30, help_text=help_text)
                stored = ((saved.pages if kind == "page" else saved.instagram_accounts) or {}) if saved else {}
                self.initial.setdefault(name, stored.get(code, ""))
        # They follow the special categories, before the notes.
        own = self._page_fields()
        self.order_fields([*[name for name in self.fields if name not in own and name != "notes"], *own, "notes"])

    def _page_fields(self) -> list[str]:
        """Page and Instagram field names, each page followed by its Instagram account."""
        return [f"{kind}_{code}" if code else kind for code in ["", *PAGE_LANGUAGES] for kind in ("page", "instagram")]

    def clean(self):
        cleaned = super().clean()
        for name in self._page_fields():
            value = (cleaned.get(name) or "").strip()
            if value and not value.isdigit():
                self.add_error(name, "Enter the ID, which is a number.")
            cleaned[name] = value
        return cleaned

    def save(self, commit=True):
        for kind, target in (("page", "pages"), ("instagram", "instagram_accounts")):
            chosen = {}
            for name in self._page_fields():
                own_kind, _, code = name.partition("_")
                if own_kind == kind and self.cleaned_data.get(name):
                    chosen[code] = self.cleaned_data[name]
            setattr(self.instance, target, chosen)
        return super().save(commit)
