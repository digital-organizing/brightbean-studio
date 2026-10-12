"""Google Ads API client (Search, Display, YouTube and the rest of Google's ad inventory).

Access belongs to a Google Cloud project: developer tokens were retired in
September 2026. The connection is a *service account* of that project, added as
a user to the ad accounts it should reach. Its JSON key plays the part a
long-lived token plays for Meta: it is what an ``AdConnection`` stores, and it
is passed to every method here as ``access_token``. A short-lived bearer token
is made from it on demand.

It reads accounts, campaigns and daily delivery, and it creates and changes
campaigns (with their budget, language and country) for the push.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import jwt

from providers.exceptions import APIError, ProviderError, RateLimitError, TokenExpiredError

from .base import AdsProvider
from .types import (
    ZERO_DECIMAL_CURRENCIES,
    AdAccountInfo,
    AdAccountProbe,
    AdsTokenInfo,
    CampaignInfo,
    SpendRow,
)

logger = logging.getLogger(__name__)

API_VERSION = "v25"
BASE_URL = f"https://googleads.googleapis.com/{API_VERSION}"
SCOPE = "https://www.googleapis.com/auth/adwords"
TOKEN_LIFETIME = 3600
# Google sends money as millionths of the account's currency.
MICROS = Decimal(1_000_000)
MAX_PAGES = 200

# Bearer tokens by service account, so an hourly sync of several accounts
# signs one assertion, not one per call: {client_email: (token, good until)}.
_BEARERS: dict[str, tuple[str, float]] = {}


class GoogleAdsProvider(AdsProvider):
    """Google Ads API client over REST."""

    @property
    def platform_name(self) -> str:
        return "Google Ads"

    @property
    def required_scopes(self) -> list[str]:
        return [SCOPE]

    # ------------------------------------------------------------------
    # The service account
    # ------------------------------------------------------------------

    def _key(self, access_token: str) -> dict:
        try:
            key = json.loads(access_token)
        except (TypeError, ValueError) as exc:
            raise APIError(
                "The Google Ads connection is not a service account key", platform=self.platform_name
            ) from exc
        if not isinstance(key, dict) or key.get("type") != "service_account" or not key.get("private_key"):
            raise APIError("The Google Ads connection is not a service account key", platform=self.platform_name)
        return key

    def _bearer(self, access_token: str) -> str:
        """A bearer token for the service account, signed with its key and good for an hour."""
        key = self._key(access_token)
        cached = _BEARERS.get(key["client_email"])
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        now = int(time.time())
        assertion = jwt.encode(
            {
                "iss": key["client_email"],
                "scope": SCOPE,
                "aud": key["token_uri"],
                "iat": now,
                "exp": now + TOKEN_LIFETIME,
            },
            key["private_key"],
            algorithm="RS256",
            headers={"kid": key.get("private_key_id", "")},
        )
        with httpx.Client(timeout=30) as client:
            response = client.post(
                key["token_uri"],
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            )
        if response.status_code >= 400:
            raise TokenExpiredError(
                f"Google did not accept the service account key: {response.text[:300]}",
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=self._safe_json(response),
            )
        token = response.json()["access_token"]
        _BEARERS[key["client_email"]] = (token, now + int(response.json().get("expires_in", TOKEN_LIFETIME)))
        return token

    def inspect_token(self, access_token: str) -> AdsTokenInfo:
        """Check that the key is a service account's and that Google issues a token for it."""
        key = self._key(access_token)
        self._bearer(access_token)
        return AdsTokenInfo(
            is_valid=True,
            token_type="SERVICE_ACCOUNT",
            app_id=str(key.get("project_id", "")),
            subject_id=str(key["client_email"]),
            scopes={SCOPE},
            expires_at=None,
            raw={"project_id": key.get("project_id", ""), "client_id": key.get("client_id", "")},
        )

    # ------------------------------------------------------------------
    # Ad accounts ("customers" in Google's terms)
    # ------------------------------------------------------------------

    def list_ad_accounts(self, access_token: str) -> list[AdAccountInfo]:
        """The ad accounts the service account was added to, with their settings."""
        data = self._call("GET", "customers:listAccessibleCustomers", access_token)
        accounts = []
        for resource in data.get("resourceNames", []):
            customer_id = resource.rsplit("/", 1)[-1]
            try:
                accounts.append(self._describe_account(access_token, customer_id))
            except ProviderError:
                # Listed but not readable (a cancelled account): named, without details.
                accounts.append(AdAccountInfo(platform_id=customer_id))
        return accounts

    def _describe_account(self, access_token: str, customer_id: str) -> AdAccountInfo:
        query = (
            "SELECT customer.id, customer.descriptive_name, customer.currency_code, customer.time_zone, "
            "customer.manager, customer.test_account, customer.status FROM customer"
        )
        rows = self._search(access_token, customer_id, query)
        customer = rows[0].get("customer", {}) if rows else {}
        return AdAccountInfo(
            platform_id=str(customer.get("id") or customer_id),
            name=str(customer.get("descriptiveName") or ""),
            currency=str(customer.get("currencyCode") or ""),
            timezone_name=str(customer.get("timeZone") or ""),
            status=str(customer.get("status") or ""),
            raw=customer,
        )

    def probe_ad_account(self, access_token: str, account_id: str) -> AdAccountProbe:
        """One cheap read. Google reports its access level per project, not per call, so none is returned."""
        self._describe_account(access_token, account_id)
        return AdAccountProbe()

    # ------------------------------------------------------------------
    # Campaigns and delivery
    # ------------------------------------------------------------------

    def list_campaigns(self, access_token: str, account_id: str) -> list[CampaignInfo]:
        """Every campaign of the account that was not removed.

        ``objective`` holds the channel (SEARCH, VIDEO, DISPLAY ...): Google's
        closest counterpart to what a campaign is for.
        """
        query = (
            "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
            "campaign.start_date_time, campaign.end_date_time, campaign_budget.amount_micros, "
            "campaign_budget.period, campaign_budget.total_amount_micros "
            "FROM campaign WHERE campaign.status != 'REMOVED'"
        )
        account = self._describe_account(access_token, account_id)
        try:
            zone = ZoneInfo(account.timezone_name or "UTC")
        except (KeyError, ValueError):
            zone = ZoneInfo("UTC")
        # How many of the currency's smallest unit make one whole unit (100, or 1 for yen and the like).
        currency_minor = 1 if account.currency.upper() in ZERO_DECIMAL_CURRENCIES else 100
        campaigns = []
        for row in self._search(access_token, account_id, query):
            campaign = row.get("campaign", {})
            budget = row.get("campaignBudget", {})
            daily = budget.get("amountMicros") if budget.get("period") in (None, "DAILY") else None
            campaigns.append(
                CampaignInfo(
                    platform_id=str(campaign.get("id", "")),
                    name=str(campaign.get("name") or ""),
                    objective=str(campaign.get("advertisingChannelType") or ""),
                    status=str(campaign.get("status") or ""),
                    daily_budget_minor=_micros_to_minor(daily, currency_minor),
                    lifetime_budget_minor=_micros_to_minor(budget.get("totalAmountMicros"), currency_minor),
                    start_time=_to_datetime(campaign.get("startDateTime"), zone),
                    stop_time=_to_datetime(campaign.get("endDateTime"), zone),
                    raw=row,
                )
            )
        return campaigns

    def get_daily_spend(self, access_token: str, account_id: str, since: date, until: date) -> list[SpendRow]:
        """Delivery per ad group per day, in the account's timezone and currency.

        A campaign type without ad groups (Performance Max) is reported as one
        row for the whole campaign, so its spend is not lost.
        """
        period = f"segments.date BETWEEN '{since.isoformat()}' AND '{until.isoformat()}'"
        by_group = self._search(
            access_token,
            account_id,
            "SELECT campaign.id, campaign.name, ad_group.id, ad_group.name, segments.date, metrics.cost_micros, "
            f"metrics.impressions, metrics.clicks FROM ad_group WHERE {period} AND metrics.impressions > 0",
        )
        rows = []
        covered: set[tuple[str, str]] = set()
        for row in by_group:
            campaign, group, metrics = row.get("campaign", {}), row.get("adGroup", {}), row.get("metrics", {})
            day = row["segments"]["date"]
            covered.add((str(campaign.get("id")), day))
            rows.append(
                SpendRow(
                    date=date.fromisoformat(day),
                    campaign_id=str(campaign.get("id", "")),
                    adset_id=str(group.get("id", "")),
                    campaign_name=str(campaign.get("name") or ""),
                    adset_name=str(group.get("name") or ""),
                    spend=_micros(metrics.get("costMicros")),
                    impressions=int(metrics.get("impressions") or 0),
                    # Google counts a click as a click to the destination.
                    clicks=int(metrics.get("clicks") or 0),
                    link_clicks=int(metrics.get("clicks") or 0),
                )
            )
        by_campaign = self._search(
            access_token,
            account_id,
            "SELECT campaign.id, campaign.name, segments.date, metrics.cost_micros, metrics.impressions, "
            f"metrics.clicks FROM campaign WHERE {period} AND metrics.impressions > 0",
        )
        for row in by_campaign:
            campaign, metrics = row.get("campaign", {}), row.get("metrics", {})
            day = row["segments"]["date"]
            if (str(campaign.get("id")), day) in covered:
                continue
            rows.append(
                SpendRow(
                    date=date.fromisoformat(day),
                    campaign_id=str(campaign.get("id", "")),
                    # No ad group to name: the campaign stands in for it.
                    adset_id=f"campaign-{campaign.get('id', '')}",
                    campaign_name=str(campaign.get("name") or ""),
                    adset_name="Whole campaign",
                    spend=_micros(metrics.get("costMicros")),
                    impressions=int(metrics.get("impressions") or 0),
                    clicks=int(metrics.get("clicks") or 0),
                    link_clicks=int(metrics.get("clicks") or 0),
                )
            )
        return rows

    # ------------------------------------------------------------------
    # Creating and changing campaigns
    # ------------------------------------------------------------------

    def create_campaign(self, access_token: str, account_id: str, payload: dict, *, validate_only: bool = False) -> str:
        """Create a campaign with its own daily budget, its languages and its countries, in one call.

        ``payload``: ``name``, ``channel`` (SEARCH or DISPLAY), ``status``,
        ``daily_budget_micros``, ``start`` and ``end`` ("2026-10-12 00:00:00",
        account time; ``start`` may be missing), ``languages`` and ``locations``
        (Google's constant ids) and ``eu_political``. Google takes all of it or
        none of it, so nothing is left half made. Returns the campaign's id, or
        "" when Google was only asked to check.
        """
        customer = f"customers/{account_id}"
        budget, campaign = f"{customer}/campaignBudgets/-1", f"{customer}/campaigns/-2"
        search = payload["channel"] == "SEARCH"
        body: dict = {
            "resourceName": campaign,
            "name": payload["name"],
            "status": payload.get("status", "PAUSED"),
            "advertisingChannelType": payload["channel"],
            "campaignBudget": budget,
            # Maximise clicks: the one bidding that needs neither conversion tracking nor a bid per ad group.
            "targetSpend": {},
            "networkSettings": {
                "targetGoogleSearch": search,
                "targetSearchNetwork": search,
                "targetContentNetwork": not search,
                "targetPartnerSearchNetwork": False,
            },
            # People in the country, not people interested in it.
            "geoTargetTypeSetting": {"positiveGeoTargetType": "PRESENCE", "negativeGeoTargetType": "PRESENCE"},
            "containsEuPoliticalAdvertising": (
                "CONTAINS_EU_POLITICAL_ADVERTISING"
                if payload.get("eu_political")
                else "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING"
            ),
            "endDateTime": payload["end"],
        }
        if payload.get("start"):
            body["startDateTime"] = payload["start"]
        operations: list[dict] = [
            {
                "campaignBudgetOperation": {
                    "create": {
                        "resourceName": budget,
                        # A budget's name must be the only one of its kind in the account, also among removed ones.
                        "name": f"{payload['name']} #{uuid.uuid4().hex[:6]}",
                        "amountMicros": str(payload["daily_budget_micros"]),
                        "deliveryMethod": "STANDARD",
                        "explicitlyShared": False,
                    }
                }
            },
            {"campaignOperation": {"create": body}},
        ]
        for language in payload.get("languages", []):
            criterion = {"campaign": campaign, "language": {"languageConstant": f"languageConstants/{language}"}}
            operations.append({"campaignCriterionOperation": {"create": criterion}})
        for location in payload.get("locations", []):
            criterion = {"campaign": campaign, "location": {"geoTargetConstant": f"geoTargetConstants/{location}"}}
            operations.append({"campaignCriterionOperation": {"create": criterion}})
        data = self._mutate(access_token, account_id, operations, validate_only)
        if validate_only:
            return ""
        for answer in data.get("mutateOperationResponses", []):
            name = (answer.get("campaignResult") or {}).get("resourceName", "")
            if name:
                return name.rsplit("/", 1)[-1]
        raise APIError(f"{self.platform_name} did not say which campaign it created", platform=self.platform_name)

    def update_campaign(
        self, access_token: str, account_id: str, campaign_id: str, changes: dict, *, validate_only: bool = False
    ) -> None:
        """Change a campaign's ``name``, ``start``, ``end`` or ``daily_budget_micros`` (with its ``budget_resource``).

        Never its status: a push does not start or stop anything.
        """
        fields = {"name": "name", "start": "startDateTime", "end": "endDateTime"}
        update = {fields[key]: changes[key] for key in fields if key in changes}
        operations: list[dict] = []
        if update:
            update["resourceName"] = f"customers/{account_id}/campaigns/{campaign_id}"
            mask = ",".join(_snake(key) for key in update if key != "resourceName")
            operations.append({"campaignOperation": {"update": update, "updateMask": mask}})
        if "daily_budget_micros" in changes:
            operations.append(
                {
                    "campaignBudgetOperation": {
                        "update": {
                            "resourceName": changes["budget_resource"],
                            "amountMicros": str(changes["daily_budget_micros"]),
                        },
                        "updateMask": "amount_micros",
                    }
                }
            )
        if operations:
            self._mutate(access_token, account_id, operations, validate_only)

    def get_campaigns(self, access_token: str, account_id: str, campaign_ids: list[str]) -> dict[str, dict]:
        """The named campaigns as they stand, by id. One that was removed is missing from the answer."""
        ids = [str(int(campaign_id)) for campaign_id in campaign_ids]
        if not ids:
            return {}
        query = (
            "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
            "campaign.start_date_time, campaign.end_date_time, campaign.campaign_budget, "
            "campaign_budget.amount_micros, campaign_budget.explicitly_shared "
            f"FROM campaign WHERE campaign.id IN ({', '.join(ids)}) AND campaign.status != 'REMOVED'"
        )
        found = {}
        for row in self._search(access_token, account_id, query):
            campaign, budget = row.get("campaign", {}), row.get("campaignBudget", {})
            found[str(campaign.get("id"))] = {
                "id": str(campaign.get("id")),
                "name": str(campaign.get("name") or ""),
                "status": str(campaign.get("status") or ""),
                "channel": str(campaign.get("advertisingChannelType") or ""),
                "start": str(campaign.get("startDateTime") or ""),
                "end": str(campaign.get("endDateTime") or ""),
                "budget_resource": str(campaign.get("campaignBudget") or ""),
                "daily_budget_micros": int(budget["amountMicros"]) if budget.get("amountMicros") else None,
                "shared_budget": bool(budget.get("explicitlyShared")),
            }
        return found

    def access_role(self, access_token: str, account_id: str) -> str:
        """What the service account may do in the account: READ_ONLY, STANDARD or ADMIN; "" when it cannot be told."""
        try:
            email = str(self._key(access_token)["client_email"]).replace("'", "")
            query = (
                "SELECT customer_user_access.access_role FROM customer_user_access "
                f"WHERE customer_user_access.email_address = '{email}'"
            )
            rows = self._search(access_token, account_id, query)
        except ProviderError:
            return ""
        return str(rows[0].get("customerUserAccess", {}).get("accessRole", "")) if rows else ""

    def _mutate(self, access_token: str, account_id: str, operations: list[dict], validate_only: bool) -> dict:
        body = {"mutateOperations": operations, "validateOnly": validate_only}
        return self._call("POST", f"customers/{account_id}/googleAds:mutate", access_token, json=body)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _search(self, access_token: str, account_id: str, query: str) -> list[dict]:
        """Run a query and return every row, following the pages."""
        rows: list[dict] = []
        page_token = ""
        for _ in range(MAX_PAGES):
            body = {"query": query, **({"pageToken": page_token} if page_token else {})}
            data = self._call("POST", f"customers/{account_id}/googleAds:search", access_token, json=body)
            rows.extend(data.get("results", []))
            page_token = data.get("nextPageToken") or ""
            if not page_token:
                return rows
        raise APIError(
            f"{self.platform_name} search did not end within {MAX_PAGES} pages; refusing a partial result",
            platform=self.platform_name,
        )

    def _call(self, method: str, path: str, access_token: str, json: dict | None = None) -> dict:
        response = self._request(method, f"{BASE_URL}/{path}", access_token=self._bearer(access_token), json=json)
        data = response.json()
        return data if isinstance(data, dict) else {}

    def _error_for_response(self, response: httpx.Response) -> ProviderError:
        body = self._safe_json(response)
        raw_error = body.get("error")
        error: dict = raw_error if isinstance(raw_error, dict) else {}
        message = error.get("message") or response.text[:500]
        # Google explains itself in the details: the first failure's own message.
        for detail in error.get("details") or []:
            for failure in detail.get("errors") or []:
                if failure.get("message"):
                    message = f"{message} {failure['message']}"
                    break
        status = error.get("status", "")
        if response.status_code == 429 or status == "RESOURCE_EXHAUSTED":
            return RateLimitError(
                f"{self.platform_name} throttled the request: {message}", platform=self.platform_name, raw_response=body
            )
        if response.status_code == 401 or status == "UNAUTHENTICATED":
            return TokenExpiredError(
                f"{self.platform_name} rejected the credentials: {message}",
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=body,
            )
        return APIError(
            f"{self.platform_name} API error {response.status_code}: {message}",
            status_code=response.status_code,
            platform=self.platform_name,
            raw_response=body,
        )


def _snake(name: str) -> str:
    """Google's field masks name fields as the API defines them: ``endDateTime`` is ``end_date_time``."""
    return "".join("_" + letter.lower() if letter.isupper() else letter for letter in name)


def _micros(value) -> Decimal:
    return (Decimal(str(value or 0)) / MICROS).quantize(Decimal("0.01"))


def _micros_to_minor(value, factor: int) -> int | None:
    if value in (None, ""):
        return None
    return int(Decimal(str(value)) * factor / MICROS)


def _to_datetime(value, zone: ZoneInfo) -> datetime | None:
    """Google writes account-local times as "2026-01-12 00:00:00", without a zone."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=zone)
    except ValueError:
        return None
