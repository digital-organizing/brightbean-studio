from django.contrib import admin

from .models import AdAccount, AdCampaign, AdConnection, SpendSnapshot


@admin.register(AdConnection)
class AdConnectionAdmin(admin.ModelAdmin):
    list_display = ["__str__", "organization", "token_type", "status", "token_expires_at", "last_checked_at"]
    list_filter = ["platform", "status"]
    # The token is write-once from the connect flow; never render it.
    exclude = ["access_token"]
    readonly_fields = ["subject_id", "token_type", "token_expires_at", "scopes", "last_checked_at", "last_error"]
    raw_id_fields = ["organization", "created_by"]


@admin.register(AdAccount)
class AdAccountAdmin(admin.ModelAdmin):
    list_display = ["name", "platform_account_id", "connection", "workspace", "status", "currency", "last_synced_at"]
    list_filter = ["status", "access_tier"]
    search_fields = ["name", "platform_account_id", "business_name"]
    raw_id_fields = ["connection", "workspace"]


@admin.register(AdCampaign)
class AdCampaignAdmin(admin.ModelAdmin):
    list_display = ["name", "ad_account", "status", "objective", "start_time", "stop_time", "last_seen_at"]
    list_filter = ["status"]
    search_fields = ["name", "platform_campaign_id"]
    raw_id_fields = ["ad_account"]


@admin.register(SpendSnapshot)
class SpendSnapshotAdmin(admin.ModelAdmin):
    list_display = ["date", "ad_account", "campaign_name", "adset_name", "spend", "impressions", "link_clicks"]
    date_hierarchy = "date"
    search_fields = ["campaign_name", "adset_name", "platform_campaign_id", "platform_adset_id"]
    raw_id_fields = ["ad_account"]
