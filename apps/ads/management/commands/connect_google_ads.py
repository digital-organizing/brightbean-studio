"""Check a Google Ads service account and, if asked, store it as a connection.

    python manage.py connect_google_ads .secrets/key.json
    python manage.py connect_google_ads .secrets/key.json --save \\
        --label "Agency service account" --assign <customer-id>=<workspace-uuid>

Google Ads access belongs to a Google Cloud project. The service account of
that project is added as a user to each ad account it should reach; this
command lists what it reaches. The key is stored encrypted on the connection,
so the file is not needed afterwards. Only assigned accounts are synced.
Read-only against the platform.
"""

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.ads.models import AdAccount, AdPlatform
from apps.ads.services import get_ads_provider_for_org, save_connection
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace
from providers.exceptions import ProviderError


class Command(BaseCommand):
    help = "Check a Google Ads service account key, list the ad accounts it reaches, and optionally store it."

    def add_arguments(self, parser):
        parser.add_argument("key_file", help="Path to the service account's JSON key.")
        parser.add_argument("--org", help="Organization UUID. Optional when there is exactly one organization.")
        parser.add_argument("--save", action="store_true", help="Store the key as a connection if the check passes.")
        parser.add_argument("--label", default="", help="Name for the stored connection (with --save).")
        parser.add_argument(
            "--assign",
            action="append",
            default=[],
            metavar="CUSTOMER_ID=WORKSPACE_UUID",
            help="Assign an ad account to a workspace (with --save). Repeatable.",
        )

    def handle(self, *args, **options):
        organization = self._resolve_org(options["org"])
        path = Path(options["key_file"])
        if not path.is_file():
            raise CommandError(f"No key file at {path}.")
        key = path.read_text()
        provider = get_ads_provider_for_org(AdPlatform.GOOGLE, organization.id)
        try:
            info = provider.inspect_token(key)
            accounts = provider.list_ad_accounts(key)
        except ProviderError as exc:
            raise CommandError(f"Google did not accept this: {exc}") from exc

        self.stdout.write(f"Service account: {info.subject_id} (project {info.app_id})")
        if not accounts:
            self.stdout.write(
                self.style.WARNING("It reaches no ad account yet. Add it as a user to one in Google Ads.")
            )
        for account in accounts:
            self.stdout.write(
                f"  {account.platform_id}  {account.name or '(no name)'}  {account.currency}  "
                f"{account.timezone_name}  {account.status}"
            )
        if not options["save"]:
            self.stdout.write("Not stored. Run again with --save to keep this connection.")
            return

        assignments = self._parse_assignments(options["assign"], organization, {a.platform_id for a in accounts})
        connection = save_connection(
            organization=organization,
            platform=AdPlatform.GOOGLE,
            access_token=key,
            token_info=info,
            accounts=accounts,
            label=options["label"],
        )
        for customer_id, workspace in assignments.items():
            AdAccount.objects.filter(connection=connection, platform_account_id=customer_id).update(
                workspace=workspace, updated_at=timezone.now()
            )
            self.stdout.write(f"  assigned {customer_id} to workspace “{workspace.name}”")
        self.stdout.write(self.style.SUCCESS(f"Stored as connection “{connection}”. The key file is no longer needed."))

    def _resolve_org(self, org_id):
        if org_id:
            try:
                return Organization.objects.get(id=org_id)
            except (Organization.DoesNotExist, ValueError) as exc:
                raise CommandError(f"No organization {org_id}.") from exc
        organizations = list(Organization.objects.all()[:2])
        if len(organizations) != 1:
            raise CommandError("Name the organization with --org.")
        return organizations[0]

    def _parse_assignments(self, raw, organization, reachable):
        result = {}
        for item in raw:
            customer_id, _, workspace_id = item.partition("=")
            customer_id = customer_id.strip().replace("-", "")
            if customer_id not in reachable:
                raise CommandError(f"The service account does not reach ad account {customer_id}.")
            try:
                result[customer_id] = Workspace.objects.get(id=workspace_id.strip(), organization=organization)
            except (Workspace.DoesNotExist, ValueError) as exc:
                raise CommandError(f"No workspace {workspace_id} in this organization.") from exc
        return result
