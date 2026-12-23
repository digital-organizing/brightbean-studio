from allauth.account.admin import EmailAddressAdmin as BaseEmailAddressAdmin
from allauth.account.models import EmailAddress
from allauth.socialaccount.admin import SocialAccountAdmin as BaseSocialAccountAdmin
from allauth.socialaccount.models import SocialAccount
from django.apps import apps
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import OAuthConnection, Session, User


class SuperuserChangesMixin:
    """Whoever sets someone's rights, password or address can act as that person.

    So only superusers do, whatever permissions other staff were given. With the
    view permission they may still look.
    """

    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_delete_permission(request, obj)


@admin.register(User)
class UserAdmin(SuperuserChangesMixin, BaseUserAdmin):
    list_display = ("email", "name", "is_active", "is_staff", "created_at")
    list_filter = ("is_active", "is_staff")
    search_fields = ("email", "name")
    ordering = ("-created_at",)
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Personal info", {"fields": ("name", "avatar")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser")}),
    )
    add_fieldsets = ((None, {"classes": ("wide",), "fields": ("email", "password1", "password2")}),)


@admin.register(OAuthConnection)
class OAuthConnectionAdmin(SuperuserChangesMixin, admin.ModelAdmin):
    list_display = ("user", "provider", "provider_email", "created_at")
    list_filter = ("provider",)


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ("user", "device_info", "ip_address", "last_active_at", "expires_at")
    list_filter = ("created_at",)


admin.site.unregister([EmailAddress, SocialAccount])


@admin.register(EmailAddress)
class EmailAddressAdmin(SuperuserChangesMixin, BaseEmailAddressAdmin):
    pass


@admin.register(SocialAccount)
class SocialAccountAdmin(SuperuserChangesMixin, BaseSocialAccountAdmin):
    pass


if apps.is_installed("allauth.mfa"):  # not with GOOGLE_LOGIN_ONLY
    from allauth.mfa.models import Authenticator

    admin.site.unregister(Authenticator)

    @admin.register(Authenticator)
    class AuthenticatorAdmin(SuperuserChangesMixin, admin.ModelAdmin):
        """For someone who lost their phone: a superuser deletes the authenticator here.

        After that the password alone logs in again. The secret is never shown.
        """

        list_display = ("user", "type", "created_at", "last_used_at")
        search_fields = ("user__email", "user__name")
        fields = readonly_fields = ("user", "type", "created_at", "last_used_at")

        def has_add_permission(self, request):
            return False
