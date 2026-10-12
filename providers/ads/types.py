"""Data types shared by the ad platform clients."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

# Currencies without a smaller unit: an amount in "minor units" is the amount itself.
ZERO_DECIMAL_CURRENCIES = frozenset(
    {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"},
)


@dataclass
class AdsTokenInfo:
    """What a platform says about a token when asked directly."""

    is_valid: bool
    # The platform's own word for it ("SYSTEM_USER", "USER"), kept verbatim.
    token_type: str = ""
    app_id: str = ""
    subject_id: str = ""
    scopes: set[str] = field(default_factory=set)
    # None means the token does not expire.
    expires_at: datetime | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class AdAccountInfo:
    """An ad account a token can reach."""

    platform_id: str
    name: str = ""
    currency: str = ""
    timezone_name: str = ""
    status: str = ""
    business_id: str = ""
    business_name: str = ""
    # The account-level spending limit as the platform reports it, or "" when
    # there is none. Not parsed: platforms disagree on the unit.
    spend_cap: str = ""
    raw: dict = field(default_factory=dict)


@dataclass
class AdAccountProbe:
    """Result of one cheap read against an ad account."""

    # The API access tier the platform reports for our app on this account, or
    # "" when the response did not say.
    access_tier: str = ""
    usage_pct: float | None = None


@dataclass
class CampaignInfo:
    """A campaign as the platform currently describes it."""

    platform_id: str
    name: str = ""
    objective: str = ""
    # The delivery status after the platform has applied everything above the
    # campaign (account disabled, in review, ...), in the platform's own words.
    status: str = ""
    # Budgets in the currency's smallest unit, None when not set at this level.
    daily_budget_minor: int | None = None
    lifetime_budget_minor: int | None = None
    start_time: datetime | None = None
    stop_time: datetime | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class SpendRow:
    """One ad set's delivery on one day, in the ad account's timezone and currency."""

    date: date
    campaign_id: str
    adset_id: str
    campaign_name: str = ""
    adset_name: str = ""
    spend: Decimal = Decimal("0")
    impressions: int = 0
    # Every click on the ad, including reactions, comments and profile visits.
    clicks: int = 0
    # Clicks that went to the ad's destination; what reporting usually means.
    link_clicks: int = 0
