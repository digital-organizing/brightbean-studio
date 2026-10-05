"""The read-only sync: what it reads, what it stores, how it fails."""

from datetime import UTC, date, datetime
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.ads.models import AdAccount, AdCampaign, AdConnection, SpendSnapshot
from apps.ads.sync import BACKFILL_DAYS, RESTATE_DAYS, account_today, sync_ad_account, sync_assigned_accounts
from providers.ads.meta import MetaAdsProvider
from providers.ads.types import CampaignInfo, SpendRow
from providers.exceptions import APIError, TokenExpiredError

NOW = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)


class FakeMeta(MetaAdsProvider):
    def __init__(self, *, campaigns=None, spend=None, errors=None):
        super().__init__({"app_id": "app-1", "app_secret": "shh"})
        self.campaigns = campaigns or []
        self.spend = spend or []
        self.errors = errors or {}
        self.spend_calls = []

    def list_campaigns(self, access_token, account_id):
        if account_id in self.errors:
            raise self.errors[account_id]
        return self.campaigns

    def get_daily_spend(self, access_token, account_id, since, until):
        self.spend_calls.append((account_id, since, until))
        return self.spend


def _row(day, spend, adset="a1"):
    return SpendRow(
        date=day,
        campaign_id="c1",
        campaign_name="Autumn",
        adset_id=adset,
        adset_name="Zurich",
        spend=Decimal(spend),
        clicks=20,
        link_clicks=8,
    )


def _sync_all(provider, **kwargs):
    with patch("apps.ads.sync.get_ads_provider_for_org", return_value=provider):
        return sync_assigned_accounts(**kwargs)


@pytest.mark.django_db
def test_first_sync_backfills_then_later_syncs_reread_only_recent_days(account):
    provider = FakeMeta()

    first = sync_ad_account(account, provider=provider, now=NOW)
    second = sync_ad_account(account, provider=provider, now=NOW)

    assert (first.until - first.since).days == BACKFILL_DAYS - 1
    assert (second.until - second.since).days == RESTATE_DAYS - 1
    assert first.until == second.until == date(2026, 10, 5)
    assert account.last_synced_at == NOW


@pytest.mark.django_db
def test_today_is_the_ad_accounts_day_not_utc(account):
    """Spend is reported in the account's timezone; 23:30 UTC is already tomorrow in Zurich."""
    late = datetime(2026, 10, 5, 23, 30, tzinfo=UTC)

    assert account_today(account, late) == date(2026, 10, 6)
    account.timezone_name = "Not/AZone"
    assert account_today(account, late) == date(2026, 10, 5)


@pytest.mark.django_db
def test_campaigns_and_spend_are_stored_and_restated_in_place(account):
    campaign = CampaignInfo(platform_id="c1", name="Autumn", status="ACTIVE", daily_budget_minor=2500)
    sync_ad_account(
        account,
        provider=FakeMeta(campaigns=[campaign], spend=[_row(date(2026, 10, 3), "10.00"), _row(date(2026, 10, 4), "5")]),
        now=NOW,
    )

    # Meta restates the 4th and the campaign was renamed and paused.
    campaign = CampaignInfo(platform_id="c1", name="Autumn v2", status="PAUSED", daily_budget_minor=2500)
    sync_ad_account(account, provider=FakeMeta(campaigns=[campaign], spend=[_row(date(2026, 10, 4), "6.50")]), now=NOW)

    stored = AdCampaign.objects.get()
    assert (stored.name, stored.status, stored.daily_budget_minor) == ("Autumn v2", "PAUSED", 2500)
    assert list(SpendSnapshot.objects.order_by("date").values_list("date", "spend", "clicks", "link_clicks")) == [
        (date(2026, 10, 3), Decimal("10.00"), 20, 8),
        (date(2026, 10, 4), Decimal("6.50"), 20, 8),
    ]


@pytest.mark.django_db
def test_a_campaign_no_longer_listed_keeps_its_row_and_its_spend(account):
    campaign = CampaignInfo(platform_id="c1", name="Autumn")
    sync_ad_account(account, provider=FakeMeta(campaigns=[campaign], spend=[_row(date(2026, 10, 3), "10")]), now=NOW)

    later = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
    sync_ad_account(account, provider=FakeMeta(), now=later)

    assert AdCampaign.objects.get().last_seen_at == NOW
    assert SpendSnapshot.objects.count() == 1


@pytest.mark.django_db
def test_only_assigned_accounts_on_a_working_connection_are_read(account, connection, organization):
    AdAccount.objects.create(connection=connection, platform_account_id="unassigned")
    broken = AdConnection.objects.create(
        organization=organization, platform="meta", subject_id="other", access_token="x", status="error"
    )
    AdAccount.objects.create(connection=broken, workspace=account.workspace, platform_account_id="behind-broken")
    provider = FakeMeta()

    results = _sync_all(provider)

    assert [r.account for r in results] == [account]
    assert [call[0] for call in provider.spend_calls] == ["111"]


@pytest.mark.django_db
def test_one_accounts_failure_is_recorded_and_does_not_stop_the_others(account, connection):
    other = AdAccount.objects.create(
        connection=connection, workspace=account.workspace, platform_account_id="222", name="B"
    )
    provider = FakeMeta(errors={"111": APIError("no access to this account")})

    failed, succeeded = _sync_all(provider)

    assert (failed.account, succeeded.account) == (account, other)
    account.refresh_from_db()
    other.refresh_from_db()
    assert "no access" in account.last_sync_error and account.last_synced_at is None
    assert other.last_sync_error == "" and other.last_synced_at is not None
    connection.refresh_from_db()
    assert connection.status == AdConnection.Status.CONNECTED


@pytest.mark.django_db
def test_a_rejected_token_marks_the_connection_and_spares_its_other_accounts(account, connection):
    AdAccount.objects.create(connection=connection, workspace=account.workspace, platform_account_id="222", name="B")
    provider = FakeMeta(errors={"111": TokenExpiredError("token revoked"), "222": AssertionError("must not be read")})

    results = _sync_all(provider)

    assert [r.account for r in results] == [account]
    connection.refresh_from_db()
    assert connection.status == AdConnection.Status.ERROR and "revoked" in connection.last_error
    # And the next cycle leaves the dead connection alone.
    assert _sync_all(provider) == []


@pytest.mark.django_db
def test_sync_command_reports_and_fails_on_errors(account):
    out = StringIO()
    with patch("apps.ads.sync.get_ads_provider_for_org", return_value=FakeMeta(spend=[_row(date(2026, 10, 3), "1")])):
        call_command("sync_ads", "--account", "act_111", "--days", "3", stdout=out)
    assert "1 spend row(s)" in out.getvalue()

    with (
        patch("apps.ads.sync.get_ads_provider_for_org", return_value=FakeMeta(errors={"111": APIError("boom")})),
        pytest.raises(CommandError, match="failed to sync"),
    ):
        call_command("sync_ads", stdout=StringIO())

    with pytest.raises(CommandError, match="No assigned"):
        call_command("sync_ads", "--account", "999", stdout=StringIO())


def test_the_sync_cycle_is_registered_as_a_recurring_task(db):
    from background_task.models import Task

    assert Task.objects.filter(verbose_name="run_ads_sync_cycle").count() == 1
