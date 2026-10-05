"""Template filters for the ads pages."""

from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def money(value, currency: str = "") -> str:
    """Format an amount with thousands separators: ``CHF 14,999.26``. Empty for None."""
    if value is None or value == "":
        return "–"
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return "–"
    text = f"{amount:,.2f}"
    return f"{currency} {text}".strip()
