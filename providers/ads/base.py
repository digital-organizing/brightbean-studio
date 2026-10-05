"""Abstract base class for ad platform clients."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import date

import httpx

from providers.base import REQUEST_TIMEOUT
from providers.exceptions import APIError, ProviderError, RateLimitError

from .types import AdAccountInfo, AdAccountProbe, AdsTokenInfo, CampaignInfo, SpendRow

logger = logging.getLogger(__name__)


class AdsProvider(ABC):
    """Client for one ad platform.

    Not a ``SocialProvider``: that interface requires ``publish_post`` and
    ``get_profile`` and is shaped around organic posting. Instantiated with
    app-level credentials; per-connection tokens are passed as arguments.
    """

    def __init__(self, credentials: dict | None = None):
        self.credentials = credentials or {}

    @property
    @abstractmethod
    def platform_name(self) -> str: ...

    @property
    @abstractmethod
    def required_scopes(self) -> list[str]: ...

    @abstractmethod
    def inspect_token(self, access_token: str) -> AdsTokenInfo: ...

    @abstractmethod
    def list_ad_accounts(self, access_token: str) -> list[AdAccountInfo]: ...

    @abstractmethod
    def probe_ad_account(self, access_token: str, account_id: str) -> AdAccountProbe: ...

    @abstractmethod
    def list_campaigns(self, access_token: str, account_id: str) -> list[CampaignInfo]: ...

    @abstractmethod
    def get_daily_spend(self, access_token: str, account_id: str, since: date, until: date) -> list[SpendRow]:
        """Delivery per ad set per day for ``since``..``until`` inclusive. Days without delivery are absent."""

    # ------------------------------------------------------------------
    # HTTP helper
    # ------------------------------------------------------------------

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
        """Make an HTTP request; raise a ``ProviderError`` on 4xx/5xx."""
        headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
        with httpx.Client(timeout=timeout) as client:
            response = client.request(method, url, headers=headers, params=params, json=json)
        if response.status_code >= 400:
            raise self._error_for_response(response)
        return response

    def _error_for_response(self, response: httpx.Response) -> ProviderError:
        """Map an error response to an exception. Same contract as ``SocialProvider``."""
        if response.status_code == 429:
            return RateLimitError(
                f"Rate limit exceeded for {self.platform_name}: {response.text[:500]}",
                platform=self.platform_name,
                raw_response=self._safe_json(response),
            )
        return APIError(
            f"{self.platform_name} API error {response.status_code}: {response.text[:500]}",
            status_code=response.status_code,
            platform=self.platform_name,
            raw_response=self._safe_json(response),
        )

    @staticmethod
    def _safe_json(response: httpx.Response) -> dict:
        try:
            data = response.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}
