"""Read-only sync: mirror campaigns and daily spend for assigned ad accounts."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import transaction
from django.utils import timezone

from providers.ads.base import AdsProvider
from providers.exceptions import ProviderError, TokenExpiredError

from .models import AdAccount, AdCampaign, AdConnection, SpendSnapshot
from .services import get_ads_provider_for_org

logger = logging.getLogger(__name__)

# How far back the first sync of an account reaches.
BACKFILL_DAYS = 90
# How many trailing days every later sync re-reads. Platforms restate recent
# days as attribution and invalid-click filtering settle, so yesterday's number
# is not final yesterday.
RESTATE_DAYS = 7


@dataclass
class SyncResult:
    account: AdAccount
    campaigns: int = 0
    spend_rows: int = 0
    since: date | None = None
    until: date | None = None
    error: str = ""


def account_today(account: AdAccount, now: datetime | None = None) -> date:
    """Today's date where the ad account lives; spend is reported in that timezone."""
    now = now or timezone.now()
    try:
        return now.astimezone(ZoneInfo(account.timezone_name)).date()
    except (ZoneInfoNotFoundError, ValueError):
        return now.date()


def sync_ad_account(
    account: AdAccount,
    *,
    provider: AdsProvider | None = None,
    days: int | None = None,
    now: datetime | None = None,
) -> SyncResult:
    """Pull campaigns and daily spend for one account. Raises ``ProviderError``."""
    now = now or timezone.now()
    connection = account.connection
    provider = provider or get_ads_provider_for_org(connection.platform, connection.organization_id)
    token = connection.access_token

    if days is None:
        days = BACKFILL_DAYS if account.last_synced_at is None else RESTATE_DAYS
    until = account_today(account, now)
    since = until - timedelta(days=days - 1)

    campaigns = provider.list_campaigns(token, account.platform_account_id)
    spend = provider.get_daily_spend(token, account.platform_account_id, since, until)

    with transaction.atomic():
        AdCampaign.objects.bulk_create(
            [
                AdCampaign(
                    ad_account=account,
                    platform_campaign_id=c.platform_id,
                    name=c.name,
                    objective=c.objective,
                    status=c.status,
                    daily_budget_minor=c.daily_budget_minor,
                    lifetime_budget_minor=c.lifetime_budget_minor,
                    start_time=c.start_time,
                    stop_time=c.stop_time,
                    last_seen_at=now,
                )
                for c in campaigns
            ],
            update_conflicts=True,
            unique_fields=["ad_account", "platform_campaign_id"],
            update_fields=[
                "name",
                "objective",
                "status",
                "daily_budget_minor",
                "lifetime_budget_minor",
                "start_time",
                "stop_time",
                "last_seen_at",
            ],
        )
        SpendSnapshot.objects.bulk_create(
            [
                SpendSnapshot(
                    ad_account=account,
                    date=row.date,
                    platform_campaign_id=row.campaign_id,
                    campaign_name=row.campaign_name,
                    platform_adset_id=row.adset_id,
                    adset_name=row.adset_name,
                    spend=row.spend,
                    impressions=row.impressions,
                    clicks=row.clicks,
                    link_clicks=row.link_clicks,
                    updated_at=now,
                )
                for row in spend
            ],
            update_conflicts=True,
            unique_fields=["ad_account", "date", "platform_adset_id"],
            update_fields=[
                "platform_campaign_id",
                "campaign_name",
                "adset_name",
                "spend",
                "impressions",
                "clicks",
                "link_clicks",
                "updated_at",
            ],
        )
        account.last_synced_at = now
        account.last_sync_error = ""
        account.save(update_fields=["last_synced_at", "last_sync_error", "updated_at"])

    return SyncResult(account=account, campaigns=len(campaigns), spend_rows=len(spend), since=since, until=until)


def sync_assigned_accounts(*, account_ids: list[str] | None = None, days: int | None = None) -> list[SyncResult]:
    """Sync every ad account that is assigned to a workspace.

    Unassigned accounts are never read: a token usually reaches more accounts
    than the tool has any business looking at. One account's failure is
    recorded on it and does not stop the others.
    """
    accounts = AdAccount.objects.filter(
        workspace__isnull=False,
        connection__status=AdConnection.Status.CONNECTED,
    ).select_related("connection")
    if account_ids:
        accounts = accounts.filter(platform_account_id__in=account_ids)

    results = []
    dead_connections: set = set()
    for account in accounts.order_by("name"):
        if account.connection_id in dead_connections:
            continue
        try:
            results.append(sync_ad_account(account, days=days))
        except TokenExpiredError as exc:
            # The token is gone for every account behind it; stop spending calls on it.
            dead_connections.add(account.connection_id)
            connection = account.connection
            connection.status = AdConnection.Status.ERROR
            connection.last_error = str(exc)
            connection.last_checked_at = timezone.now()
            connection.save(update_fields=["status", "last_error", "last_checked_at", "updated_at"])
            logger.error("Ads sync: token rejected for connection %s", connection.id)
            results.append(_record_failure(account, exc))
        except ProviderError as exc:
            logger.warning("Ads sync failed for ad account %s: %s", account.platform_account_id, type(exc).__name__)
            results.append(_record_failure(account, exc))
    return results


def _record_failure(account: AdAccount, exc: Exception) -> SyncResult:
    account.last_sync_error = str(exc)
    account.save(update_fields=["last_sync_error", "updated_at"])
    return SyncResult(account=account, error=str(exc))
