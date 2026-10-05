"""Read-side queries over the synced ads data."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import Max, Sum

from .models import AdAccount, AdCampaign, SpendSnapshot
from .sync import account_today

# Currencies Meta budgets in whole units; every other currency is in hundredths.
ZERO_DECIMAL_CURRENCIES = frozenset(
    {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"},
)

# A campaign counts as delivering if it spent today or yesterday. The platform's
# own status cannot answer this: a campaign stays "ACTIVE" for years after its
# ad sets have ended.
DELIVERING_WINDOW_DAYS = 2


def minor_to_major(amount: int | None, currency: str) -> Decimal | None:
    """Convert a budget from the currency's smallest unit to whole units."""
    if amount is None:
        return None
    return Decimal(amount) if currency.upper() in ZERO_DECIMAL_CURRENCIES else Decimal(amount) / 100


@dataclass
class Totals:
    spend: Decimal = Decimal("0")
    impressions: int = 0
    link_clicks: int = 0

    @property
    def ctr(self) -> float | None:
        """Link click-through rate in percent."""
        return self.link_clicks / self.impressions * 100 if self.impressions else None

    @property
    def cpc(self) -> Decimal | None:
        """Cost per link click."""
        return self.spend / self.link_clicks if self.link_clicks else None

    @property
    def cpm(self) -> Decimal | None:
        return self.spend / self.impressions * 1000 if self.impressions else None


@dataclass
class AdSetLine:
    name: str
    totals: Totals


@dataclass
class CampaignLine:
    platform_campaign_id: str
    name: str
    totals: Totals
    # "delivering", "paused", "ended", "scheduled", "inactive", or "removed"
    # when the platform no longer lists the campaign.
    state: str = "inactive"
    budget: Decimal | None = None
    budget_period: str = ""
    start: date | None = None
    stop: date | None = None
    last_delivery: date | None = None
    adsets: list[AdSetLine] = field(default_factory=list)


@dataclass
class Overview:
    since: date
    until: date
    totals: Totals
    # One entry per day in the range, zero-filled, oldest first.
    daily_spend: list[tuple[date, Decimal]]
    campaigns: list[CampaignLine]


def _totals(row: dict) -> Totals:
    return Totals(
        spend=row.get("spend") or Decimal("0"),
        impressions=row.get("impressions") or 0,
        link_clicks=row.get("link_clicks") or 0,
    )


_SUMS = {"spend": Sum("spend"), "impressions": Sum("impressions"), "link_clicks": Sum("link_clicks")}


def _campaign_state(campaign: AdCampaign | None, last_delivery: date | None, today: date, now: datetime) -> str:
    if last_delivery and (today - last_delivery).days < DELIVERING_WINDOW_DAYS:
        return "delivering"
    if campaign is None:
        return "removed"
    if campaign.stop_time and campaign.stop_time <= now:
        return "ended"
    if campaign.status == "PAUSED":
        return "paused"
    if campaign.start_time and campaign.start_time > now:
        return "scheduled"
    return "inactive"


def build_overview(account: AdAccount, days: int, now: datetime) -> Overview:
    """Spend for the last ``days`` days of one ad account, by day and by campaign."""
    today = account_today(account, now)
    since = today - timedelta(days=days - 1)
    in_range = SpendSnapshot.objects.filter(ad_account=account, date__gte=since, date__lte=today)

    by_day = dict(in_range.values_list("date").annotate(total=Sum("spend")))
    daily_spend = [(day, by_day.get(day, Decimal("0"))) for day in (since + timedelta(days=i) for i in range(days))]

    adsets: dict[str, list[AdSetLine]] = {}
    for row in (
        in_range.values("platform_campaign_id", "platform_adset_id")
        .annotate(name=Max("adset_name"), **_SUMS)
        .order_by("-spend")
    ):
        adsets.setdefault(row["platform_campaign_id"], []).append(
            AdSetLine(name=row["name"] or row["platform_adset_id"], totals=_totals(row))
        )

    known = {c.platform_campaign_id: c for c in AdCampaign.objects.filter(ad_account=account)}
    # Last delivery ever, not just in range, so "delivering" does not depend on
    # which range is being looked at.
    last_delivery = dict(
        SpendSnapshot.objects.filter(ad_account=account, platform_campaign_id__in=adsets, spend__gt=0)
        .values_list("platform_campaign_id")
        .annotate(last=Max("date"))
    )

    campaigns = []
    for row in in_range.values("platform_campaign_id").annotate(name=Max("campaign_name"), **_SUMS).order_by("-spend"):
        campaign_id = row["platform_campaign_id"]
        campaign = known.get(campaign_id)
        line = CampaignLine(
            platform_campaign_id=campaign_id,
            name=(campaign.name if campaign else "") or row["name"] or campaign_id,
            totals=_totals(row),
            state=_campaign_state(campaign, last_delivery.get(campaign_id), today, now),
            last_delivery=last_delivery.get(campaign_id),
            adsets=adsets.get(campaign_id, []),
        )
        if campaign:
            if campaign.daily_budget_minor:
                line.budget, line.budget_period = minor_to_major(campaign.daily_budget_minor, account.currency), "day"
            elif campaign.lifetime_budget_minor:
                line.budget, line.budget_period = (
                    minor_to_major(campaign.lifetime_budget_minor, account.currency),
                    "total",
                )
            line.start = campaign.start_time.date() if campaign.start_time else None
            line.stop = campaign.stop_time.date() if campaign.stop_time else None
        campaigns.append(line)

    return Overview(
        since=since,
        until=today,
        totals=_totals(in_range.aggregate(**_SUMS)),
        daily_spend=daily_spend,
        campaigns=campaigns,
    )
