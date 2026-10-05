"""Background tasks for the ads module."""

import logging

from background_task import background

logger = logging.getLogger(__name__)

# Registered on this interval by apps.ads.apps. Hourly: spend moves through the
# day, and each cycle costs two calls per assigned account against an hourly
# budget that is small on the limited access tier.
ADS_SYNC_INTERVAL_SECONDS = 60 * 60


@background(schedule=0)
def run_ads_sync_cycle():
    """Mirror campaigns and daily spend for every assigned ad account."""
    from apps.ads.sync import sync_assigned_accounts

    results = sync_assigned_accounts()
    failed = sum(1 for r in results if r.error)
    if results:
        logger.info("Ads sync cycle completed - %d account(s), %d failed", len(results), failed)
