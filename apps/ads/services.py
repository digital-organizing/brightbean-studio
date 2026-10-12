"""Ads module services."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from apps.credentials.models import resolve_platform_credentials
from providers.ads import get_ads_provider
from providers.ads.base import AdsProvider
from providers.ads.types import AdAccountInfo, AdsTokenInfo

from .models import AdAccount, AdConnection, AdPlatform

# Which organic platform's app credentials each ad platform runs on. Ads reuse
# them instead of adding entries to ``PlatformCredential.Platform``, because
# that enum is the list of connectable *social* accounts.
# Google Ads has none: its connection, a service account key, is all it needs.
CREDENTIAL_PLATFORM = {
    AdPlatform.META: "facebook",
}


def get_ads_provider_for_org(platform: str, org_id) -> AdsProvider:
    """Build the ads client for ``platform`` with the org's app credentials, where the platform has any."""
    app = CREDENTIAL_PLATFORM.get(AdPlatform(platform))
    return get_ads_provider(platform, resolve_platform_credentials(app, org_id) if app else {})


@transaction.atomic
def save_connection(
    *,
    organization,
    platform: str,
    access_token: str,
    token_info: AdsTokenInfo,
    accounts: list[AdAccountInfo],
    access_tiers: dict[str, str] | None = None,
    label: str = "",
    user=None,
) -> AdConnection:
    """Store a checked token and the ad accounts it reaches.

    Idempotent per (organization, platform, token subject): saving again
    replaces the token and refreshes the account list. Workspace assignments on
    existing accounts are kept, and accounts the token no longer reaches are
    left in place rather than deleted.
    """
    access_tiers = access_tiers or {}
    defaults = {
        "access_token": access_token,
        "token_type": token_info.token_type,
        "token_expires_at": token_info.expires_at,
        "scopes": sorted(token_info.scopes),
        "status": AdConnection.Status.CONNECTED,
        "last_checked_at": timezone.now(),
        "last_error": "",
    }
    if label:
        defaults["label"] = label
    connection, _ = AdConnection.objects.update_or_create(
        organization=organization,
        platform=platform,
        subject_id=token_info.subject_id,
        defaults=defaults,
        create_defaults={**defaults, "created_by": user},
    )

    for info in accounts:
        account_defaults = {
            "name": info.name,
            "currency": info.currency,
            "timezone_name": info.timezone_name,
            "status": info.status,
            "business_id": info.business_id,
            "business_name": info.business_name,
        }
        if info.platform_id in access_tiers:
            account_defaults["access_tier"] = access_tiers[info.platform_id]
        AdAccount.objects.update_or_create(
            connection=connection,
            platform_account_id=info.platform_id,
            defaults=account_defaults,
        )
    return connection
