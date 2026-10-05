"""Check a Meta Marketing API token before, or after, it is stored.

Answers the questions that otherwise only surface as an opaque Graph error
during a sync: is the token valid, is it for our app, does it carry the ads
permissions, which ad accounts does it reach, and which access tier does Meta
grant our app on each.

    META_ADS_TOKEN=<token> python manage.py diagnose_meta_ads
    META_ADS_TOKEN=<token> python manage.py diagnose_meta_ads --save --label "Agency system user"
    META_ADS_TOKEN=<token> python manage.py diagnose_meta_ads --save --assign 1234567890=<workspace-uuid>
    python manage.py diagnose_meta_ads                  # re-check stored connections

The token is read from the environment so it stays out of the shell history and
the process list. Read-only against Meta. Writes locally only with --save.
"""

import json
import os
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.ads.models import AdAccount, AdConnection, AdPlatform
from apps.ads.services import get_ads_provider_for_org, save_connection
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace
from providers.exceptions import ProviderError

TOKEN_ENV_VAR = "META_ADS_TOKEN"

# Reading is all the sync needs. A token without ``ads_management`` is a valid,
# deliberately read-only connection: no bug on our side can change a campaign
# through it, which matters when the token reaches live client accounts.
READ_SCOPE = "ads_read"
WRITE_SCOPE = "ads_management"

EXPIRY_WARNING_WINDOW = timedelta(days=7)

# Each probe is one insights call against that account's hourly budget, and an
# agency token can reach hundreds of accounts. Enough to show the tier.
MAX_ACCOUNT_PROBES = 25


class Command(BaseCommand):
    help = "Check a Meta Marketing API token: validity, permissions, reachable ad accounts, access tier."

    def add_arguments(self, parser):
        parser.add_argument("--org", help="Organization UUID. Optional when there is exactly one organization.")
        parser.add_argument(
            "--save",
            action="store_true",
            help=f"Store the token from ${TOKEN_ENV_VAR} as a connection if every check passes.",
        )
        parser.add_argument("--label", default="", help="Name for the stored connection (with --save).")
        parser.add_argument(
            "--assign",
            action="append",
            default=[],
            metavar="AD_ACCOUNT_ID=WORKSPACE_UUID",
            help="Assign an ad account to a workspace (with --save). Repeatable.",
        )
        parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    def handle(self, *args, **options):
        organization = self._resolve_org(options["org"])
        token = os.environ.get(TOKEN_ENV_VAR, "").strip()
        assignments = self._parse_assignments(options["assign"], organization)

        if (options["save"] or assignments) and not token:
            raise CommandError(f"--save and --assign need a token in ${TOKEN_ENV_VAR}.")
        if assignments and not options["save"]:
            raise CommandError("--assign only applies together with --save.")

        if options["save"] and organization is None:
            raise CommandError("--save needs --org when there is more than one organization.")

        if token:
            provider = get_ads_provider_for_org(AdPlatform.META, organization.id if organization else None)
            reports = [self._diagnose(provider, token, "token from environment")]
        else:
            connections = AdConnection.objects.filter(platform=AdPlatform.META)
            if organization:
                connections = connections.filter(organization=organization)
            connections = list(connections.order_by("created_at"))
            if not connections:
                raise CommandError(f"No token in ${TOKEN_ENV_VAR} and no stored Meta ads connections to check.")
            reports = [
                self._diagnose(
                    get_ads_provider_for_org(AdPlatform.META, c.organization_id),
                    c.access_token,
                    f"{c} ({c.id})",
                    connection=c,
                )
                for c in connections
            ]

        failed = any(check["ok"] is False for report in reports for check in report["checks"])

        if options["save"] and not failed:
            report = reports[0]
            connection = save_connection(
                organization=organization,
                platform=AdPlatform.META,
                access_token=token,
                token_info=report.pop("_token_info"),
                accounts=report.pop("_accounts"),
                access_tiers=report.pop("_access_tiers"),
                label=options["label"],
            )
            for account_id, workspace in assignments.items():
                updated = AdAccount.objects.filter(connection=connection, platform_account_id=account_id).update(
                    workspace=workspace
                )
                if not updated:
                    raise CommandError(f"--assign: the token does not reach ad account {account_id}.")
            report["saved_connection"] = str(connection.id)

        for report in reports:
            for private_key in ("_token_info", "_accounts", "_access_tiers"):
                report.pop(private_key, None)

        if options["json"]:
            self.stdout.write(json.dumps(reports, indent=2, default=str))
        else:
            for report in reports:
                self._print(report)

        # Non-zero exit so this can be used as a probe.
        if failed:
            raise CommandError(
                "One or more checks failed (see above)." + (" Nothing saved." if options["save"] else "")
            )

    # ------------------------------------------------------------------

    def _resolve_org(self, org_id):
        if org_id:
            try:
                return Organization.objects.get(id=org_id)
            except (Organization.DoesNotExist, ValueError) as exc:
                raise CommandError(f"No organization with id {org_id}.") from exc
        organizations = list(Organization.objects.all()[:2])
        if len(organizations) == 1:
            return organizations[0]
        return None

    def _parse_assignments(self, raw_assignments, organization) -> dict:
        assignments = {}
        for raw in raw_assignments:
            account_id, sep, workspace_id = raw.partition("=")
            account_id = account_id.strip().removeprefix("act_")
            if not sep or not account_id or not workspace_id.strip():
                raise CommandError(f"--assign expects AD_ACCOUNT_ID=WORKSPACE_UUID, got {raw!r}.")
            try:
                workspace = Workspace.objects.get(id=workspace_id.strip())
            except (Workspace.DoesNotExist, ValueError) as exc:
                raise CommandError(f"--assign: no workspace with id {workspace_id}.") from exc
            if organization and workspace.organization_id != organization.id:
                raise CommandError(f"--assign: workspace {workspace.name} belongs to another organization.")
            assignments[account_id] = workspace
        return assignments

    def _diagnose(self, provider, token, subject, connection=None) -> dict:
        report: dict = {"subject": subject, "checks": [], "_token_info": None, "_accounts": [], "_access_tiers": {}}

        def check(name, ok, detail):
            report["checks"].append({"name": name, "ok": ok, "detail": detail})

        if not provider.app_id or not provider.app_secret:
            check(
                "app credentials",
                False,
                "PLATFORM_FACEBOOK_APP_ID / PLATFORM_FACEBOOK_APP_SECRET are not set and the organization has no "
                "Facebook platform credential",
            )
            return report
        check("app credentials", True, f"app {provider.app_id}")

        if not self._check_token(provider, token, check, report):
            self._record(connection, report)
            return report
        self._check_ad_accounts(provider, token, check, report)
        self._record(connection, report)
        return report

    def _check_token(self, provider, token, check, report) -> bool:
        try:
            info = provider.inspect_token(token)
        except ProviderError as exc:
            check("token", False, f"could not inspect the token: {exc}")
            return False
        report["_token_info"] = info

        if not info.is_valid:
            reason = (info.raw.get("error") or {}).get("message") or "Meta reports it as invalid"
            check("token", False, reason)
            return False
        check("token", True, f"valid, type {info.token_type or 'unknown'}, acts as {info.subject_id or 'unknown'}")

        check(
            "token app",
            info.app_id == provider.app_id,
            f"issued for app {info.app_id}"
            + ("" if info.app_id == provider.app_id else f", but this deployment is configured for {provider.app_id}"),
        )

        if info.expires_at is None:
            check("token expiry", True, "does not expire")
        else:
            remaining = info.expires_at - timezone.now()
            check(
                "token expiry",
                remaining > EXPIRY_WARNING_WINDOW,
                f"expires {info.expires_at:%Y-%m-%d %H:%M} UTC ({max(remaining.days, 0)} day(s) left)",
            )

        can_read = READ_SCOPE in info.scopes
        check(
            f"permission {READ_SCOPE}",
            can_read,
            "granted" if can_read else "missing: spend and performance cannot be read",
        )
        check(
            f"permission {WRITE_SCOPE}",
            None,
            "granted: this token can create and change ads on every account listed below"
            if WRITE_SCOPE in info.scopes
            else "not granted: read-only connection, campaigns cannot be created or changed",
        )
        check(
            "permission business_management",
            None,
            "granted" if "business_management" in info.scopes else "not granted (only needed to read Business assets)",
        )
        return True

    def _check_ad_accounts(self, provider, token, check, report):
        try:
            accounts = provider.list_ad_accounts(token)
        except ProviderError as exc:
            check("ad accounts", False, f"could not list ad accounts: {exc}")
            return
        report["_accounts"] = accounts

        if not accounts:
            check("ad accounts", False, "the token reaches no ad account; assign one to the system user or person")
            return
        check("ad accounts", True, f"{len(accounts)} reachable")

        # One closed client account among many must not fail the token, so a
        # single account's trouble is reported as INFO; only "none usable" fails.
        usable = 0
        for account in accounts[:MAX_ACCOUNT_PROBES]:
            name = f"ad account {account.platform_id}"
            parts = [
                account.name or "(unnamed)",
                account.currency,
                f"status {account.status}",
                f"spending limit {account.spend_cap} (raw value)" if account.spend_cap else "NO spending limit",
            ]
            if account.business_name:
                parts.append(f"owned by {account.business_name}")
            try:
                probe = provider.probe_ad_account(token, account.platform_id)
            except ProviderError as exc:
                check(name, None, ", ".join(parts) + f"; insights read failed: {exc}")
                continue
            if probe.access_tier:
                report["_access_tiers"][account.platform_id] = probe.access_tier
            parts.append(f"access tier {probe.access_tier or 'not reported'}")
            usable += account.status == "active"
            check(name, True if account.status == "active" else None, ", ".join(parts))

        if not usable:
            check("usable ad accounts", False, "no probed ad account is both active and readable")

        if len(accounts) > MAX_ACCOUNT_PROBES:
            check("ad accounts not probed", None, f"{len(accounts) - MAX_ACCOUNT_PROBES} more (probe cap reached)")

    def _record(self, connection, report):
        """Write the outcome back onto a stored connection."""
        if connection is None:
            return
        failures = [f"{c['name']}: {c['detail']}" for c in report["checks"] if c["ok"] is False]
        connection.status = AdConnection.Status.ERROR if failures else AdConnection.Status.CONNECTED
        connection.last_error = "\n".join(failures)
        connection.last_checked_at = timezone.now()
        connection.save(update_fields=["status", "last_error", "last_checked_at", "updated_at"])

    def _print(self, report):
        self.stdout.write("")
        self.stdout.write(self.style.MIGRATE_HEADING(report["subject"]))
        for item in report["checks"]:
            if item["ok"] is True:
                marker = self.style.SUCCESS("  PASS")
            elif item["ok"] is False:
                marker = self.style.ERROR("  FAIL")
            else:
                marker = "  INFO"
            self.stdout.write(f"{marker}  {item['name']}: {item['detail']}")
        if report.get("saved_connection"):
            self.stdout.write(self.style.SUCCESS(f"  Saved as connection {report['saved_connection']}"))
