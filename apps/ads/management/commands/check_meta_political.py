"""Ask Meta whether a token may place ads about social issues, elections or politics.

    META_ADS_TOKEN=<token> python manage.py check_meta_political \\
        --account 552059439950062 --campaign 120249543805190491

Sends one ad set to Meta as ``validate_only``: Meta checks it and creates
nothing. The campaign must already exist in the ad account and be declared
under the political category. Only an ad account that is switched on for
writing is accepted, so a personal token cannot be pointed at a client's
account by mistake. The token is read from the environment and not stored.
"""

import datetime as dt
import os

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.ads.models import AdAccount
from apps.ads.push import COUNTRY, LOCALES
from apps.ads.services import get_ads_provider_for_org
from providers.exceptions import ProviderError

TOKEN_ENV_VAR = "META_ADS_TOKEN"


class Command(BaseCommand):
    help = "Check, without creating anything, whether a token may create an ad set in a political campaign."

    def add_arguments(self, parser):
        parser.add_argument("--account", required=True, help="Ad account ID (must be switched on for writing).")
        parser.add_argument("--campaign", required=True, help="ID of an existing political-category campaign in it.")

    def handle(self, *args, **options):
        token = os.environ.get(TOKEN_ENV_VAR, "").strip()
        if not token:
            raise CommandError(f"Set {TOKEN_ENV_VAR} to the token to check.")
        account_id = options["account"].strip().removeprefix("act_")
        account = AdAccount.objects.filter(platform_account_id=account_id).select_related("connection").first()
        if account is None or not account.allow_push:
            raise CommandError("Use an ad account that is known here and switched on for writing (the test account).")

        connection = account.connection
        provider = get_ads_provider_for_org(connection.platform, connection.organization_id)
        info = provider.inspect_token(token)
        self.stdout.write(f"Token: {info.token_type or 'unknown type'}, valid: {info.is_valid}")
        if "ads_management" not in info.scopes:
            raise CommandError(
                "The token lacks the ads_management permission; Meta would refuse for that reason alone."
            )

        end = timezone.now() + dt.timedelta(days=14)
        payload = {
            "name": "check only, not created",
            "campaign_id": options["campaign"].strip(),
            "status": "PAUSED",
            "optimization_goal": "REACH",
            "billing_event": "IMPRESSIONS",
            "end_time": end.isoformat(timespec="seconds"),
            "targeting": {"geo_locations": {"countries": [COUNTRY]}, "locales": LOCALES["de"]},
        }
        try:
            provider.create_adset(token, account_id, payload, validate_only=True)
        except ProviderError as exc:
            self.stdout.write(self.style.ERROR(f"Meta would refuse: {exc}"))
            return
        self.stdout.write(
            self.style.SUCCESS(
                "Meta accepts an ad set in this political campaign from this token. Nothing was created."
            )
        )
