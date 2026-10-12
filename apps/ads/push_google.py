"""A plan line on Google Ads: one campaign per language, each with its own daily budget.

Google has no ad set to split a campaign by language, and the agency runs its
languages as separate campaigns there anyway. So a Search or Display line
becomes one campaign per language, named like Meta's ad sets
(``..._search_d``, ``..._search_f``). Each arrives paused and empty: keywords,
ad groups and ads are made in Google Ads.

A campaign's budget on Google is per day. A language's share of the line's
cost is spread evenly over the flight, and Google does not spend more than
that daily amount times the days of the flight.

Video (YouTube) campaigns cannot be created through Google's API at all; such
a line is created in Google Ads and linked.

The safeguards are those of ``push``: only a workspace's own account, only
one switched on for writing, everything paused, and a push never changes
whether a campaign runs.
"""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_DOWN, Decimal

from django.db import transaction
from django.utils import timezone

from providers.exceptions import ProviderError

from . import plans
from .models import AdCampaign, AdPlanRow, AdPushLog
from .reporting import ZERO_DECIMAL_CURRENCIES
from .services import get_ads_provider_for_org

# Google's language constants for the languages a line can run in, and its
# geo target for Switzerland, where the agency's campaigns run.
LANGUAGE_CONSTANTS = {"de": 1001, "fr": 1002, "it": 1004, "en": 1000}
SWITZERLAND = 2756
COUNTRY = "Switzerland"
CHANNELS = ("SEARCH", "DISPLAY")
WRITING_ROLES = ("STANDARD", "ADMIN")


def is_ours(row: AdPlanRow) -> bool:
    """Whether the campaign the line is linked to is one a push of this line made."""
    return bool(row.platform_campaign_id) and row.platform_campaign_id in (row.pushed_campaigns or {}).values()


def language_amounts(row: AdPlanRow) -> tuple[dict[str, Decimal], str]:
    """What each language's campaign may spend over the flight, and a problem in words ("" when there is none).

    A language with an amount gets it; the others share what is left of the
    line's cost evenly.
    """
    languages = (row.settings or {}).get("languages") or []
    given = {item["code"]: Decimal(item["amount"]) for item in languages if item.get("amount") is not None}
    left_open = [item["code"] for item in languages if item.get("amount") is None]
    rest = (row.budget or Decimal(0)) - sum(given.values(), Decimal(0))
    if left_open and rest <= 0:
        names = ", ".join(plans.LANGUAGES.get(code, code) for code in left_open)
        return given, f"The amounts of the other languages use up the line's cost; nothing is left for {names}."
    # In whole Rappen, cut: the preview, the notes and Google then say the same figure.
    share = (rest / len(left_open)).quantize(Decimal("0.01"), rounding=ROUND_DOWN) if left_open else Decimal(0)
    amounts = {**given, **{code: share for code in left_open}}
    return {item["code"]: amounts[item["code"]] for item in languages}, ""


def _micros(amount: Decimal, currency: str) -> int:
    """A daily amount as Google takes it: millionths, cut to the currency's smallest unit."""
    step = Decimal(1) if currency.upper() in ZERO_DECIMAL_CURRENCIES else Decimal("0.01")
    return int(amount.quantize(step, rounding=ROUND_DOWN) * 1_000_000)


def _day(value: str) -> dt.date | None:
    """The date of one of Google's account-local times ("2026-10-12 00:00:00")."""
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def fetch_remote(row: AdPlanRow, provider=None) -> dict | None:
    """The line's campaigns as they stand on Google, by id; None for a line that was not pushed. Raises ``ProviderError``."""
    account = row.ad_account
    if account is None or not is_ours(row):
        return None
    connection = account.connection
    provider = provider or get_ads_provider_for_org(connection.platform, connection.organization_id)
    ids = sorted(set((row.pushed_campaigns or {}).values()))
    return {"campaigns": provider.get_campaigns(connection.access_token, account.platform_account_id, ids)}


def build(row: AdPlanRow, today: dt.date | None = None, remote: dict | None = None, role: str = ""):
    """What pushing ``row`` to Google Ads would do, and what stands in the way.

    ``remote`` is what ``fetch_remote`` returned for a line pushed before;
    ``role`` what the connection may do in the account, when known.
    """
    from .push import CREATE, KEEP, UPDATE, PushPlan, account_blockers, adset_name, campaign_name

    plan = row.plan
    account = row.ad_account
    assert account is not None  # ``push.build`` only hands over lines with a Google account
    push = PushPlan(row=row, platform="google")
    today = today or timezone.localdate()
    currency = account.currency or plan.currency
    languages = (row.settings or {}).get("languages") or []
    channel = (row.settings or {}).get("objective", "")

    account_blockers(push, row)
    if role and role not in WRITING_ROLES:
        push.blockers.append(
            f"The connection may only read the ad account “{account.name or account.platform_account_id}”. In Google "
            "Ads, under Admin, Access and security, give the service account Standard access."
        )
    if row.platform_campaign_id and not is_ours(row):
        push.blockers.append(
            f"The line is linked to a campaign that was not created from here ({row.platform_campaign_id}). "
            "A push only changes campaigns it made itself; clear the Linked to cell to create new ones."
        )
    elif row.platform_campaign_id:
        push.existing_campaign = row.platform_campaign_id
    there: dict[str, dict] = (remote or {}).get("campaigns", {}) if push.existing_campaign else {}

    if not row.name:
        push.blockers.append("The line has no name; the campaigns are named after it.")
    if not plan.campaign_prefix:
        push.blockers.append("The plan has no campaign name prefix. Set it in Plan settings.")
    if channel == "VIDEO":
        push.blockers.append(
            "Google does not let a Video (YouTube) campaign be created from outside Google Ads. Create it there and "
            "link this line to it in its Linked to cell; its delivery is then read like any other."
        )
    elif channel not in CHANNELS:
        guess = plans.guess_objective(row.name, row.publisher)
        push.blockers.append(
            "On Google Ads the line's Objective is the campaign type: set it to Search or Display."
            + (f" Its name suggests {plans.OBJECTIVES[guess]}." if guess in CHANNELS else "")
        )
    if not row.budget:
        push.blockers.append("The line has no cost; the campaigns' daily budgets are worked out from it.")
    first, last = row.start_date, row.end_date
    if first is None or last is None:
        push.blockers.append("The line needs a start and an end date.")
    elif last < today:
        push.blockers.append(f"The line's flight ended on {last:%d.%m.%Y}; the platform takes no campaign in the past.")
    if not languages:
        push.blockers.append("The line has no languages; each one becomes a campaign.")
    for item in languages:
        if item["code"] not in LANGUAGE_CONSTANTS:
            label = plans.LANGUAGES.get(item["code"], item["code"])
            push.blockers.append(f"{label} cannot be targeted as a language on Google Ads from here.")
    amounts, problem = language_amounts(row)
    if problem and row.budget:
        push.blockers.append(problem)
    elif row.budget and languages and all(item.get("amount") is not None for item in languages):
        # On Google a language's amount is its campaign's whole budget, not a cap within the line's.
        total = sum(amounts.values(), Decimal(0))
        if total > row.budget:
            push.blockers.append(
                f"The languages' amounts add up to {total:.2f}, more than the line's cost of {row.budget:.2f}. On "
                "Google Ads each amount is that campaign's budget, so together they would spend more than planned."
            )
        elif total < row.budget:
            push.notes.append(
                f"The languages' amounts add up to {total:.2f}, less than the line's cost of {row.budget:.2f}. The "
                "campaigns get what the languages say."
            )
    if not push.existing_campaign and not row.platform_campaign_id and (row.pushed_campaigns or {}):
        push.notes.append(
            "This line was pushed before and its link was cleared since. A push now creates new campaigns; Google "
            "refuses a name that an existing campaign already has."
        )

    # Without a type there is nothing to show as a campaign: a Video line, or one whose type is still missing.
    for item in languages if channel in CHANNELS else []:
        code = item["code"]
        label = plans.LANGUAGES.get(code, code)
        known_id = (row.pushed_campaigns or {}).get(code, "") if push.existing_campaign else ""
        theirs = there.get(known_id)
        # Without Google's answer nothing is known to be gone; with it, a campaign removed there is made again.
        exists = bool(known_id) and (remote is None or theirs is not None)
        entry: dict = {
            "language": code,
            "action": KEEP if exists else CREATE,
            "id": known_id if exists else "",
            "changes": [],
            "update": {},
            "amount": amounts.get(code),
            "payload": {
                "name": campaign_name(plan.campaign_prefix, adset_name(row.name, code)),
                "channel": channel,
                "status": "PAUSED",
                "languages": [LANGUAGE_CONSTANTS[code]] if code in LANGUAGE_CONSTANTS else [],
                "locations": [SWITZERLAND],
                # Aimed at Switzerland only, so not political advertising in the EU, whatever it is about.
                "eu_political": False,
            },
        }
        payload = entry["payload"]
        push.campaigns.append(entry)
        if first is None or last is None or last < today or code not in amounts:
            continue

        # Google takes no start in the past and moves none that has begun: such a campaign keeps the start it has.
        start = max(first, today)
        began = _day(theirs["start"]) if theirs and theirs.get("start") else None
        if began and began <= today:
            if began != start:
                push.notes.append(
                    f"The campaign for {label} began on {began:%d.%m.%Y}. Google does not move a start that has "
                    "passed, so it keeps it."
                )
            start = began
        elif first < today and not theirs and not any("start today" in note for note in push.notes):
            push.notes.append(
                f"The line's flight began on {first:%d.%m.%Y}. New campaigns start today, and their daily budget is "
                "worked out over the days that are left."
            )
        days = (last - start).days + 1
        if days < 1:
            push.blockers.append(f"The campaign for {label} starts on {start:%d.%m.%Y}, after the line's end.")
            continue
        if len(payload["name"]) > 255:
            push.blockers.append(f"The campaign name for {label} is longer than the 255 characters Google takes.")
        payload["start"] = f"{start.isoformat()} 00:00:00"
        payload["end"] = f"{last.isoformat()} 23:59:59"
        payload["daily_budget_micros"] = _micros(amounts[code] / days, currency)
        entry["days"] = days
        if payload["daily_budget_micros"] <= 0:
            push.blockers.append(
                f"{amounts[code]:.2f} for {label} over {days} days is less than the smallest daily budget there is."
            )
        if not theirs:
            continue

        if theirs["channel"] and channel in CHANNELS and theirs["channel"] != channel:
            push.blockers.append(
                f"The campaign for {label} is a {theirs['channel'].capitalize()} campaign on Google and the line now "
                f"says {plans.OBJECTIVES[channel]}. A campaign's type cannot be changed; set the line back, or clear "
                "Linked to and create new campaigns."
            )
        if theirs["name"] != payload["name"]:
            entry["changes"].append(f"name: “{theirs['name']}” becomes “{payload['name']}”")
            entry["update"]["name"] = payload["name"]
        if began and began != start:
            entry["changes"].append(f"start: {began:%d.%m.%Y} becomes {start:%d.%m.%Y}")
            entry["update"]["start"] = payload["start"]
        ends = _day(theirs["end"]) if theirs.get("end") else None
        if ends != last:
            entry["changes"].append(f"end: {f'{ends:%d.%m.%Y}' if ends else 'none'} becomes {last:%d.%m.%Y}")
            entry["update"]["end"] = payload["end"]
        if theirs["daily_budget_micros"] != payload["daily_budget_micros"]:
            if theirs.get("shared_budget"):
                push.notes.append(
                    f"The campaign for {label} now draws on a budget shared with other campaigns. It is left alone."
                )
            else:
                was = Decimal(theirs["daily_budget_micros"] or 0) / 1_000_000
                now = Decimal(payload["daily_budget_micros"]) / 1_000_000
                entry["changes"].append(f"daily budget: {was:.2f} becomes {now:.2f}")
                entry["update"]["daily_budget_micros"] = payload["daily_budget_micros"]
                entry["update"]["budget_resource"] = theirs["budget_resource"]
        if entry["changes"]:
            entry["action"] = UPDATE
        if theirs["status"] == "ENABLED":
            push.notes.append(
                f"The campaign for {label} is running on Google. What a push changes takes effect at once."
            )

    wanted = {entry["id"] for entry in push.campaigns}
    kept = [campaign for campaign_id, campaign in there.items() if campaign_id not in wanted]
    if kept and channel in CHANNELS:
        names = ", ".join(sorted(campaign["name"] for campaign in kept))
        push.notes.append(
            f"Earlier pushes made campaigns for languages the line no longer has ({names}). They are left as they "
            "are, with the budget they have, and what they spend still counts for this line. Pause or remove them in "
            "Google Ads if they should not spend."
        )
    if any(entry["action"] == CREATE for entry in push.campaigns):
        push.notes.append(
            "The campaigns arrive empty: ad groups, keywords and ads are made in Google Ads. Bidding is set to "
            "Maximise clicks and can be changed there."
        )
    if push.existing_campaign and not push.blockers and not push.work:
        push.blockers.append("Google Ads already has this line as it is planned: nothing to create or change.")
    return push


def describe(push) -> dict:
    """The plan in the planner's terms, for the preview."""
    row = push.row
    account = row.ad_account
    currency = (account.currency if account else "") or row.plan.currency

    def day(value: str | None) -> str:
        found = _day(value) if value else None
        return found.strftime("%d.%m.%Y") if found else ""

    return {
        "platform": "google",
        "platformName": "Google Ads",
        "account": (account.name or account.platform_account_id) if account else "",
        "currency": currency,
        "type": plans.OBJECTIVES.get((row.settings or {}).get("objective", ""), ""),
        "country": COUNTRY,
        "campaigns": [
            {
                "language": plans.LANGUAGES.get(entry["language"], entry["language"]),
                "name": entry["payload"]["name"],
                "daily": (
                    float(Decimal(entry["payload"]["daily_budget_micros"]) / 1_000_000)
                    if "daily_budget_micros" in entry["payload"]
                    else None
                ),
                "total": float(entry["amount"]) if entry.get("amount") is not None else None,
                "days": entry.get("days"),
                "start": day(entry["payload"].get("start")),
                "end": day(entry["payload"].get("end")),
                "action": entry["action"],
                "changes": entry["changes"],
            }
            for entry in push.campaigns
        ],
        "blockers": push.blockers,
        "notes": push.notes,
        "existingCampaign": push.existing_campaign,
        "work": push.work,
    }


def _client(row: AdPlanRow, provider=None):
    account = row.ad_account
    assert account is not None
    connection = account.connection
    provider = provider or get_ads_provider_for_org(connection.platform, connection.organization_id)
    return provider, connection.access_token, account.platform_account_id


def prepare(row: AdPlanRow, provider=None):
    """``build`` with what it needs from Google: what the line already has there, and what the connection may do."""
    from .push import PushError

    provider, token, account_id = _client(row, provider)
    try:
        remote = fetch_remote(row, provider)
    except ProviderError as exc:
        raise PushError(f"Google Ads could not be asked what exists for this line. {exc}") from exc
    return build(row, remote=remote, role=provider.access_role(token, account_id))


def check(row: AdPlanRow, provider=None) -> str:
    """Have Google check what a push would send, creating and changing nothing. Returns "" when it would be accepted."""
    from .push import CREATE, UPDATE, PushError

    push = prepare(row, provider)
    if push.blockers:
        raise PushError(push.blockers[0])
    provider, token, account_id = _client(row, provider)
    for entry in push.campaigns:
        try:
            if entry["action"] == CREATE:
                provider.create_campaign(token, account_id, entry["payload"], validate_only=True)
            elif entry["action"] == UPDATE:
                provider.update_campaign(token, account_id, entry["id"], entry["update"], validate_only=True)
        except ProviderError as exc:
            return f"{plans.LANGUAGES.get(entry['language'], entry['language'])}: {exc}"
    return ""


def execute(row: AdPlanRow, user, provider=None) -> AdPushLog:
    """Create or change the line's campaigns, one per language, and keep the line linked to them.

    Raises ``PushError``. Whatever was done before a failure stays on Google
    and is recorded on the line and in the log; pushing again carries on from
    there, and nothing is created twice.
    """
    from .push import CREATE, KEEP, UPDATE, PushError

    with transaction.atomic():
        # Two people pressing the button at once must not make the campaigns twice.
        row = (
            AdPlanRow.objects.select_for_update(of=("self",))
            .select_related("plan__workspace", "ad_account__connection")
            .get(pk=row.pk)
        )
        push = prepare(row, provider)
        if push.blockers:
            raise PushError(push.blockers[0])
        provider, token, account_id = _client(row, provider)
        sent = [
            {"action": entry["action"], "language": entry["language"], **entry["payload"]} for entry in push.campaigns
        ]
        log = AdPushLog(row=row, ad_account=row.ad_account, user=user, line_name=row.name, request={"campaigns": sent})
        log.status, log.result = AdPushLog.Status.DONE, {"campaign_id": "", "campaigns": {}}
        if not push.existing_campaign:
            row.pushed_campaigns, row.pushed_adsets, row.pushed_ads = {}, {}, {}
        failure: PushError | None = None
        for entry in push.campaigns:
            label = plans.LANGUAGES.get(entry["language"], entry["language"])
            try:
                if entry["action"] == CREATE:
                    entry["id"] = provider.create_campaign(token, account_id, entry["payload"])
                    row.pushed_campaigns[entry["language"]] = entry["id"]
                    if row.platform_campaign_id not in row.pushed_campaigns.values():
                        row.platform_campaign_id, row.platform_adset_id = entry["id"], ""
                    # Straight away: whatever happens next, the line knows its campaigns.
                    row.save(
                        update_fields=[
                            "platform_campaign_id",
                            "platform_adset_id",
                            "pushed_campaigns",
                            "pushed_adsets",
                            "pushed_ads",
                            "updated_at",
                        ]
                    )
                    AdCampaign.objects.update_or_create(
                        ad_account=row.ad_account,
                        platform_campaign_id=entry["id"],
                        defaults={
                            "name": entry["payload"]["name"],
                            "objective": entry["payload"]["channel"],
                            "status": "PAUSED",
                            "last_seen_at": timezone.now(),
                        },
                    )
                elif entry["action"] == UPDATE:
                    provider.update_campaign(token, account_id, entry["id"], entry["update"])
                    if "name" in entry["update"]:
                        AdCampaign.objects.filter(ad_account=row.ad_account, platform_campaign_id=entry["id"]).update(
                            name=entry["payload"]["name"]
                        )
            except ProviderError as exc:
                exist = ", ".join(plans.LANGUAGES.get(code, code) for code in row.pushed_campaigns) or "none"
                verb = "created" if entry["action"] == CREATE else "changed"
                log.status = AdPushLog.Status.PARTIAL if row.pushed_campaigns else AdPushLog.Status.FAILED
                log.error = str(exc)
                failure = PushError(
                    f"The campaign for {label} could not be {verb}: {exc} Campaigns that exist: {exist}. "
                    "Correct the line and push again; nothing is created twice."
                    if row.pushed_campaigns
                    else f"Nothing was created. {exc}"
                )
                break
            if entry["action"] != KEEP:
                log.result["campaigns"][entry["language"]] = entry["id"]
        log.result["campaign_id"] = row.platform_campaign_id
        log.save()
    # Outside the transaction: the log and the line's links are kept when the push is reported as failed.
    if failure:
        raise failure
    return log
