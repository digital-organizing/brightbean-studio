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

    # The same hourly beat reminds client contacts who have left an ad waiting.
    from apps.ads.review import remind_waiting_approvers

    try:
        reminded = remind_waiting_approvers()
    except Exception:
        logger.exception("Could not send creative approval reminders")
    else:
        if reminded:
            logger.info("Reminded %d client contact(s) of creatives waiting for approval", reminded)

    from apps.ads.connect import remind_expiring

    try:
        remind_expiring()
    except Exception:
        logger.exception("Could not send Meta connection expiry reminders")
