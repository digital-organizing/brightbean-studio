"""Template filters for the ads pages."""

from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


# Swiss grouping: 140’000.00. The agency's plans and clients read amounts this way.
GROUP_SEPARATOR = "’"


@register.filter
def money(value, currency: str = "") -> str:
    """Format an amount the Swiss way: ``CHF 14’999.26``. A dash for None."""
    if value is None or value == "":
        return "–"
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return "–"
    text = f"{amount:,.2f}".replace(",", GROUP_SEPARATOR)
    return f"{currency} {text}".strip()


@register.filter
def count(value) -> str:
    """Format a whole number the Swiss way: ``120’000``."""
    try:
        return f"{int(value):,}".replace(",", GROUP_SEPARATOR)
    except (TypeError, ValueError):
        return "–"
