"""Ads module models.

Models:
    AdConnection - A token that reaches ad accounts on one ad platform.
    AdAccount - An ad account reachable through a connection.
    AdUserToken - One person's own login to an ad platform, for what only a person may do.
    AdCampaign - A campaign in an ad account, as last seen on the platform.
    SpendSnapshot - One ad set's delivery on one day.
    AdPlan - A media plan for a workspace.
    AdPlanPhase - A phase of a plan ("Phase 2: Persuasion").
    AdPlanRow - One line of a plan.
    AdPlanView - A saved choice of grid columns, shared in a workspace.
    AdCreative - An ad idea ("Keyvisual") that lines of any plan can use.
    AdCreativeVersion - A creative in one language: its text, link and review status.
    AdCreativeAsset - A media file of a version, in one aspect ratio.
    AdPlanRowCreative - A creative used on a line.
    AdReviewApproval - One client contact's decision on a version sent for approval.
    AdReviewAction - The log of what happened to a creative in review.
    AdComment - A comment on a creative, for the team or also for the client.
    AdPushLog - One attempt to create a line's campaign on the platform.
"""

import uuid

from django.conf import settings
from django.db import models

from apps.common.encryption import EncryptedTextField
from apps.common.managers import OrgScopedManager, WorkspaceScopedManager


class AdPlatform(models.TextChoices):
    META = "meta", "Meta (Facebook & Instagram)"
    GOOGLE = "google", "Google Ads (Search, Display, YouTube)"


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


class AdUserToken(models.Model):
    """One person's own access to an ad platform.

    Meta only lets a person who has confirmed their identity place ads about
    social issues, elections or politics; the agency's system user cannot.
    So campaigns of a plan declared political are created with the token of
    whoever pushes them. Nothing else uses it: the sync and every other push
    stay on the organization's ``AdConnection``. A personal token reaches all
    ad accounts its owner can, which is why writes remain limited to accounts
    switched on for writing. It lasts about 60 days, then the person logs in
    again.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ad_user_tokens")
    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="ad_user_tokens"
    )
    platform = models.CharField(max_length=20, choices=AdPlatform.choices)
    # Who the token acts as on the platform, and under what name.
    subject_id = models.CharField(max_length=255)
    subject_name = models.CharField(max_length=255, blank=True, default="")
    access_token = EncryptedTextField()
    # Null means the platform gave no expiry.
    token_expires_at = models.DateTimeField(blank=True, null=True)
    scopes = models.JSONField(default=list, blank=True)
    # Set when the owner was told it is about to expire, so they are told once.
    expiry_notified_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ads_ad_user_token"
        constraints = [
            models.UniqueConstraint(fields=["user", "organization", "platform"], name="ads_user_token_once_per_person"),
        ]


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

    # Writing to an ad account is opt-in per account: nothing is created in
    # one that has not been switched on here.
    allow_push = models.BooleanField(default=False)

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
    # What a campaign on the platform is called before the line's own name:
    # "2025_mietpreisinitiative_" + "fb-ig_action-conversions_leadads_dfi".
    campaign_prefix = models.CharField(max_length=100, blank=True, default="")
    # The platform's special ad categories every campaign of this plan is
    # declared under ("ISSUES_ELECTIONS_POLITICS"); see ``apps.ads.push``.
    special_ad_categories = models.JSONField(default=list, blank=True)
    # The Facebook pages the plan's ads run as: {"": "<page id>"} for every
    # language, {"fr": "<page id>"} for one that has a page of its own.
    pages = models.JSONField(default=dict, blank=True)
    # The Instagram account that goes with each of those pages, keyed the same way.
    instagram_accounts = models.JSONField(default=dict, blank=True)
    # Remarks that apply to the whole plan ("Kantonstargeting: BL, SO, LU").
    notes = models.TextField(blank=True, default="")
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
    # The ad sets this line's push created, by language code: {"de": "1202..."}.
    pushed_adsets = models.JSONField(default=dict, blank=True)
    # Where a platform has no ad sets to split a campaign by language (Google
    # Ads), the push makes one campaign per language: {"de": "2340..."}. The
    # line's delivery is the sum of them; ``platform_campaign_id`` holds the first.
    pushed_campaigns = models.JSONField(default=dict, blank=True)
    # The ads it created, by language and creative: {"de": {"<creative id>": "1202..."}}.
    pushed_ads = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ads_ad_plan_row"
        ordering = ["position", "created_at"]

    def __str__(self):
        return self.name or f"Line {self.position}"


class AdCreative(models.Model):
    """An ad idea, a "Sujet" in the media plans: "Keyvisual", "Testimonial Bäuerin".

    It belongs to the workspace, not to a plan or a line: the same creative
    runs on several lines, and a budget variant of a plan uses the creatives
    of the original. What is shown and said is in its language versions.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="ad_creatives")
    name = models.CharField(max_length=200)
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ad_creatives",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = WorkspaceScopedManager()

    class Meta:
        db_table = "ads_ad_creative"
        ordering = ["name"]

    def __str__(self):
        return self.name


class AdCreativeVersion(models.Model):
    """A creative in one language. This is what a client reviews and approves.

    A language changes the text and usually the picture too, so the text and
    the media files both hang here. ``language`` is empty for a creative that
    is the same in every language. On the platform a version becomes the ad
    in the ad set of its language.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        IN_REVIEW = "in_review", "With the client"
        CHANGES_REQUESTED = "changes_requested", "Changes requested"
        APPROVED = "approved", "Approved"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creative = models.ForeignKey(AdCreative, on_delete=models.CASCADE, related_name="versions")
    # A code from ``apps.ads.plans.LANGUAGES``, or "" for every language.
    language = models.CharField(max_length=5, blank=True, default="")
    primary_text = models.TextField(blank=True, default="")
    headline = models.CharField(max_length=255, blank=True, default="")
    description = models.CharField(max_length=255, blank=True, default="")
    link_url = models.URLField(max_length=2000, blank=True, default="")
    # One of the platform's own buttons (``CALLS_TO_ACTION``); "" for none chosen.
    call_to_action = models.CharField(max_length=50, blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    # When it last went to the client, and when everyone had approved it.
    sent_at = models.DateTimeField(blank=True, null=True)
    approved_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ads_ad_creative_version"
        ordering = ["language"]
        constraints = [
            models.UniqueConstraint(fields=["creative", "language"], name="ads_creative_version_once_per_language"),
        ]

    def __str__(self):
        return f"{self.creative.name} ({self.language or 'all languages'})"

    @property
    def get_call_to_action_label(self) -> str:
        return CALLS_TO_ACTION.get(self.call_to_action, self.call_to_action)


# The buttons Meta offers on an ad. The text on the button is Meta's, in the
# viewer's language; only the kind is chosen.
CALLS_TO_ACTION = {
    "LEARN_MORE": "Learn more",
    "SIGN_UP": "Sign up",
    "DONATE_NOW": "Donate now",
    "SUBSCRIBE": "Subscribe",
    "CONTACT_US": "Contact us",
    "APPLY_NOW": "Apply now",
    "DOWNLOAD": "Download",
    "WATCH_MORE": "Watch more",
    "NO_BUTTON": "No button",
}

# Aspect ratios the ad platforms place, as width / height.
ASPECT_RATIOS = (("1:1", 1.0), ("4:5", 0.8), ("9:16", 0.5625), ("16:9", 1.7778), ("1.91:1", 1.91))


class AdCreativeAsset(models.Model):
    """One media file of a version. Its format is read from the file, not typed.

    A version holds the same picture or video once per aspect ratio (1:1 for
    the feed, 9:16 for stories); the platform shows the one that fits the
    placement.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(AdCreativeVersion, on_delete=models.CASCADE, related_name="assets")
    # Removing the file from the media library leaves a visible gap here
    # instead of quietly shrinking an approved version.
    media = models.ForeignKey(
        "media_library.MediaAsset", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    position = models.PositiveIntegerField(default=0)
    # The file's hash in each ad account it was uploaded to, by account id, so
    # a second push does not upload it again.
    platform_hashes = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ads_ad_creative_asset"
        ordering = ["position", "created_at"]

    @property
    def ratio(self) -> str:
        """ "4:5" for a file close to a ratio the platforms place, else its size; "" without a file."""
        if not self.media or not self.media.width or not self.media.height:
            return ""
        actual = self.media.width / self.media.height
        name, value = min(ASPECT_RATIOS, key=lambda ratio: abs(ratio[1] - actual))
        return name if abs(value - actual) / value <= 0.03 else f"{self.media.width}×{self.media.height}"


class AdPlanRowCreative(models.Model):
    """A creative used on a line. A line has several, a creative serves several lines."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    row = models.ForeignKey(AdPlanRow, on_delete=models.CASCADE, related_name="creative_links")
    # A creative that lines use cannot be deleted from under them.
    creative = models.ForeignKey(AdCreative, on_delete=models.PROTECT, related_name="line_links")
    position = models.PositiveIntegerField(default=0)
    # Language codes this line uses the creative in; empty for all of the line's languages.
    languages = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ads_ad_plan_row_creative"
        ordering = ["position", "created_at"]
        constraints = [
            models.UniqueConstraint(fields=["row", "creative"], name="ads_row_creative_once"),
        ]


class AdReviewApproval(models.Model):
    """One person who has to approve a version, and what they decided.

    The planner names the client contacts when sending a version. It is
    approved once every one of them has approved; a single request for
    changes sends it back. Sending again starts over with fresh rows.
    """

    class Decision(models.TextChoices):
        PENDING = "pending", "Waiting"
        APPROVED = "approved", "Approved"
        CHANGES_REQUESTED = "changes_requested", "Asked for changes"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(AdCreativeVersion, on_delete=models.CASCADE, related_name="approvals")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ad_review_approvals")
    decision = models.CharField(max_length=20, choices=Decision.choices, default=Decision.PENDING)
    decided_at = models.DateTimeField(blank=True, null=True)
    reminder_count = models.PositiveSmallIntegerField(default=0)
    last_reminder_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ads_ad_review_approval"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["version", "user"], name="ads_review_approval_once_per_person"),
        ]


class AdReviewAction(models.Model):
    """What happened to a creative in review, in order. A record, not the state."""

    class ActionType(models.TextChoices):
        SENT = "sent", "Sent to the client"
        APPROVED = "approved", "Approved"
        CHANGES_REQUESTED = "changes_requested", "Asked for changes"
        WITHDRAWN = "withdrawn", "Taken back"
        EDITED = "edited", "Changed, back to draft"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creative = models.ForeignKey(AdCreative, on_delete=models.CASCADE, related_name="review_actions")
    # Kept as text too: the log outlives a removed language version.
    version = models.ForeignKey(
        AdCreativeVersion, on_delete=models.SET_NULL, null=True, blank=True, related_name="review_actions"
    )
    language = models.CharField(max_length=5, blank=True, default="")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="ad_review_actions"
    )
    action = models.CharField(max_length=20, choices=ActionType.choices)
    comment = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ads_ad_review_action"
        ordering = ["created_at"]


class AdComment(models.Model):
    """A comment on a creative as a whole. The client only sees external ones."""

    class Visibility(models.TextChoices):
        INTERNAL = "internal", "Team only"
        EXTERNAL = "external", "Team and client"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creative = models.ForeignKey(AdCreative, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="ad_comments"
    )
    body = models.TextField()
    visibility = models.CharField(max_length=10, choices=Visibility.choices, default=Visibility.INTERNAL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ads_ad_comment"
        ordering = ["created_at"]


class AdPushLog(models.Model):
    """One attempt to create a line's campaign and ad sets on the platform.

    Kept whatever the outcome: what was sent, what came back, who did it. A
    push that failed halfway says which objects exist, so nothing paused is
    left behind unnoticed.
    """

    class Status(models.TextChoices):
        DONE = "done", "Created"
        PARTIAL = "partial", "Partly created"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    row = models.ForeignKey(AdPlanRow, on_delete=models.SET_NULL, null=True, blank=True, related_name="push_logs")
    ad_account = models.ForeignKey(
        AdAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name="push_logs"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="ad_push_logs"
    )
    status = models.CharField(max_length=20, choices=Status.choices)
    line_name = models.CharField(max_length=500, blank=True, default="")
    # What was sent (campaign and ad sets) and the ids that came back.
    request = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ads_ad_push_log"
        ordering = ["-created_at"]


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
