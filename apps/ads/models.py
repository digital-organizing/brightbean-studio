"""Ads module models.

Models:
    AdConnection - A token that reaches ad accounts on one ad platform.
    AdAccount - An ad account reachable through a connection.
    AdCampaign - A campaign in an ad account, as last seen on the platform.
    SpendSnapshot - One ad set's delivery on one day.
    AdPlan - A media plan for a workspace.
    AdPlanPhase - A phase of a plan ("Phase 2: Persuasion").
    AdPlanRow - One line of a plan.
    AdPlanView - A saved choice of grid columns, shared in a workspace.
"""

import uuid

from django.conf import settings
from django.db import models

from apps.common.encryption import EncryptedTextField
from apps.common.managers import OrgScopedManager, WorkspaceScopedManager


class AdPlatform(models.TextChoices):
    META = "meta", "Meta (Facebook & Instagram)"


class AdConnection(models.Model):
    """A token for one ad platform, held at organization level.

    Organization-scoped rather than workspace-scoped because one agency token
    (a Meta system user) reaches the ad accounts of many clients. The mapping to
    a workspace lives on ``AdAccount``.
    """

    class Status(models.TextChoices):
        CONNECTED = "connected", "Connected"
        ERROR = "error", "Error"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="ad_connections",
    )
    platform = models.CharField(max_length=20, choices=AdPlatform.choices)
    label = models.CharField(max_length=100, blank=True, default="")
    # Who the token acts as on the platform (Meta: user or system-user ID).
    subject_id = models.CharField(max_length=255)
    # The platform's own word for the token ("SYSTEM_USER", "USER").
    token_type = models.CharField(max_length=30, blank=True, default="")
    access_token = EncryptedTextField()
    # Null means the token does not expire.
    token_expires_at = models.DateTimeField(blank=True, null=True)
    scopes = models.JSONField(default=list, blank=True)

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.CONNECTED)
    last_checked_at = models.DateTimeField(blank=True, null=True)
    last_error = models.TextField(blank=True, default="")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ad_connections",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = OrgScopedManager()

    class Meta:
        db_table = "ads_ad_connection"
        unique_together = [("organization", "platform", "subject_id")]

    def __str__(self):
        return f"{self.label or self.subject_id} ({self.get_platform_display()})"


class AdAccount(models.Model):
    """An ad account a connection can reach.

    Every account the token sees gets a row, so it can be offered for
    assignment. Only accounts with a ``workspace`` are synced or planned against.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(AdConnection, on_delete=models.CASCADE, related_name="ad_accounts")
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ad_accounts",
    )
    # The platform's native ID. Meta: the digits, without the ``act_`` prefix.
    platform_account_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255, blank=True, default="")
    currency = models.CharField(max_length=10, blank=True, default="")
    timezone_name = models.CharField(max_length=63, blank=True, default="")
    status = models.CharField(max_length=40, blank=True, default="")
    business_id = models.CharField(max_length=255, blank=True, default="")
    business_name = models.CharField(max_length=255, blank=True, default="")
    # API access tier the platform reported for our app on this account.
    access_tier = models.CharField(max_length=40, blank=True, default="")

    # Null until the first successful sync, which is what triggers the backfill.
    last_synced_at = models.DateTimeField(blank=True, null=True)
    last_sync_error = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ads_ad_account"
        unique_together = [("connection", "platform_account_id")]

    def __str__(self):
        return f"{self.name or self.platform_account_id} ({self.connection.get_platform_display()})"


class AdCampaign(models.Model):
    """A campaign as last seen on the platform. Read-only mirror, never edited here."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ad_account = models.ForeignKey(AdAccount, on_delete=models.CASCADE, related_name="campaigns")
    platform_campaign_id = models.CharField(max_length=255)
    name = models.CharField(max_length=500, blank=True, default="")
    objective = models.CharField(max_length=60, blank=True, default="")
    # The platform's effective delivery status, verbatim ("ACTIVE", "PAUSED", ...).
    status = models.CharField(max_length=40, blank=True, default="")
    # In the currency's smallest unit; null when the budget is set on the ad sets.
    daily_budget_minor = models.BigIntegerField(blank=True, null=True)
    lifetime_budget_minor = models.BigIntegerField(blank=True, null=True)
    start_time = models.DateTimeField(blank=True, null=True)
    stop_time = models.DateTimeField(blank=True, null=True)
    # A campaign deleted on the platform stops being listed; its row stays, and
    # this stops advancing.
    last_seen_at = models.DateTimeField()

    class Meta:
        db_table = "ads_ad_campaign"
        unique_together = [("ad_account", "platform_campaign_id")]

    def __str__(self):
        return self.name or self.platform_campaign_id


class SpendSnapshot(models.Model):
    """One ad set's delivery on one day, in the ad account's timezone and currency.

    Keyed by platform IDs rather than a foreign key to ``AdCampaign``: spend
    outlives the campaign that produced it, and a deleted campaign still has to
    add up in last month's total.
    """

    ad_account = models.ForeignKey(AdAccount, on_delete=models.CASCADE, related_name="spend_snapshots")
    date = models.DateField()
    platform_campaign_id = models.CharField(max_length=255)
    campaign_name = models.CharField(max_length=500, blank=True, default="")
    platform_adset_id = models.CharField(max_length=255)
    adset_name = models.CharField(max_length=500, blank=True, default="")
    spend = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    impressions = models.BigIntegerField(default=0)
    # All clicks on the ad (reactions, comments, profile visits included).
    clicks = models.BigIntegerField(default=0)
    # Clicks through to the ad's destination.
    link_clicks = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ads_spend_snapshot"
        unique_together = [("ad_account", "date", "platform_adset_id")]
        indexes = [
            models.Index(fields=["ad_account", "platform_campaign_id", "date"], name="idx_spend_campaign_date"),
        ]

    def __str__(self):
        return f"{self.adset_name or self.platform_adset_id} {self.date}: {self.spend}"


class AdPlan(models.Model):
    """A media plan: which ads run where, when, and for how much."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="ad_plans")
    name = models.CharField(max_length=200)
    goal = models.CharField(max_length=500, blank=True, default="")
    # One currency per plan, so its lines can be added up.
    currency = models.CharField(max_length=10)
    # What the client has agreed to spend, before VAT; the lines are planned against it.
    total_budget = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    # In percent (8.1 for 8.1%). Only used to show the total including VAT.
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, blank=True, null=True)
    start_date = models.DateField(blank=True, null=True)
    end_date = models.DateField(blank=True, null=True)
    is_archived = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ad_plans",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = WorkspaceScopedManager()

    class Meta:
        db_table = "ads_ad_plan"
        ordering = ["-created_at"]

    def __str__(self):
        return self.name


class AdPlanPhase(models.Model):
    """A phase of a plan: a stretch of the campaign with its own purpose and dates.

    A model of its own rather than a label on the lines, because the agency
    plans, budgets and reports by phase: a phase exists before it has lines,
    keeps its place when they are moved, and carries dates the lines inherit.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    plan = models.ForeignKey(AdPlan, on_delete=models.CASCADE, related_name="phases")
    name = models.CharField(max_length=200)
    position = models.PositiveIntegerField(default=0)
    start_date = models.DateField(blank=True, null=True)
    end_date = models.DateField(blank=True, null=True)
    # What is set aside for the phase, before VAT. Optional: without it the
    # phase is simply the sum of its lines and has nothing "not yet allocated".
    budget = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ads_ad_plan_phase"
        ordering = ["position", "created_at"]

    def __str__(self):
        return self.name


class AdPlanRow(models.Model):
    """One line of a media plan: a publisher, a targeting, a flight and a cost.

    Shaped after the agency's spreadsheet plans. A line can be for a publisher
    the studio cannot reach (a display network booked by email), so the
    publisher is free text and the connection to a platform is the optional
    ``ad_account``. ``settings`` holds the descriptive columns as structured
    data (see ``apps.ads.plans.SETTINGS_FIELDS``), so the later campaign
    builder adds fields rather than parsing notes.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    plan = models.ForeignKey(AdPlan, on_delete=models.CASCADE, related_name="rows")
    position = models.PositiveIntegerField(default=0)
    # Deleting a phase keeps its lines; they fall back to "no phase".
    phase = models.ForeignKey(AdPlanPhase, on_delete=models.SET_NULL, null=True, blank=True, related_name="rows")
    # Heading the line sits under within its phase ("Consideration", "Zielgruppen-Kampagne").
    section = models.CharField(max_length=200, blank=True, default="")
    name = models.CharField(max_length=500, blank=True, default="")
    publisher = models.CharField(max_length=100, blank=True, default="")
    start_date = models.DateField(blank=True, null=True)
    end_date = models.DateField(blank=True, null=True)
    # Planned price per thousand impressions and planned cost for the whole
    # flight, in the plan's currency. The planned volume is derived from them.
    planned_cpm = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)
    budget = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    settings = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True, default="")

    # The existing campaign / ad set on the platform this line stands for, when
    # there is one. This is what actual delivery is read through. The ad set is
    # optional: a line linked to a campaign alone counts all of its ad sets.
    ad_account = models.ForeignKey(
        AdAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="plan_rows",
    )
    platform_campaign_id = models.CharField(max_length=255, blank=True, default="")
    platform_adset_id = models.CharField(max_length=255, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ads_ad_plan_row"
        ordering = ["position", "created_at"]

    def __str__(self):
        return self.name or f"Line {self.position}"


class AdPlanView(models.Model):
    """A named choice of planner columns ("Reporting", "Client call").

    Belongs to the workspace rather than to one plan or one person: a view is
    how a team looks at its plans, and it should be the same on every plan.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="ad_plan_views")
    name = models.CharField(max_length=60)
    # Column field names as the grid knows them; see ``apps.ads.plans.VIEW_COLUMNS``.
    columns = models.JSONField(default=list)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ad_plan_views",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = WorkspaceScopedManager()

    class Meta:
        db_table = "ads_ad_plan_view"
        ordering = ["name"]
        unique_together = [("workspace", "name")]

    def __str__(self):
        return self.name
