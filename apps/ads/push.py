"""Putting a plan line on the ad platform, and keeping it in step with the plan.

A line is one campaign, each of its languages an ad set, and each approved
creative an ad in the ad set of its language. The first push creates them;
every later push changes what differs and adds what is new (a language, a
creative approved since). ``pull`` goes the other way and takes over what was
changed in the ads manager.

Everything is created paused, only in an ad account that was switched on for
writing, and only for a workspace's own account. ``build`` works out what a
push would do and what stands in the way; nothing reaches the platform until
``execute``. A push never changes whether something is running or paused.

That is Meta. A line whose ad account is on Google Ads has no ad sets to split
by language and becomes one campaign per language instead: ``push_google``,
which the functions here hand such a line to.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from providers.exceptions import ProviderError

from . import connect, plans, push_google
from .forms import SPECIAL_AD_CATEGORIES
from .models import AdCampaign, AdCreativeVersion, AdPlanRow, AdPlanRowCreative, AdPlatform, AdPushLog
from .reporting import ZERO_DECIMAL_CURRENCIES, minor_to_major
from .services import get_ads_provider_for_org

# Meta's special ad categories (``apps.ads.forms.SPECIAL_AD_CATEGORIES``): a
# campaign in one of them is declared as such, and must name its country.
# The agency's campaigns run in Switzerland.
COUNTRY = "CH"

# Meta's locale ids for the languages a line can run in. An ad set is aimed
# at a language by these, as the agency's own campaigns are.
LOCALES = {"de": [5], "fr": [9, 44], "it": [10], "en": [6, 24]}
LANGUAGE_LETTER = {"de": "d", "fr": "f", "it": "i", "en": "e", "rm": "r"}

# What an ad set optimises for, by the campaign's objective. An objective that
# is missing here needs something the push does not have yet (a pixel, an
# app), so its ad sets are left to the ads manager.
ADSET_BY_OBJECTIVE = {
    "OUTCOME_AWARENESS": {"optimization_goal": "REACH", "billing_event": "IMPRESSIONS"},
    "OUTCOME_TRAFFIC": {"optimization_goal": "LINK_CLICKS", "billing_event": "IMPRESSIONS"},
    # Lead ads with the form on Facebook itself, as the agency runs them. The
    # form is chosen on the ad, in Ads Manager.
    "OUTCOME_LEADS": {
        "optimization_goal": "LEAD_GENERATION",
        "billing_event": "IMPRESSIONS",
        "destination_type": "ON_AD",
    },
}
# Objectives whose ad sets name the page they collect for.
ADSET_NEEDS_PAGE = {"OUTCOME_LEADS"}
ADSET_NEEDS = {
    "OUTCOME_ENGAGEMENT": "a Facebook page to engage with",
    "OUTCOME_SALES": "a pixel that reports the sales",
    "OUTCOME_APP_PROMOTION": "an app",
}
# Objectives whose ads are a picture with a link, which is all the push can build.
ADS_FOR_OBJECTIVE = {"OUTCOME_AWARENESS", "OUTCOME_TRAFFIC"}

# Where a picture of each shape is shown when a creative has both.
STORY_PLACEMENTS = {
    "publisher_platforms": ["facebook", "instagram"],
    "facebook_positions": ["story", "facebook_reels"],
    "instagram_positions": ["story", "reels"],
}

_LANGUAGE_SUFFIX = re.compile(r"_[dfier]{1,5}$")
CREATE, UPDATE, KEEP = "create", "update", "keep"


class PushError(ValueError):
    """A push that cannot be done or did not go through; the message is for the planner."""


@dataclass
class PushPlan:
    row: AdPlanRow
    platform: str = "meta"
    # On Google Ads, one campaign per language instead of ad sets:
    # {"language", "payload", "action", "id", "changes", "update", "amount"}.
    campaigns: list[dict] = field(default_factory=list)
    campaign: dict = field(default_factory=dict)
    # What happens to the campaign: created, changed, or left as it is.
    campaign_action: str = CREATE
    campaign_changes: list[str] = field(default_factory=list)
    # One per language: {"language", "payload", "action", "id", "changes"}.
    adsets: list[dict] = field(default_factory=list)
    # One per creative and language that gets an ad: {"language", "creative", "version", "name", "action"}.
    ads: list[dict] = field(default_factory=list)
    # Creatives on the line that get no ad yet, and why: {"language", "creative", "reason"}.
    not_ready: list[dict] = field(default_factory=list)
    # What stands in the way. A plan with blockers is never executed.
    blockers: list[str] = field(default_factory=list)
    # Things to know that do not stop the push.
    notes: list[str] = field(default_factory=list)
    # Why the campaign comes without ad sets, when it does.
    no_adsets: str = ""
    # The campaign an earlier push of this line made, when there is one.
    existing_campaign: str = ""

    @property
    def work(self) -> bool:
        """Whether a push would create or change anything."""
        return (
            (self.campaign_action != KEEP and self.platform == "meta")
            or any(entry["action"] != KEEP for entry in self.campaigns)
            or any(adset["action"] != KEEP for adset in self.adsets)
            or any(ad["action"] == CREATE for ad in self.ads)
        )


def to_minor(amount: Decimal, currency: str) -> int:
    """An amount in the currency's smallest unit, as the platform takes budgets."""
    return int(amount) if currency.upper() in ZERO_DECIMAL_CURRENCIES else int((amount * 100).to_integral_value())


def campaign_name(prefix: str, line_name: str) -> str:
    """The plan's prefix and the line's name, joined by an underscore unless the prefix brings its own."""
    prefix = prefix.strip()
    return prefix + ("" if not prefix or prefix[-1] in "_-" else "_") + line_name


def page_for(plan, language: str) -> str:
    """The Facebook page the plan's ads in ``language`` run as: that language's own, or the plan's."""
    pages = plan.pages or {}
    return pages.get(language) or pages.get("") or ""


def instagram_for(plan, language: str) -> str:
    """The Instagram account that goes with ``page_for``; "" for Facebook only."""
    accounts = plan.instagram_accounts or {}
    own_page = (plan.pages or {}).get(language)
    # A language with a page of its own does not borrow the plan's Instagram account.
    return accounts.get(language) or ("" if own_page else accounts.get("", ""))


def adset_name(line_name: str, language: str) -> str:
    """The ad set of one language: the line's name ending in that language's letter.

    ``..._leadads_dfi`` gives ``..._leadads_d``, as the agency names them.
    """
    return _LANGUAGE_SUFFIX.sub("", line_name) + "_" + LANGUAGE_LETTER.get(language, language)


def ad_name(line_name: str, language: str, creative_name: str) -> str:
    """An ad: its ad set's name and the creative's, as in ``..._leadads_d_zu-teuer``."""
    slug = re.sub(r"[^\w]+", "-", creative_name.strip().lower()).strip("-_") or "ad"
    return f"{adset_name(line_name, language)}_{slug}"


def needs_person(plan) -> bool:
    """Whether the plan's campaigns are in a category Meta only takes from a person."""
    return "ISSUES_ELECTIONS_POLITICS" in (plan.special_ad_categories or [])


def is_ours(row: AdPlanRow) -> bool:
    """Whether the campaign the line is linked to was made by a push of this line."""
    return bool(row.platform_campaign_id) and (
        AdPushLog.objects.filter(row=row, result__campaign_id=row.platform_campaign_id).exists()
    )


def on_google(row: AdPlanRow) -> bool:
    """Whether the line's ad account is a Google Ads account."""
    return row.ad_account is not None and row.ad_account.connection.platform == AdPlatform.GOOGLE


def account_blockers(push: PushPlan, row: AdPlanRow) -> None:
    """What must hold for the line's ad account on any platform before something is written to it."""
    account = row.ad_account
    if account is None:
        push.blockers.append("The line has no ad account. Choose one in its Ad account cell.")
        return
    if account.workspace_id != row.plan.workspace_id:
        push.blockers.append("The line's ad account does not belong to this workspace.")
    if not account.allow_push:
        push.blockers.append(
            f"Writing to the ad account “{account.name or account.platform_account_id}” is not switched on. "
            "It is switched on per ad account, on purpose."
        )


def minimum_daily(row: AdPlanRow, provider=None) -> int | None:
    """The least Meta lets an ad set of this line's account spend per day, in minor units.

    Asked from Meta and remembered for a day. None when it cannot be learned;
    Meta then still refuses what is too low, only later.
    """
    account = row.ad_account
    if account is None:
        return None
    key = f"ads:min-daily:{account.pk}"
    known = cache.get(key)
    if known is None:
        connection = account.connection
        try:
            provider = provider or get_ads_provider_for_org(connection.platform, connection.organization_id)
            known = provider.minimum_daily_budget(
                connection.access_token, account.platform_account_id, account.currency or row.plan.currency
            )
        except ProviderError:
            return None
        if known is not None:
            cache.set(key, known, 24 * 60 * 60)
    return known


def fetch_remote(row: AdPlanRow, provider=None) -> dict | None:
    """The line's campaign and ad sets as they stand on the platform; None for a line that is not linked.

    ``{"campaign": None}`` when the campaign no longer exists there. Read with
    the organization's own connection, which may read every assigned account.
    Raises ``ProviderError``.
    """
    account = row.ad_account
    if not row.platform_campaign_id or account is None:
        return None
    connection = account.connection
    provider = provider or get_ads_provider_for_org(connection.platform, connection.organization_id)
    campaign = provider.get_campaign(connection.access_token, row.platform_campaign_id)
    if campaign is None:
        return {"campaign": None, "adsets": [], "ads": []}
    return {
        "campaign": campaign,
        "adsets": provider.list_adsets(connection.access_token, row.platform_campaign_id),
        "ads": provider.list_ads(connection.access_token, row.platform_campaign_id),
    }


def _moment(value: str) -> dt.datetime:
    """Meta writes +0200 where Python before 3.11 wanted +02:00; ``fromisoformat`` takes both now."""
    return dt.datetime.fromisoformat(value)


def build(
    row: AdPlanRow,
    today: dt.date | None = None,
    user=None,
    min_daily: int | None = None,
    remote: dict | None = None,
) -> PushPlan:
    """What pushing ``row`` as ``user`` would do, and what stands in the way.

    ``min_daily`` is the platform's least daily spend for an ad set (minor
    units), when known: a language's cap must cover it for the whole flight.
    ``remote`` is what ``fetch_remote`` returned for a line that was pushed
    before; with it, what exists is compared and only changed where it differs.
    """
    if on_google(row):
        return push_google.build(row, today=today, remote=remote)
    plan = row.plan
    account = row.ad_account
    settings = row.settings or {}
    push = PushPlan(row=row)
    today = today or timezone.localdate()
    currency = (account.currency if account else "") or plan.currency
    languages = settings.get("languages") or []
    objective = settings.get("objective", "")

    # --- what must be in place before anything is sent -------------------
    if account is not None and account.connection.platform != AdPlatform.META:
        push.blockers.append("Only Meta and Google Ads accounts can be pushed to so far.")
    account_blockers(push, row)

    existing: dict[str, Any] = {}
    remote_adsets: dict[str, dict] = {}
    remote_ads: set[str] = set()
    if row.platform_campaign_id:
        if not is_ours(row):
            push.blockers.append(
                f"The line is linked to a campaign that was not created from here ({row.platform_campaign_id}). "
                "A push only changes campaigns it made itself; use “Sync from Meta” to take over what is there, or "
                "clear the Linked to cell to create a new campaign."
            )
        elif remote is not None and remote.get("campaign") is None:
            push.blockers.append(
                f"The campaign this line was pushed as ({row.platform_campaign_id}) no longer exists on Meta. "
                "Clear the line's Linked to cell to create it anew."
            )
        else:
            push.existing_campaign = row.platform_campaign_id
            existing = (remote or {}).get("campaign") or {}
            remote_adsets = {str(adset["id"]): adset for adset in (remote or {}).get("adsets", [])}
            remote_ads = {str(ad["id"]) for ad in (remote or {}).get("ads", [])}

    if needs_person(plan):
        own = connect.personal_token(user, plan.workspace.organization_id)
        if own is None:
            push.blockers.append(
                "This plan is declared as about social issues, elections or politics. Meta takes such ads only from a "
                "person who has confirmed their identity, so connect your own Meta account first."
            )
        elif not connect.is_usable(own):
            push.blockers.append(
                f"Your own Meta connection ended on {own.token_expires_at:%d.%m.%Y}. Reconnect it to push this "
                "political plan."
            )
        else:
            push.notes.append(
                f"Done as {own.subject_name or 'you'}, through your own Meta connection, because the plan is "
                "declared political."
            )
    if not row.name:
        push.blockers.append("The line has no name; the campaign is named after it.")
    if not plan.campaign_prefix:
        push.blockers.append("The plan has no campaign name prefix. Set it in Plan settings.")
    if objective in plans.GOOGLE_OBJECTIVES:
        push.blockers.append(
            f"{plans.OBJECTIVES[objective]} is a campaign type of Google Ads and the line's ad account is on Meta. "
            "Choose one of Meta's objectives, or a Google Ads account."
        )
    if not objective:
        guess = plans.OBJECTIVES.get(plans.guess_objective(row.name))
        push.blockers.append("The line has no objective." + (f" Its name suggests {guess}." if guess else ""))
    if not row.budget:
        push.blockers.append("The line has no cost; it becomes the campaign's budget.")
    days = 0
    if not (row.start_date and row.end_date):
        push.blockers.append("The line needs a start and an end date.")
    elif row.end_date < today:
        push.blockers.append(
            f"The line's flight ended on {row.end_date:%d.%m.%Y}; the platform takes no campaign in the past."
        )
    else:
        days = (row.end_date - max(row.start_date, today)).days + 1
    if not languages:
        push.blockers.append("The line has no languages; each one becomes an ad set.")
    for item in languages:
        label = plans.LANGUAGES.get(item["code"], item["code"])
        if item["code"] not in LOCALES:
            push.blockers.append(f"{label} cannot be targeted as a language on Meta.")
        if objective in ADSET_NEEDS_PAGE and not page_for(plan, item["code"]):
            push.blockers.append(
                f"No Facebook page is set for {label}. A {plans.OBJECTIVES[objective]} ad set collects for a page; "
                "set it in Plan settings."
            )
        if item.get("amount") is None:
            continue
        if row.budget and Decimal(item["amount"]) > row.budget:
            push.blockers.append(f"The cap for {label} is above the line's cost.")
        if min_daily and days > 0 and to_minor(Decimal(item["amount"]), currency) < min_daily * days:
            unit = Decimal(1) if currency.upper() in ZERO_DECIMAL_CURRENCIES else Decimal(100)
            push.blockers.append(
                f"The cap for {label} ({Decimal(item['amount']):.2f}) is below what Meta accepts for this flight: at "
                f"least {currency} {Decimal(min_daily * days) / unit:.2f} ({Decimal(min_daily) / unit:.2f} a day for "
                f"{days} day{'s' if days != 1 else ''}). Raise it, or leave it empty for no cap."
            )

    # --- the campaign -----------------------------------------------------
    categories = [code for code in plan.special_ad_categories or [] if code in SPECIAL_AD_CATEGORIES]
    push.campaign = {
        "name": campaign_name(plan.campaign_prefix, row.name),
        "objective": objective,
        "status": "PAUSED",
        "buying_type": "AUCTION",
        "special_ad_categories": categories,
        "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
    }
    if categories:
        push.campaign["special_ad_category_country"] = [COUNTRY]
    if row.budget:
        push.campaign["lifetime_budget"] = to_minor(row.budget, currency)

    if push.existing_campaign:
        push.campaign_action = KEEP
        if existing:
            if existing.get("name") != push.campaign["name"]:
                push.campaign_changes.append(f"name: “{existing.get('name')}” becomes “{push.campaign['name']}”")
            theirs = int(existing["lifetime_budget"]) if existing.get("lifetime_budget") else None
            if "lifetime_budget" in push.campaign and theirs != push.campaign["lifetime_budget"]:
                was = "none" if theirs is None else f"{minor_to_major(theirs, currency):.2f}"
                push.campaign_changes.append(f"budget: {was} becomes {row.budget:.2f}")
            if objective and existing.get("objective") and existing["objective"] != objective:
                push.blockers.append(
                    f"The campaign on Meta is a {plans.OBJECTIVES.get(existing['objective'], existing['objective'])} "
                    f"campaign and the line now says {plans.OBJECTIVES.get(objective, objective)}. Meta does not let "
                    "an objective be changed; set the line back, or clear Linked to and create a new campaign."
                )
            if push.campaign_changes:
                push.campaign_action = UPDATE
            if existing.get("effective_status") == "ACTIVE":
                push.notes.append("This campaign is running on Meta. What a push changes takes effect at once.")

    # --- its ad sets, one per language -------------------------------------
    if objective in ADSET_BY_OBJECTIVE and row.start_date and row.end_date:
        zone = ZoneInfo((account.timezone_name if account else "") or "Europe/Zurich")
        start = dt.datetime.combine(row.start_date, dt.time(0, 0), tzinfo=zone)
        end = dt.datetime.combine(row.end_date, dt.time(23, 59), tzinfo=zone)
        for item in languages:
            payload: dict[str, Any] = {
                "name": adset_name(row.name, item["code"]),
                "status": "PAUSED",
                **ADSET_BY_OBJECTIVE[objective],
                "end_time": end.isoformat(),
                "targeting": {"geo_locations": {"countries": [COUNTRY]}, "locales": LOCALES.get(item["code"], [])},
            }
            # A start in the past is left out: such an ad set starts when it is switched on.
            if row.start_date >= today:
                payload["start_time"] = start.isoformat()
            if objective in ADSET_NEEDS_PAGE:
                payload["promoted_object"] = {"page_id": page_for(plan, item["code"])}
            if item.get("amount") is not None:
                payload["lifetime_spend_cap"] = to_minor(Decimal(item["amount"]), currency)
            entry = {"language": item["code"], "payload": payload, "action": CREATE, "id": "", "changes": []}
            known_id = (row.pushed_adsets or {}).get(item["code"], "")
            # Without the platform's answer nothing is known to be gone; with it, an ad set
            # deleted in the ads manager is made again.
            if push.existing_campaign and known_id and (remote is None or known_id in remote_adsets):
                entry["action"], entry["id"] = KEEP, known_id
                there = remote_adsets.get(known_id)
                if there:
                    entry["changes"] = _adset_changes(payload, there, currency)
                    if entry["changes"]:
                        entry["action"] = UPDATE
            push.adsets.append(entry)
        # A language taken off the line keeps its ad set: a push removes nothing.
        kept = set(remote_adsets) - {entry["id"] for entry in push.adsets}
        if kept:
            names = ", ".join(sorted(remote_adsets[adset_id].get("name", adset_id) for adset_id in kept))
            push.notes.append(
                f"On Meta the campaign also has ad sets the line does not ask for ({names}). They are left as they are."
            )
    elif objective in ADSET_NEEDS:
        push.no_adsets = (
            f"No ad sets are created. Those of a {plans.OBJECTIVES[objective]} campaign need "
            f"{ADSET_NEEDS[objective]}, which cannot be set from here yet. For this one, add them in Ads Manager."
        )

    # --- its ads, one per approved creative and language -------------------
    _plan_ads(push, row, objective, remote_ads if remote is not None else None)

    if push.existing_campaign and not push.blockers and not push.work:
        push.blockers.append(
            "Meta already has this line as it is planned: nothing to create or change."
            + (" Creatives that are not approved yet are listed below." if push.not_ready else "")
        )
    return push


def _adset_changes(ours: dict, theirs: dict, currency: str) -> list[str]:
    """What differs between the ad set a line asks for and the one on the platform, in words."""
    changes = []
    if theirs.get("name") != ours["name"]:
        changes.append(f"name: “{theirs.get('name')}” becomes “{ours['name']}”")
    if theirs.get("end_time") and _moment(theirs["end_time"]) != _moment(ours["end_time"]):
        changes.append(f"end: {_moment(theirs['end_time']):%d.%m.%Y} becomes {_moment(ours['end_time']):%d.%m.%Y}")
    starts = ours.get("start_time") and theirs.get("start_time")
    if starts and _moment(theirs["start_time"]) != _moment(ours["start_time"]):
        changes.append(
            f"start: {_moment(theirs['start_time']):%d.%m.%Y} becomes {_moment(ours['start_time']):%d.%m.%Y}"
        )
    cap = int(theirs["lifetime_spend_cap"]) if theirs.get("lifetime_spend_cap") else None
    if ours.get("lifetime_spend_cap") != cap and ours.get("lifetime_spend_cap") is not None:
        was = "none" if cap is None else f"{minor_to_major(cap, currency):.2f}"
        changes.append(f"cap: {was} becomes {minor_to_major(ours['lifetime_spend_cap'], currency):.2f}")
    return changes


def _plan_ads(push: PushPlan, row: AdPlanRow, objective: str, remote_ads: set[str] | None) -> None:
    """Fill ``push.ads`` and ``push.not_ready`` from the creatives on the line."""
    links = list(
        AdPlanRowCreative.objects.filter(row=row)
        .select_related("creative")
        .prefetch_related("creative__versions__assets__media")
    )
    if not links or not push.adsets:
        return
    if objective not in ADS_FOR_OBJECTIVE:
        push.notes.append(
            f"No ads are created: an ad of a {plans.OBJECTIVES.get(objective, objective)} campaign needs more than a "
            "picture and a link (a lead form, for one). Add the ads in Ads Manager."
        )
        return
    plan = row.plan
    for adset in push.adsets:
        code = adset["language"]
        label = plans.LANGUAGES.get(code, code)
        for link in links:
            if link.languages and code not in link.languages:
                continue
            creative = link.creative
            versions = {version.language: version for version in creative.versions.all()}
            version = versions.get(code) or versions.get("")
            made = ((row.pushed_ads or {}).get(code) or {}).get(str(creative.id), "")
            if made and (remote_ads is None or made in remote_ads):
                push.ads.append(
                    {"language": code, "creative": creative, "version": version, "action": KEEP, "id": made}
                    | {"name": ad_name(row.name, code, creative.name)}
                )
                continue
            reason = ""
            if version is None:
                reason = f"has no {label} version"
            elif version.status != AdCreativeVersion.Status.APPROVED:
                reason = f"is not approved yet ({version.get_status_display().lower()})"
            elif not _pictures(version):
                reason = "has no picture (videos cannot be sent from here yet)"
            elif not version.link_url:
                reason = "has no link"
            elif not page_for(plan, code):
                reason = f"needs a Facebook page for {label} (Plan settings)"
            if reason:
                push.not_ready.append({"language": code, "creative": creative, "reason": reason})
                continue
            push.ads.append(
                {
                    "language": code,
                    "creative": creative,
                    "version": version,
                    "action": CREATE,
                    "id": "",
                    "name": ad_name(row.name, code, creative.name),
                }
            )


def _pictures(version: AdCreativeVersion) -> list:
    """The version's files that are pictures, in their order."""
    return [asset for asset in version.assets.all() if asset.media and asset.media.is_image]


def _creative_payload(ad: dict, plan, hashes: dict) -> dict:
    """What Meta is sent to show for one ad: text, link, button and the picture per placement.

    ``hashes`` maps each picture asset's id to its hash in the ad account.
    """
    version: AdCreativeVersion = ad["version"]
    pictures = _pictures(version)
    story = next((asset for asset in pictures if asset.ratio == "9:16"), None)
    feed = next((asset for asset in pictures if asset.ratio != "9:16"), None)
    button = version.call_to_action if version.call_to_action not in ("", "NO_BUTTON") else ""
    identity: dict[str, Any] = {"page_id": page_for(plan, ad["language"])}
    instagram = instagram_for(plan, ad["language"])
    if instagram:
        identity["instagram_user_id"] = instagram

    if story and feed:
        # One picture for stories and reels, the other everywhere else.
        spec: dict[str, Any] = {
            "images": [
                {"hash": hashes[feed.id], "adlabels": [{"name": "feed"}]},
                {"hash": hashes[story.id], "adlabels": [{"name": "story"}]},
            ],
            "link_urls": [{"website_url": version.link_url}],
            "ad_formats": ["SINGLE_IMAGE"],
            "asset_customization_rules": [
                {"customization_spec": STORY_PLACEMENTS, "image_label": {"name": "story"}},
                {"customization_spec": {}, "image_label": {"name": "feed"}},
            ],
        }
        if version.primary_text:
            spec["bodies"] = [{"text": version.primary_text}]
        if version.headline:
            spec["titles"] = [{"text": version.headline}]
        if version.description:
            spec["descriptions"] = [{"text": version.description}]
        if button:
            spec["call_to_action_types"] = [button]
        return {"name": ad["name"], "object_story_spec": identity, "asset_feed_spec": spec}

    only = feed or story
    link_data: dict[str, Any] = {"link": version.link_url, "image_hash": hashes[only.id]}  # type: ignore[union-attr]
    if version.primary_text:
        link_data["message"] = version.primary_text
    if version.headline:
        link_data["name"] = version.headline
    if version.description:
        link_data["description"] = version.description
    if button:
        link_data["call_to_action"] = {"type": button, "value": {"link": version.link_url}}
    return {"name": ad["name"], "object_story_spec": {**identity, "link_data": link_data}}


def describe(push: PushPlan, user=None) -> dict:
    """The plan in the planner's terms, for the preview."""
    if push.platform == "google":
        return push_google.describe(push)
    row = push.row
    own = connect.personal_token(user, row.plan.workspace.organization_id)
    account = row.ad_account
    currency = (account.currency if account else "") or row.plan.currency
    zone = ZoneInfo((account.timezone_name if account else "") or "Europe/Zurich")

    def when(value: str | None) -> str:
        return dt.datetime.fromisoformat(value).astimezone(zone).strftime("%d.%m.%Y %H:%M") if value else ""

    caps = {item["code"]: item.get("amount") for item in (row.settings or {}).get("languages") or []}
    return {
        "platform": "meta",
        "platformName": "Meta",
        "account": (account.name or account.platform_account_id) if account else "",
        "currency": currency,
        "campaign": {
            "name": push.campaign.get("name", ""),
            "objective": plans.OBJECTIVES.get(push.campaign.get("objective", ""), ""),
            "budget": float(row.budget) if row.budget else None,
            "categories": [SPECIAL_AD_CATEGORIES[code] for code in push.campaign.get("special_ad_categories", [])],
            "country": COUNTRY if push.campaign.get("special_ad_categories") else "",
            "action": push.campaign_action,
            "changes": push.campaign_changes,
        },
        "adsets": [
            {
                "language": plans.LANGUAGES.get(adset["language"], adset["language"]),
                "name": adset["payload"]["name"],
                "cap": float(caps[adset["language"]]) if caps.get(adset["language"]) is not None else None,
                "start": when(adset["payload"].get("start_time")) or "when switched on",
                "end": when(adset["payload"]["end_time"]),
                "goal": adset["payload"]["optimization_goal"].replace("_", " ").capitalize(),
                "page": (adset["payload"].get("promoted_object") or {}).get("page_id", ""),
                "country": COUNTRY,
                "action": adset["action"],
                "changes": adset["changes"],
            }
            for adset in push.adsets
        ],
        "ads": [
            {
                "language": plans.LANGUAGES.get(ad["language"], ad["language"]),
                "name": ad["name"],
                "creative": ad["creative"].name,
                "action": ad["action"],
                "formats": [asset.ratio for asset in _pictures(ad["version"])] if ad["version"] else [],
            }
            for ad in push.ads
        ],
        "notReady": [
            {
                "language": plans.LANGUAGES.get(item["language"], item["language"]),
                "creative": item["creative"].name,
                "reason": item["reason"],
            }
            for item in push.not_ready
        ],
        "blockers": push.blockers,
        "notes": push.notes,
        "noAdsets": push.no_adsets,
        "existingCampaign": push.existing_campaign,
        "work": push.work,
        # The person's own Meta connection, which a political plan is pushed through.
        "own": {
            "needed": needs_person(row.plan),
            "connected": own is not None,
            "usable": connect.is_usable(own),
            "name": own.subject_name if own else "",
            "expires": own.token_expires_at.strftime("%d.%m.%Y") if own and own.token_expires_at else "",
        },
    }


def _client(row: AdPlanRow, user, provider=None):
    account = row.ad_account
    assert account is not None  # ``build`` blocks a line without an ad account
    connection = account.connection
    provider = provider or get_ads_provider_for_org(connection.platform, connection.organization_id)
    token = connection.access_token
    if needs_person(row.plan):
        own = connect.personal_token(user, connection.organization_id)
        assert own is not None  # ``build`` blocks a political plan without one
        token = own.access_token
    return provider, token, account.platform_account_id


def prepare(row: AdPlanRow, user=None, provider=None) -> PushPlan:
    """``build`` with what it needs from the platform: its minimum, and what the line already has there."""
    if on_google(row):
        return push_google.prepare(row, provider)
    try:
        remote = fetch_remote(row, provider) if is_ours(row) else None
    except ProviderError as exc:
        raise PushError(f"Meta could not be asked what exists for this line. {exc}") from exc
    return build(row, user=user, min_daily=minimum_daily(row, provider), remote=remote)


def check(row: AdPlanRow, user=None, provider=None) -> str:
    """Have the platform check a new campaign without creating it. Returns "" when it would be accepted."""
    if on_google(row):
        return push_google.check(row, provider)
    push = prepare(row, user, provider)
    if push.blockers:
        raise PushError(push.blockers[0])
    if push.existing_campaign:
        return ""
    provider, token, account_id = _client(row, user, provider)
    try:
        provider.create_campaign(token, account_id, push.campaign, validate_only=True)
    except ProviderError as exc:
        return str(exc)
    return ""


def execute(row: AdPlanRow, user, provider=None) -> AdPushLog:
    """Create or change the campaign, its ad sets and its ads, and keep the line linked to them.

    Raises ``PushError``. Whatever was done before a failure stays on the
    platform and is recorded on the line and in the log; pushing again carries
    on from there, and nothing is created twice.
    """
    if on_google(row):
        return push_google.execute(row, user, provider)
    with transaction.atomic():
        # Two people pressing the button at once must not make two campaigns.
        row = (
            AdPlanRow.objects.select_for_update(of=("self",))
            .select_related("plan__workspace", "ad_account__connection")
            .get(pk=row.pk)
        )
        push = prepare(row, user, provider)
        if push.blockers:
            raise PushError(push.blockers[0])
        provider, token, account_id = _client(row, user, provider)
        sent = {
            "campaign": {"action": push.campaign_action, **push.campaign},
            "adsets": [{"action": adset["action"], **adset["payload"]} for adset in push.adsets],
            "ads": [{"action": ad["action"], "name": ad["name"]} for ad in push.ads],
        }
        log = AdPushLog(row=row, ad_account=row.ad_account, user=user, line_name=row.name, request=sent)
        failure: PushError | None = None
        campaign_id = push.existing_campaign
        try:
            if not campaign_id:
                campaign_id = provider.create_campaign(token, account_id, push.campaign)
                # Straight away: whatever happens next, the line knows its campaign.
                row.platform_campaign_id, row.platform_adset_id = campaign_id, ""
                row.pushed_adsets, row.pushed_ads = {}, {}
                row.save(
                    update_fields=[
                        "platform_campaign_id",
                        "platform_adset_id",
                        "pushed_adsets",
                        "pushed_ads",
                        "updated_at",
                    ]
                )
            elif push.campaign_action == UPDATE:
                provider.update_object(
                    token,
                    campaign_id,
                    {key: push.campaign[key] for key in ("name", "lifetime_budget") if key in push.campaign},
                )
        except ProviderError as exc:
            log.status, log.error = AdPushLog.Status.FAILED, str(exc)
            log.result = {"campaign_id": campaign_id, "adsets": {}, "ads": {}}
            log.save()
            failure = PushError(
                f"The campaign could not be changed. {exc}" if campaign_id else f"Nothing was created. {exc}"
            )

        if failure is None:
            AdCampaign.objects.update_or_create(
                ad_account=row.ad_account,
                platform_campaign_id=campaign_id,
                defaults={
                    "name": push.campaign["name"],
                    "objective": push.campaign["objective"],
                    "lifetime_budget_minor": push.campaign.get("lifetime_budget"),
                    "last_seen_at": timezone.now(),
                },
                create_defaults={
                    "name": push.campaign["name"],
                    "objective": push.campaign["objective"],
                    "status": "PAUSED",
                    "lifetime_budget_minor": push.campaign.get("lifetime_budget"),
                    "last_seen_at": timezone.now(),
                },
            )
            log.result = {"campaign_id": campaign_id, "adsets": {}, "ads": {}}
            log.status = AdPushLog.Status.DONE
            failure = _push_adsets(push, row, provider, token, account_id, campaign_id, log)
            if failure is None:
                failure = _push_ads(push, row, provider, token, account_id, log)
            row.save(update_fields=["pushed_adsets", "pushed_ads", "updated_at"])
            log.save()
    # Outside the transaction: the log and the line's link are kept when the push is reported as failed.
    if failure:
        raise failure
    return log


def _push_adsets(push: PushPlan, row, provider, token, account_id, campaign_id, log) -> PushError | None:
    for adset in push.adsets:
        label = plans.LANGUAGES[adset["language"]]
        try:
            if adset["action"] == CREATE:
                adset["id"] = provider.create_adset(token, account_id, {**adset["payload"], "campaign_id": campaign_id})
                row.pushed_adsets[adset["language"]] = adset["id"]
            elif adset["action"] == UPDATE:
                # Never the status: a push does not start or stop anything.
                changed = {
                    key: value
                    for key, value in adset["payload"].items()
                    if key in ("name", "end_time", "start_time", "lifetime_spend_cap")
                }
                provider.update_object(token, adset["id"], changed)
        except ProviderError as exc:
            exist = ", ".join(plans.LANGUAGES[code] for code in row.pushed_adsets) or "none"
            log.status, log.error = AdPushLog.Status.PARTIAL, str(exc)
            verb = "created" if adset["action"] == CREATE else "changed"
            return PushError(
                f"The campaign exists, but the ad set for {label} could not be {verb}: {exc} Ad sets that exist: "
                f"{exist}. Correct the line and push again; nothing is created twice."
            )
        if adset["action"] != KEEP:
            log.result["adsets"][adset["language"]] = adset["id"]
    return None


def _push_ads(push: PushPlan, row, provider, token, account_id, log) -> PushError | None:
    adset_ids = {adset["language"]: adset["id"] for adset in push.adsets}
    for ad in push.ads:
        if ad["action"] != CREATE:
            continue
        label = plans.LANGUAGES[ad["language"]]
        try:
            hashes = {}
            for asset in _pictures(ad["version"]):
                known = (asset.platform_hashes or {}).get(account_id)
                if not known:
                    with asset.media.file.open("rb") as handle:
                        known = provider.upload_image(token, account_id, asset.media.filename, handle.read())
                    asset.platform_hashes = {**(asset.platform_hashes or {}), account_id: known}
                    asset.save(update_fields=["platform_hashes"])
                hashes[asset.id] = known
            creative_id = provider.create_creative(token, account_id, _creative_payload(ad, row.plan, hashes))
            ad["id"] = provider.create_ad(
                token,
                account_id,
                {
                    "name": ad["name"],
                    "adset_id": adset_ids[ad["language"]],
                    "creative": {"creative_id": creative_id},
                    "status": "PAUSED",
                },
            )
        except (ProviderError, OSError) as exc:
            log.status, log.error = AdPushLog.Status.PARTIAL, str(exc)
            return PushError(
                f"The campaign and its ad sets are in place, but the ad “{ad['creative'].name}” for {label} could not "
                f"be created: {exc} Push again once that is sorted; what exists is not created twice."
            )
        row.pushed_ads.setdefault(ad["language"], {})[str(ad["creative"].id)] = ad["id"]
        log.result["ads"].setdefault(ad["language"], {})[ad["creative"].name] = ad["id"]
    return None


# ---------------------------------------------------------------------------
# The other way: taking over what was changed in the ads manager
# ---------------------------------------------------------------------------


def _language_of(adset: dict, row: AdPlanRow) -> str:
    """Which of the line's languages an ad set on the platform is: by what was pushed, its locales, or its name."""
    for code, adset_id in (row.pushed_adsets or {}).items():
        if adset_id == str(adset.get("id")):
            return code
    locales = sorted((adset.get("targeting") or {}).get("locales") or [])
    for code, ids in LOCALES.items():
        if locales and locales == sorted(ids):
            return code
    # "..._leadads_f", also "..._leadads_i – Kopie": the last language letter that ends a word.
    found = re.findall(r"_([dfier])(?![a-z0-9])", str(adset.get("name", "")).lower())
    letters = {letter: code for code, letter in LANGUAGE_LETTER.items()}
    return letters.get(found[-1], "") if found else ""


def pull(row: AdPlanRow, provider=None) -> list[str]:
    """Take over the campaign's budget, flight and language caps as they stand on the platform.

    Works for any linked campaign, also one made by hand: it only reads the
    platform. Returns what changed on the line, in words; the caller saves the
    row. Raises ``PushError``.
    """
    if not row.platform_campaign_id or row.ad_account is None:
        raise PushError("The line is not linked to a campaign.")
    if on_google(row):
        raise PushError("Taking over what was changed in Google Ads is not possible from here yet.")
    try:
        remote = fetch_remote(row, provider)
    except ProviderError as exc:
        raise PushError(f"Meta could not be read. {exc}") from exc
    if not remote or remote["campaign"] is None:
        raise PushError("The campaign this line is linked to no longer exists on Meta.")
    account = row.ad_account
    currency = account.currency or row.plan.currency
    zone = ZoneInfo(account.timezone_name or "Europe/Zurich")
    changes: list[str] = []

    budget = remote["campaign"].get("lifetime_budget")
    if budget:
        theirs = minor_to_major(int(budget), currency)
        if theirs is not None and theirs != row.budget:
            changes.append(f"Cost: {row.budget or 0:.2f} becomes {theirs:.2f}")
            row.budget = theirs

    # Only ad sets of the line's own ad set link count when it is linked to one.
    adsets = [a for a in remote["adsets"] if not row.platform_adset_id or str(a["id"]) == row.platform_adset_id]
    starts = [_moment(a["start_time"]).astimezone(zone).date() for a in adsets if a.get("start_time")]
    ends = [_moment(a["end_time"]).astimezone(zone).date() for a in adsets if a.get("end_time")]
    if starts and min(starts) != row.start_date:
        changes.append(
            f"Start: {row.start_date:%d.%m.%Y} becomes {min(starts):%d.%m.%Y}"
            if row.start_date
            else f"Start: {min(starts):%d.%m.%Y}"
        )
        row.start_date = min(starts)
    if ends and max(ends) != row.end_date:
        changes.append(
            f"End: {row.end_date:%d.%m.%Y} becomes {max(ends):%d.%m.%Y}"
            if row.end_date
            else f"End: {max(ends):%d.%m.%Y}"
        )
        row.end_date = max(ends)

    settings = dict(row.settings or {})
    split = [dict(item) for item in settings.get("languages") or []]
    by_code = {item["code"]: item for item in split}
    for adset in adsets:
        code = _language_of(adset, row)
        if not code:
            continue
        cap = adset.get("lifetime_spend_cap")
        theirs_cap = None if not cap else str(minor_to_major(int(cap), currency).quantize(Decimal("0.01")))  # type: ignore[union-attr]
        label = plans.LANGUAGES.get(code, code)
        if code not in by_code:
            by_code[code] = {"code": code, "amount": theirs_cap}
            split.append(by_code[code])
            changes.append(f"Languages: {label} added" + (f" with a cap of {theirs_cap}" if theirs_cap else ""))
        elif by_code[code].get("amount") != theirs_cap:
            was = by_code[code].get("amount") or "none"
            changes.append(f"Cap for {label}: {was} becomes {theirs_cap or 'none'}")
            by_code[code]["amount"] = theirs_cap
    if split != (settings.get("languages") or []):
        settings["languages"] = split
        row.settings = settings

    AdCampaign.objects.filter(ad_account=account, platform_campaign_id=row.platform_campaign_id).update(
        name=remote["campaign"].get("name", ""),
        status=remote["campaign"].get("status", ""),
        lifetime_budget_minor=int(budget) if budget else None,
        last_seen_at=timezone.now(),
    )
    return changes
