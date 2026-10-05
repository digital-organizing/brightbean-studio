"""Run the ads sync now instead of waiting for the hourly cycle.

    python manage.py sync_ads
    python manage.py sync_ads --account 1234567890 --days 30

Only ad accounts assigned to a workspace are synced. Read-only against the platform.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.ads.sync import sync_assigned_accounts


class Command(BaseCommand):
    help = "Sync campaigns and daily spend for assigned ad accounts."

    def add_arguments(self, parser):
        parser.add_argument("--account", action="append", default=[], help="Only this ad account ID. Repeatable.")
        parser.add_argument(
            "--days", type=int, help="Days of spend to read, ending today. Default: 90 on first sync, then 7."
        )

    def handle(self, *args, **options):
        if options["days"] is not None and options["days"] < 1:
            raise CommandError("--days must be at least 1.")
        account_ids = [a.strip().removeprefix("act_") for a in options["account"]]

        results = sync_assigned_accounts(account_ids=account_ids or None, days=options["days"])
        if not results:
            raise CommandError("No assigned ad accounts on a working connection matched.")

        for result in results:
            label = f"{result.account.name or '(unnamed)'} ({result.account.platform_account_id})"
            if result.error:
                self.stdout.write(self.style.ERROR(f"  FAIL  {label}: {result.error}"))
            else:
                self.stdout.write(
                    self.style.SUCCESS("  OK    ")
                    + f"{label}: {result.campaigns} campaign(s), {result.spend_rows} spend row(s) "
                    f"for {result.since} to {result.until}"
                )
        if any(r.error for r in results):
            raise CommandError("One or more ad accounts failed to sync (see above).")
