"""Ad platform clients.

Kept apart from the organic ``PROVIDER_REGISTRY``: that registry is keyed by
``PlatformCredential.Platform`` and everything in it can publish a post, which
an ad platform cannot.
"""

from __future__ import annotations

from .base import AdsProvider
from .google import GoogleAdsProvider
from .meta import MetaAdsProvider

ADS_PROVIDER_REGISTRY: dict[str, type[AdsProvider]] = {
    "meta": MetaAdsProvider,
    "google": GoogleAdsProvider,
}


def get_ads_provider(platform: str, credentials: dict | None = None) -> AdsProvider:
    """Instantiate the ads client for ``platform`` with app-level credentials."""
    provider_cls = ADS_PROVIDER_REGISTRY.get(platform)
    if provider_cls is None:
        raise ValueError(f"No ads provider registered for platform: {platform}")
    return provider_cls(credentials=credentials)
