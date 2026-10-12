"""Google Ads client: what it asks Google and how it reads the answers."""

from datetime import date
from decimal import Decimal

import httpx
import pytest

from providers.ads.google import GoogleAdsProvider
from providers.exceptions import APIError, RateLimitError, TokenExpiredError

KEY = '{"type": "service_account", "client_email": "sa@p.iam.gserviceaccount.com", "private_key": "k", "token_uri": "https://t", "project_id": "p"}'
CUSTOMER = {
    "customer": {
        "id": "111",
        "descriptiveName": "Client",
        "currencyCode": "CHF",
        "timeZone": "Europe/Zurich",
        "status": "ENABLED",
    }
}


@pytest.fixture
def google(monkeypatch):
    """A client whose calls are answered from ``answers`` (by a word in the query) and recorded in ``asked``."""
    provider = GoogleAdsProvider()
    provider.asked = []
    provider.answers = {}

    def call(method, path, access_token, json=None):
        provider.asked.append((method, path, (json or {}).get("query", "")))
        if path == "customers:listAccessibleCustomers":
            return {"resourceNames": ["customers/111"]}
        query = (json or {}).get("query", "")
        for word, rows in provider.answers.items():
            if word in query:
                return {"results": rows}
        return {"results": [CUSTOMER]}

    monkeypatch.setattr(provider, "_call", call)
    monkeypatch.setattr(provider, "_bearer", lambda access_token: "bearer")
    return provider


def test_the_connection_is_a_service_account_key_and_nothing_else(google):
    info = google.inspect_token(KEY)
    assert (info.token_type, info.subject_id, info.app_id, info.expires_at) == (
        "SERVICE_ACCOUNT",
        "sa@p.iam.gserviceaccount.com",
        "p",
        None,
    )
    with pytest.raises(APIError):
        google.inspect_token("EAAB-a-meta-token")
    with pytest.raises(APIError):
        google.inspect_token('{"type": "authorized_user"}')


def test_the_accounts_it_was_added_to_are_listed_with_their_settings(google):
    (account,) = google.list_ad_accounts(KEY)

    assert (account.platform_id, account.name, account.currency, account.timezone_name) == (
        "111",
        "Client",
        "CHF",
        "Europe/Zurich",
    )


def test_campaigns_carry_their_channel_budget_in_rappen_and_local_times(google):
    google.answers["FROM campaign"] = [
        {
            "campaign": {
                "id": "9",
                "name": "yt_awareness_d",
                "status": "ENABLED",
                "advertisingChannelType": "VIDEO",
                "startDateTime": "2026-01-12 00:00:00",
                "endDateTime": "2026-12-31 23:59:59",
            },
            "campaignBudget": {"amountMicros": "25500000", "period": "DAILY"},
        },
        {
            "campaign": {"id": "10", "name": "total", "status": "PAUSED", "advertisingChannelType": "SEARCH"},
            "campaignBudget": {"amountMicros": "1000000", "period": "CUSTOM_PERIOD", "totalAmountMicros": "500000000"},
        },
    ]

    daily, total = google.list_campaigns(KEY, "111")

    assert (daily.objective, daily.status, daily.daily_budget_minor, daily.lifetime_budget_minor) == (
        "VIDEO",
        "ENABLED",
        2550,
        None,
    )
    assert daily.start_time.isoformat() == "2026-01-12T00:00:00+01:00"
    assert (total.daily_budget_minor, total.lifetime_budget_minor, total.start_time) == (None, 50000, None)
    assert "campaign.status != 'REMOVED'" in google.asked[-1][2]


def test_delivery_is_per_ad_group_and_day_and_a_campaign_without_ad_groups_is_not_lost(google):
    google.answers["FROM ad_group"] = [
        {
            "campaign": {"id": "9", "name": "search"},
            "adGroup": {"id": "77", "name": "Keywords"},
            "segments": {"date": "2026-10-04"},
            "metrics": {"costMicros": "2530000", "impressions": "17", "clicks": "1"},
        }
    ]
    google.answers["FROM campaign"] = [
        # The same campaign and day: already counted through its ad group.
        {
            "campaign": {"id": "9", "name": "search"},
            "segments": {"date": "2026-10-04"},
            "metrics": {"costMicros": "2530000", "impressions": "17"},
        },
        # A Performance Max campaign has no ad groups.
        {
            "campaign": {"id": "12", "name": "pmax"},
            "segments": {"date": "2026-10-04"},
            "metrics": {"costMicros": "10000000", "impressions": "400", "clicks": "9"},
        },
    ]

    rows = google.get_daily_spend(KEY, "111", date(2026, 10, 1), date(2026, 10, 5))

    assert [(r.campaign_id, r.adset_id, r.adset_name, r.spend, r.impressions, r.link_clicks) for r in rows] == [
        ("9", "77", "Keywords", Decimal("2.53"), 17, 1),
        ("12", "campaign-12", "Whole campaign", Decimal("10.00"), 400, 9),
    ]
    assert rows[0].date == date(2026, 10, 4)
    assert "BETWEEN '2026-10-01' AND '2026-10-05'" in google.asked[0][2]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (429, {"error": {"message": "Too many", "status": "RESOURCE_EXHAUSTED"}}, RateLimitError),
        (401, {"error": {"message": "Bad token", "status": "UNAUTHENTICATED"}}, TokenExpiredError),
        (
            400,
            {
                "error": {
                    "message": "Request contains an invalid argument.",
                    "details": [{"errors": [{"message": "Unrecognized field."}]}],
                }
            },
            APIError,
        ),
    ],
)
def test_googles_errors_become_the_shared_exceptions_with_its_own_explanation(status, body, expected):
    error = GoogleAdsProvider()._error_for_response(httpx.Response(status, json=body))

    assert type(error) is expected
    if status == 400:
        assert "Unrecognized field." in str(error)


@pytest.fixture
def writer(monkeypatch):
    """A client that records what it sends and answers a creation with a campaign's name."""
    provider = GoogleAdsProvider()
    provider.sent = []

    def call(method, path, access_token, json=None):
        provider.sent.append((path, json))
        return {
            "mutateOperationResponses": [
                {"campaignBudgetResult": {"resourceName": "customers/111/campaignBudgets/5"}},
                {"campaignResult": {"resourceName": "customers/111/campaigns/777"}},
            ]
        }

    monkeypatch.setattr(provider, "_call", call)
    return provider


PAYLOAD = {
    "name": "2026_x_search_d",
    "channel": "SEARCH",
    "status": "PAUSED",
    "daily_budget_micros": 25_000_000,
    "start": "2026-10-12 00:00:00",
    "end": "2026-11-08 23:59:59",
    "languages": [1001],
    "locations": [2756],
    "eu_political": False,
}


def test_a_campaign_is_created_paused_with_its_budget_language_and_country_in_one_call(writer):
    assert writer.create_campaign(KEY, "111", PAYLOAD) == "777"

    ((path, body),) = writer.sent
    budget, campaign, language, country = body["mutateOperations"]
    assert (path, body["validateOnly"]) == ("customers/111/googleAds:mutate", False)
    made = budget["campaignBudgetOperation"]["create"]
    assert (made["amountMicros"], made["explicitlyShared"], made["name"][:17]) == (
        "25000000",
        False,
        "2026_x_search_d #",
    )
    made = campaign["campaignOperation"]["create"]
    assert (made["status"], made["advertisingChannelType"], made["campaignBudget"]) == (
        "PAUSED",
        "SEARCH",
        budget["campaignBudgetOperation"]["create"]["resourceName"],
    )
    assert (made["startDateTime"], made["endDateTime"]) == ("2026-10-12 00:00:00", "2026-11-08 23:59:59")
    assert made["containsEuPoliticalAdvertising"] == "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING"
    assert made["networkSettings"]["targetGoogleSearch"] and not made["networkSettings"]["targetContentNetwork"]
    assert language["campaignCriterionOperation"]["create"] == {
        "campaign": made["resourceName"],
        "language": {"languageConstant": "languageConstants/1001"},
    }
    assert country["campaignCriterionOperation"]["create"]["location"] == {
        "geoTargetConstant": "geoTargetConstants/2756"
    }


def test_a_display_campaign_runs_on_the_display_network_and_a_check_creates_nothing(writer):
    assert writer.create_campaign(KEY, "111", {**PAYLOAD, "channel": "DISPLAY"}, validate_only=True) == ""

    body = writer.sent[0][1]
    network = body["mutateOperations"][1]["campaignOperation"]["create"]["networkSettings"]
    assert body["validateOnly"] is True
    assert network["targetContentNetwork"] and not network["targetGoogleSearch"]


def test_a_change_names_only_the_fields_it_changes_and_never_the_status(writer):
    writer.update_campaign(
        KEY,
        "111",
        "777",
        {
            "end": "2026-11-22 23:59:59",
            "name": "new",
            "daily_budget_micros": 20_000_000,
            "budget_resource": "customers/111/campaignBudgets/5",
        },
    )

    campaign, budget = writer.sent[0][1]["mutateOperations"]
    assert campaign["campaignOperation"] == {
        "update": {"name": "new", "endDateTime": "2026-11-22 23:59:59", "resourceName": "customers/111/campaigns/777"},
        "updateMask": "name,end_date_time",
    }
    assert budget["campaignBudgetOperation"] == {
        "update": {"resourceName": "customers/111/campaignBudgets/5", "amountMicros": "20000000"},
        "updateMask": "amount_micros",
    }
