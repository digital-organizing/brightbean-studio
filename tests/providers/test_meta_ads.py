"""The Meta Marketing API client: token inspection, ad accounts, error mapping."""

import hashlib
import hmac
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import httpx
import pytest

from providers.ads import get_ads_provider
from providers.ads.meta import MAX_PAGES, MetaAdsProvider
from providers.exceptions import APIError, RateLimitError, TokenExpiredError

CREDS = {"app_id": "app-1", "app_secret": "shh"}


def _resp(payload: dict, status: int = 200, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status, json=payload, headers=headers, request=httpx.Request("GET", "https://graph.facebook.com/")
    )


def _send(provider, response):
    """Run ``provider._request`` against a canned response; return the httpx call kwargs."""
    client = MagicMock()
    client.__enter__.return_value.request.return_value = response
    with patch("providers.ads.base.httpx.Client", return_value=client):
        try:
            provider._request("GET", "https://graph.facebook.com/v25.0/x", access_token="tok", params={"a": "b"})
        finally:
            call = client.__enter__.return_value.request.call_args
    return call.kwargs


def test_registry_builds_the_meta_client():
    assert isinstance(get_ads_provider("meta", CREDS), MetaAdsProvider)
    with pytest.raises(ValueError):
        get_ads_provider("nope")


@pytest.mark.parametrize("creds", [CREDS, {"client_id": "app-1", "client_secret": "shh"}])
def test_app_credentials_are_read_under_either_spelling(creds):
    provider = MetaAdsProvider(creds)
    assert (provider.app_id, provider.app_secret) == ("app-1", "shh")


def test_token_calls_carry_the_appsecret_proof():
    """With "Require app secret" on, Meta refuses an unsigned call."""
    kwargs = _send(MetaAdsProvider(CREDS), _resp({}))

    assert kwargs["params"] == {
        "a": "b",
        "appsecret_proof": hmac.new(b"shh", b"tok", hashlib.sha256).hexdigest(),
    }
    assert kwargs["headers"] == {"Authorization": "Bearer tok"}


def test_inspect_token_reads_a_never_expiring_system_user_token():
    provider = MetaAdsProvider(CREDS)
    provider._request = MagicMock(
        return_value=_resp(
            {
                "data": {
                    "app_id": "app-1",
                    "type": "SYSTEM_USER",
                    "is_valid": True,
                    "expires_at": 0,
                    "user_id": "su-9",
                    "scopes": ["ads_read", "ads_management"],
                }
            }
        )
    )

    info = provider.inspect_token("tok")

    assert info.is_valid and info.token_type == "SYSTEM_USER" and info.subject_id == "su-9"
    assert info.expires_at is None
    assert info.scopes == {"ads_read", "ads_management"}
    # Inspected with the app token, not with the token under inspection.
    assert provider._request.call_args.kwargs["params"] == {"input_token": "tok", "access_token": "app-1|shh"}


def test_inspect_token_converts_an_expiry_timestamp():
    provider = MetaAdsProvider(CREDS)
    provider._request = MagicMock(return_value=_resp({"data": {"is_valid": True, "expires_at": 1_800_000_000}}))

    assert provider.inspect_token("tok").expires_at == datetime.fromtimestamp(1_800_000_000, tz=UTC)


def test_inspect_token_needs_app_credentials():
    with pytest.raises(APIError):
        MetaAdsProvider({}).inspect_token("tok")


def _accounts_page(entries, cursor=None):
    body: dict = {"data": entries}
    if cursor:
        body["paging"] = {"cursors": {"after": cursor}, "next": "https://graph.facebook.com/next"}
    return _resp(body)


def test_list_ad_accounts_follows_cursors_and_parses_entries():
    provider = MetaAdsProvider(CREDS)
    provider._request = MagicMock(
        side_effect=[
            _accounts_page(
                [
                    {
                        "id": "act_111",
                        "account_id": "111",
                        "name": "Client A",
                        "currency": "CHF",
                        "timezone_name": "Europe/Zurich",
                        "account_status": 1,
                        "business": {"id": "b1", "name": "Agency"},
                        "spend_cap": "5000",
                    }
                ],
                cursor="c1",
            ),
            _accounts_page([{"id": "act_222", "account_status": 101, "spend_cap": "0"}]),
        ]
    )

    first, second = provider.list_ad_accounts("tok")

    assert (first.platform_id, first.name, first.currency, first.status) == ("111", "Client A", "CHF", "active")
    assert (first.business_id, first.business_name, first.spend_cap) == ("b1", "Agency", "5000")
    # No account_id field: fall back to the act_-prefixed id. "0" means no cap.
    assert (second.platform_id, second.status, second.spend_cap) == ("222", "closed", "")
    assert provider._request.call_args_list[1].kwargs["params"]["after"] == "c1"


def test_a_repeated_cursor_stops_the_walk():
    provider = MetaAdsProvider(CREDS)
    provider._request = MagicMock(side_effect=lambda *a, **k: _accounts_page([{"account_id": "1"}], cursor="same"))
    assert len(provider.list_ad_accounts("tok")) == 2


def test_a_list_that_never_ends_fails_instead_of_returning_part_of_it():
    """Half the spend rows is a wrong total, not a smaller right one."""
    provider = MetaAdsProvider(CREDS)
    provider._request = MagicMock(
        side_effect=lambda *a, **k: _accounts_page([{"adset_id": "1"}], cursor=f"c{provider._request.call_count}")
    )
    with pytest.raises(APIError, match="partial"):
        provider.get_daily_spend("tok", "111", date(2026, 10, 1), date(2026, 10, 5))
    assert provider._request.call_count == MAX_PAGES


def test_list_campaigns_parses_budgets_and_times():
    provider = MetaAdsProvider(CREDS)
    provider._request = MagicMock(
        return_value=_accounts_page(
            [
                {
                    "id": "c1",
                    "name": "Autumn",
                    "objective": "OUTCOME_TRAFFIC",
                    "effective_status": "PAUSED",
                    "daily_budget": "2500",
                    "start_time": "2026-09-01T00:00:00+0200",
                },
                {"id": "c2"},
            ]
        )
    )

    first, second = provider.list_campaigns("tok", "111")

    assert (first.platform_id, first.name, first.objective, first.status) == (
        "c1",
        "Autumn",
        "OUTCOME_TRAFFIC",
        "PAUSED",
    )
    assert (first.daily_budget_minor, first.lifetime_budget_minor) == (2500, None)
    assert first.start_time == datetime.fromisoformat("2026-09-01T00:00:00+02:00") and first.stop_time is None
    assert (second.name, second.daily_budget_minor, second.start_time) == ("", None, None)
    assert provider._request.call_args.args[1].endswith("/act_111/campaigns")


def test_get_daily_spend_asks_for_ad_set_rows_per_day_and_parses_them():
    provider = MetaAdsProvider(CREDS)
    provider._request = MagicMock(
        return_value=_accounts_page(
            [
                {
                    "campaign_id": "c1",
                    "campaign_name": "Autumn",
                    "adset_id": "a1",
                    "adset_name": "Zurich",
                    "spend": "12.34",
                    "impressions": "1000",
                    "clicks": "17",
                    "inline_link_clicks": "9",
                    "date_start": "2026-10-03",
                    "date_stop": "2026-10-03",
                },
                # No clicks field at all on a day without clicks; no date is unusable.
                {"campaign_id": "c1", "adset_id": "a1", "spend": "0.5", "impressions": "3", "date_start": "2026-10-04"},
                {"campaign_id": "c1", "adset_id": "a1", "spend": "1"},
            ]
        )
    )

    first, second = provider.get_daily_spend("tok", "111", date(2026, 10, 1), date(2026, 10, 5))

    assert (first.date, first.campaign_id, first.adset_id, first.adset_name) == (
        date(2026, 10, 3),
        "c1",
        "a1",
        "Zurich",
    )
    assert (first.spend, first.impressions, first.clicks, first.link_clicks) == (Decimal("12.34"), 1000, 17, 9)
    assert (second.spend, second.clicks, second.link_clicks) == (Decimal("0.5"), 0, 0)
    assert "inline_link_clicks" in provider._request.call_args.kwargs["params"]["fields"]
    params = provider._request.call_args.kwargs["params"]
    assert (params["level"], params["time_increment"]) == ("adset", 1)
    assert json.loads(params["time_range"]) == {"since": "2026-10-01", "until": "2026-10-05"}


def test_probe_reads_the_access_tier_from_the_usage_header():
    provider = MetaAdsProvider(CREDS)
    header = json.dumps({"app_id_util_pct": 1, "acc_id_util_pct": 12.5, "ads_api_access_tier": "development_access"})
    provider._request = MagicMock(return_value=_resp({"data": []}, headers={"x-fb-ads-insights-throttle": header}))

    probe = provider.probe_ad_account("tok", "111")

    assert (probe.access_tier, probe.usage_pct) == ("development_access", 12.5)
    assert provider._request.call_args.args[1].endswith("/act_111/insights")


def test_probe_tolerates_a_missing_or_garbled_header():
    provider = MetaAdsProvider(CREDS)
    provider._request = MagicMock(return_value=_resp({"data": []}, headers={"x-fb-ads-insights-throttle": "{nope"}))

    probe = provider.probe_ad_account("tok", "111")

    assert (probe.access_tier, probe.usage_pct) == ("", None)


@pytest.mark.parametrize(
    ("code", "expected"),
    [(17, RateLimitError), (613, RateLimitError), (80004, RateLimitError), (190, TokenExpiredError), (100, APIError)],
)
def test_graph_error_codes_map_to_exceptions(code, expected):
    """Meta throttles with an error code on a 400, never with a 429."""
    with pytest.raises(expected) as excinfo:
        _send(MetaAdsProvider(CREDS), _resp({"error": {"code": code, "message": "boom"}}, status=400))

    assert type(excinfo.value) is expected
    assert "boom" in str(excinfo.value)


def test_a_non_graph_error_body_still_raises_an_api_error():
    with pytest.raises(APIError) as excinfo:
        _send(MetaAdsProvider(CREDS), httpx.Response(502, text="bad gateway"))
    assert excinfo.value.status_code == 502


def test_metas_own_explanation_is_part_of_the_error():
    body = {
        "error": {
            "message": "Invalid parameter",
            "code": 100,
            "error_user_title": "Special Ad Category Errors",
            "error_user_msg": "You haven't been authorized to run ads about social issues, elections or politics.",
        }
    }
    with pytest.raises(APIError) as excinfo:
        _send(MetaAdsProvider(CREDS), httpx.Response(400, json=body))
    assert "Special Ad Category Errors" in str(excinfo.value) and "haven't been authorized" in str(excinfo.value)


def test_creating_sends_the_payload_and_validate_only_adds_the_option(monkeypatch):
    sent = []

    def fake_request(self, method, url, **kwargs):
        sent.append((method, url, kwargs["json"]))
        return httpx.Response(
            200, json={"id": "c-1"} if "execution_options" not in kwargs["json"] else {"success": True}
        )

    monkeypatch.setattr(MetaAdsProvider, "_request", fake_request)
    provider = MetaAdsProvider(CREDS)

    assert provider.create_campaign("tok", "111", {"name": "x", "status": "PAUSED"}) == "c-1"
    assert provider.create_adset("tok", "111", {"name": "y"}, validate_only=True) == ""
    assert sent[0][1].endswith("/act_111/campaigns") and "execution_options" not in sent[0][2]
    assert sent[1][1].endswith("/act_111/adsets") and sent[1][2]["execution_options"] == ["validate_only"]
