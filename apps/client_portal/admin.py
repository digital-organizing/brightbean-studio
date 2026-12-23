from django.contrib import admin

from .models import MagicLinkToken


@admin.register(MagicLinkToken)
class MagicLinkTokenAdmin(admin.ModelAdmin):
    list_display = ("user", "workspace", "created_at", "expires_at", "is_consumed")
    list_filter = ("is_consumed", "created_at")
    search_fields = ("user__email", "workspace__name")
    # The token logs in as the client, so it is not shown.
    exclude = ("token",)
    readonly_fields = ("id", "created_at")
