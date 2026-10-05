"""Meta Marketing API client (Facebook and Instagram ads).

Runs on the same Meta app as ``FacebookProvider`` and the same Graph version,
but with a different token: organic accounts hold *Page* tokens, which cannot
call the Marketing API. This client takes a user or system-user token carrying
``ads_read`` / ``ads_management``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

import httpx

from providers.base import REQUEST_TIMEOUT
from providers.exceptions import APIError, ProviderError, RateLimitError, TokenExpiredError

from .base import AdsProvider
from .types import AdAccountInfo, AdAccountProbe, AdsTokenInfo, CampaignInfo, SpendRow

logger = logging.getLogger(__name__)

BASE_URL = "https://graph.facebook.com/v25.0"

AD_ACCOUNTS_PAGE_SIZE = 100
CAMPAIGNS_PAGE_SIZE = 200
INSIGHTS_PAGE_SIZE = 500
# Every list is paginated. Follow cursors, but stop somewhere rather than walk a
# broken cursor chain forever, and fail when the cap is hit: a silently partial
# list of spend rows is a wrong total, which is worse than no total.
MAX_PAGES = 50

CAMPAIGN_FIELDS = "id,name,objective,effective_status,daily_budget,lifetime_budget,start_time,stop_time"
INSIGHTS_FIELDS = "campaign_id,campaign_name,adset_id,adset_name,spend,impressions,clicks,inline_link_clicks"

AD_ACCOUNT_FIELDS = "account_id,name,currency,timezone_name,account_status,business{id,name},spend_cap"

# Graph ``account_status`` values. Anything not listed is kept as the number.
ACCOUNT_STATUS_LABELS: dict[int | None, str] = {
    1: "active",
    2: "disabled",
    3: "unsettled",
    7: "pending_risk_review",
    8: "pending_settlement",
    9: "in_grace_period",
    100: "pending_closure",
    101: "closed",
}

# The Marketing API reports throttling as a Graph error code on an HTTP 400,
# not as a 429: 4 (app), 17 (user), 613 (ad account / custom limits) and the
# 80000-80014 business-use-case range.
THROTTLE_ERROR_CODES = frozenset({4, 17, 613, *range(80000, 80015)})
INVALID_TOKEN_ERROR_CODE = 190


class MetaAdsProvider(AdsProvider):
    """Meta Marketing API v25.0 client."""

    @property
    def platform_name(self) -> str:
        return "Meta Ads"

    @property
    def required_scopes(self) -> list[str]:
        return ["ads_read", "ads_management"]

    # The Meta app credentials are stored under either spelling, see
    # ``apps.credentials.models.REQUIRED_CREDENTIAL_KEYS``.
    @property
    def app_id(self) -> str:
        return str(self.credentials.get("client_id") or self.credentials.get("app_id") or "").strip()

    @property
    def app_secret(self) -> str:
        return str(self.credentials.get("client_secret") or self.credentials.get("app_secret") or "").strip()

    # ------------------------------------------------------------------
    # Token
    # ------------------------------------------------------------------

    def inspect_token(self, access_token: str) -> AdsTokenInfo:
        """Ask Meta what a token is: type, validity, expiry and scopes.

        Goes through ``/debug_token`` with an app token rather than
        ``/me/permissions``, because that edge does not exist for a system user.
        """
        if not self.app_id or not self.app_secret:
            raise APIError(
                "App credentials are required to inspect a Meta token",
                platform=self.platform_name,
            )
        resp = self._request(
            "GET",
            f"{BASE_URL}/debug_token",
            params={"input_token": access_token, "access_token": f"{self.app_id}|{self.app_secret}"},
        )
        data = resp.json().get("data") or {}
        # ``expires_at`` is 0 for a token that never expires.
        expires_ts = data.get("expires_at") or 0
        return AdsTokenInfo(
            is_valid=bool(data.get("is_valid")),
            token_type=str(data.get("type") or ""),
            app_id=str(data.get("app_id") or ""),
            subject_id=str(data.get("user_id") or ""),
            scopes=set(data.get("scopes") or []),
            expires_at=datetime.fromtimestamp(expires_ts, tz=UTC) if expires_ts else None,
            raw=data,
        )

    # ------------------------------------------------------------------
    # Ad accounts
    # ------------------------------------------------------------------

    def list_ad_accounts(self, access_token: str) -> list[AdAccountInfo]:
        """Every ad account the token can reach, following cursors."""
        entries = self._get_all(
            "me/adaccounts", access_token, {"fields": AD_ACCOUNT_FIELDS, "limit": AD_ACCOUNTS_PAGE_SIZE}
        )
        return [self._parse_ad_account(entry) for entry in entries]

    @staticmethod
    def _parse_ad_account(entry: dict) -> AdAccountInfo:
        status = entry.get("account_status")
        business = entry.get("business") or {}
        # Meta reports "0" for "no spending limit".
        spend_cap = str(entry.get("spend_cap") or "")
        return AdAccountInfo(
            platform_id=str(entry.get("account_id") or str(entry.get("id") or "").removeprefix("act_")),
            name=str(entry.get("name") or ""),
            currency=str(entry.get("currency") or ""),
            timezone_name=str(entry.get("timezone_name") or ""),
            status=ACCOUNT_STATUS_LABELS.get(status, "") or str(status if status is not None else ""),
            business_id=str(business.get("id") or ""),
            business_name=str(business.get("name") or ""),
            spend_cap="" if spend_cap in ("", "0") else spend_cap,
            raw=entry,
        )

    def probe_ad_account(self, access_token: str, account_id: str) -> AdAccountProbe:
        """Make one cheap insights read and report the access tier Meta attaches.

        The tier is per app *and* ad account, and Meta only states it in the
        usage header of a real call, so there is nothing to look up instead.
        """
        resp = self._request(
            "GET",
            f"{BASE_URL}/act_{account_id}/insights",
            access_token=access_token,
            params={"date_preset": "today", "fields": "spend"},
        )
        usage = _json_header(resp, "x-fb-ads-insights-throttle") or _json_header(resp, "x-ad-account-usage")
        pct = usage.get("acc_id_util_pct")
        return AdAccountProbe(
            access_tier=str(usage.get("ads_api_access_tier") or ""),
            usage_pct=float(pct) if isinstance(pct, int | float) else None,
        )

    # ------------------------------------------------------------------
    # Campaigns and spend
    # ------------------------------------------------------------------

    def list_campaigns(self, access_token: str, account_id: str) -> list[CampaignInfo]:
        """The account's campaigns. Meta leaves deleted ones out by default."""
        entries = self._get_all(
            f"act_{account_id}/campaigns", access_token, {"fields": CAMPAIGN_FIELDS, "limit": CAMPAIGNS_PAGE_SIZE}
        )
        return [
            CampaignInfo(
                platform_id=str(entry.get("id") or ""),
                name=str(entry.get("name") or ""),
                objective=str(entry.get("objective") or ""),
                status=str(entry.get("effective_status") or ""),
                daily_budget_minor=_to_int(entry.get("daily_budget")),
                lifetime_budget_minor=_to_int(entry.get("lifetime_budget")),
                start_time=_to_datetime(entry.get("start_time")),
                stop_time=_to_datetime(entry.get("stop_time")),
                raw=entry,
            )
            for entry in entries
        ]

    def get_daily_spend(self, access_token: str, account_id: str, since: date, until: date) -> list[SpendRow]:
        """One insights query at ad set level, one row per ad set per day.

        A single query rather than one per campaign: under the limited access
        tier an account's hourly insights budget is small, and the ad set rows
        already carry their campaign.
        """
        entries = self._get_all(
            f"act_{account_id}/insights",
            access_token,
            {
                "level": "adset",
                "time_increment": 1,
                "time_range": json.dumps({"since": since.isoformat(), "until": until.isoformat()}),
                "fields": INSIGHTS_FIELDS,
                "limit": INSIGHTS_PAGE_SIZE,
            },
        )
        rows = []
        for entry in entries:
            try:
                day = date.fromisoformat(str(entry.get("date_start")))
            except ValueError:
                logger.warning("%s insights row without a usable date_start; skipped.", self.platform_name)
                continue
            rows.append(
                SpendRow(
                    date=day,
                    campaign_id=str(entry.get("campaign_id") or ""),
                    campaign_name=str(entry.get("campaign_name") or ""),
                    adset_id=str(entry.get("adset_id") or ""),
                    adset_name=str(entry.get("adset_name") or ""),
                    spend=_to_decimal(entry.get("spend")),
                    impressions=_to_int(entry.get("impressions")) or 0,
                    clicks=_to_int(entry.get("clicks")) or 0,
                    link_clicks=_to_int(entry.get("inline_link_clicks")) or 0,
                )
            )
        return rows

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    def _get_all(self, path: str, access_token: str, params: dict) -> list[dict]:
        """Walk every page of a Graph list edge and return the raw entries."""
        entries: list[dict] = []
        after: str | None = None
        seen_cursors: set[str] = set()

        for _ in range(MAX_PAGES):
            page_params = {**params, "after": after} if after else params
            data = self._request("GET", f"{BASE_URL}/{path}", access_token=access_token, params=page_params).json()
            entries.extend(data.get("data", []))

            paging = data.get("paging") or {}
            next_cursor = (paging.get("cursors") or {}).get("after")
            if not paging.get("next") or not next_cursor or next_cursor in seen_cursors:
                return entries
            seen_cursors.add(next_cursor)
            after = next_cursor

        raise APIError(
            f"{self.platform_name} /{path} did not end within {MAX_PAGES} pages; refusing a partial result",
            platform=self.platform_name,
        )

    def _request(
        self,
        method: str,
        url: str,
        *,
        access_token: str | None = None,
        params: dict | None = None,
        json: dict | None = None,
        timeout: float = REQUEST_TIMEOUT,
    ) -> httpx.Response:
        # Sign every token-bearing call, so the app can run with "Require app
        # secret" switched on. Meta accepts the proof when the setting is off.
        if access_token and self.app_secret:
            proof = hmac.new(self.app_secret.encode(), access_token.encode(), hashlib.sha256).hexdigest()
            params = {**(params or {}), "appsecret_proof": proof}
        return super()._request(method, url, access_token=access_token, params=params, json=json, timeout=timeout)

    def _error_for_response(self, response: httpx.Response) -> ProviderError:
        body = self._safe_json(response)
        raw_error = body.get("error")
        error: dict = raw_error if isinstance(raw_error, dict) else {}
        code = error.get("code")
        message = error.get("message") or response.text[:500]

        if code in THROTTLE_ERROR_CODES:
            return RateLimitError(
                f"{self.platform_name} throttled the request (code {code}): {message}",
                platform=self.platform_name,
                raw_response=body,
            )
        if code == INVALID_TOKEN_ERROR_CODE:
            return TokenExpiredError(
                f"{self.platform_name} rejected the token: {message}",
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=body,
            )
        if not error:
            return super()._error_for_response(response)
        return APIError(
            f"{self.platform_name} API error {response.status_code} (code {code}): {message}",
            status_code=response.status_code,
            platform=self.platform_name,
            raw_response=body,
        )


def _json_header(response: httpx.Response, name: str) -> dict:
    """Parse one of Meta's JSON-valued usage headers; {} when absent or unreadable."""
    value = response.headers.get(name)
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _to_int(value) -> int | None:
    """Graph sends numbers as strings; None for absent or unreadable."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_decimal(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _to_datetime(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None
