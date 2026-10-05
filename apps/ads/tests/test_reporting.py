"""The overview numbers: totals, the zero-filled daily series, campaign states."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from apps.ads.models import AdCampaign, SpendSnapshot
from apps.ads.reporting import Totals, build_overview, minor_to_major

NOW = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)
TODAY = date(2026, 10, 5)


def _spend(account, day, spend, *, campaign="c1", adset="a1", impressions=1000, link_clicks=10):
    return SpendSnapshot.objects.create(
        ad_account=account,
        date=day,
        platform_campaign_id=campaign,
        campaign_name=f"name-{campaign}",
        platform_adset_id=adset,
        adset_name=f"name-{adset}",
        spend=Decimal(spend),
        impressions=impressions,
        clicks=99,
        link_clicks=link_clicks,
    )


def _campaign(account, platform_id="c1", **kwargs):
    return AdCampaign.objects.create(
        ad_account=account, platform_campaign_id=platform_id, name="Autumn", last_seen_at=NOW, **kwargs
    )


def test_rates_are_none_rather_than_a_division_by_zero():
    empty = Totals()
    assert (empty.ctr, empty.cpc, empty.cpm) == (None, None, None)

    totals = Totals(spend=Decimal("50"), impressions=10_000, link_clicks=200)
    assert (totals.ctr, totals.cpc, totals.cpm) == (2.0, Decimal("0.25"), Decimal("5"))


def test_budgets_convert_from_the_smallest_unit_except_for_zero_decimal_currencies():
    assert minor_to_major(2500, "CHF") == Decimal("25")
    assert minor_to_major(2500, "JPY") == Decimal("2500")
    assert minor_to_major(None, "CHF") is None


@pytest.mark.django_db
def test_totals_and_daily_series_cover_exactly_the_range(account):
    _spend(account, TODAY, "10")
    _spend(account, TODAY - timedelta(days=2), "5.50")
    _spend(account, TODAY - timedelta(days=7), "999")  # one day too old for a 7-day range

    report = build_overview(account, 7, NOW)

    assert (report.since, report.until) == (TODAY - timedelta(days=6), TODAY)
    assert report.totals.spend == Decimal("15.50")
    assert (report.totals.impressions, report.totals.link_clicks) == (2000, 20)
    assert [spend for _, spend in report.daily_spend] == [
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        Decimal("5.50"),
        Decimal("0"),
        Decimal("10"),
    ]


@pytest.mark.django_db
def test_other_accounts_spend_is_not_counted(account, connection):
    other = type(account).objects.create(connection=connection, workspace=account.workspace, platform_account_id="222")
    _spend(other, TODAY, "100")

    assert build_overview(account, 30, NOW).totals.spend == Decimal("0")


@pytest.mark.django_db
def test_campaigns_are_ranked_by_spend_with_their_ad_sets(account):
    _campaign(account, daily_budget_minor=2500, start_time=NOW - timedelta(days=10))
    _spend(account, TODAY, "10", adset="a1")
    _spend(account, TODAY, "30", adset="a2")
    _spend(account, TODAY - timedelta(days=1), "5", adset="a1")
    _spend(account, TODAY, "100", campaign="c2", adset="b1")

    first, second = build_overview(account, 30, NOW).campaigns

    assert (first.platform_campaign_id, first.totals.spend) == ("c2", Decimal("100"))
    assert (second.name, second.totals.spend) == ("Autumn", Decimal("45"))
    assert [(s.name, s.totals.spend) for s in second.adsets] == [("name-a2", Decimal("30")), ("name-a1", Decimal("15"))]
    assert (second.budget, second.budget_period, second.start) == (Decimal("25"), "day", date(2026, 9, 25))


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("campaign_kwargs", "last_spend_days_ago", "expected"),
    [
        # Meta leaves a finished campaign "ACTIVE"; only recent spend means delivering.
        ({"status": "ACTIVE"}, 0, "delivering"),
        ({"status": "ACTIVE"}, 1, "delivering"),
        ({"status": "ACTIVE"}, 5, "inactive"),
        ({"status": "PAUSED"}, 5, "paused"),
        ({"status": "ACTIVE", "stop_time": NOW - timedelta(days=3)}, 5, "ended"),
        ({"status": "PAUSED", "stop_time": NOW - timedelta(days=3)}, 5, "ended"),
        (None, 5, "removed"),
    ],
)
def test_campaign_state_comes_from_delivery_not_from_the_platform_status(
    account, campaign_kwargs, last_spend_days_ago, expected
):
    if campaign_kwargs is not None:
        _campaign(account, **campaign_kwargs)
    _spend(account, TODAY - timedelta(days=last_spend_days_ago), "10")

    (line,) = build_overview(account, 30, NOW).campaigns

    assert line.state == expected
    assert line.last_delivery == TODAY - timedelta(days=last_spend_days_ago)


@pytest.mark.django_db
def test_lifetime_budget_and_budget_on_ad_sets(account):
    _campaign(account, "c1", lifetime_budget_minor=1_500_000)
    _campaign(account, "c2")
    _spend(account, TODAY, "10", campaign="c1")
    _spend(account, TODAY, "5", campaign="c2", adset="b1")

    first, second = build_overview(account, 30, NOW).campaigns

    assert (first.budget, first.budget_period) == (Decimal("15000"), "total")
    assert second.budget is None
