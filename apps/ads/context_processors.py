"""Template context for the ads module."""

from django.conf import settings


def ads_flag(request):
    """Expose whether the sidebar should offer the Ads page to this user."""
    enabled = getattr(settings, "ADS_ENABLED", False)
    membership = getattr(request, "workspace_membership", None)
    return {
        "ADS_ENABLED": enabled,
        "can_view_ads": bool(enabled and membership and membership.effective_permissions.get("view_ads", False)),
    }
