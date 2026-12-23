import logging

from allauth.account.adapter import DefaultAccountAdapter
from allauth.core import context as allauth_context
from allauth.core import ratelimit
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.utils import build_absolute_uri
from django.conf import settings
from django.contrib import messages
from django.contrib.sites.shortcuts import get_current_site
from django.shortcuts import redirect

from apps.accounts.models import OAuthConnection
from apps.accounts.signup_links import custom_signup_url, pending_invite_email, signup_allowed_for
from apps.common.mail import send_or_raise, transactional

logger = logging.getLogger(__name__)


class AccountAdapter(DefaultAccountAdapter):
    """Marks allauth's own mail as transactional.

    Password resets, email confirmations and login codes are mail a person is
    sitting in front of waiting for. Without this they would carry the default
    ``notification`` class and be subject to the per-recipient cap in
    ``apps.common.mail`` — so a user who had already received their allowance of
    publish-failure notices that hour could not reset their own password. The
    global daily cap still applies; nothing bypasses that.

    ``render_mail`` is the single seam every allauth email passes through, so
    overriding it here covers all of them without touching a template. It also
    points any ``signup_url`` in the context (the unknown-account email sent on
    a password reset for an address with no account) at ``CUSTOM_SIGNUP_URL``.
    """

    def is_email_verified(self, request, email):
        """An invitation link went to that address by mail, so opening it confirms the address."""
        invited = pending_invite_email(request)
        if invited and invited.strip().lower() == (email or "").strip().lower():
            return True
        return super().is_email_verified(request, email)

    def send_confirmation_mail(self, request, emailconfirmation, signup):
        """Send the mail, or say that it could not be sent instead of failing or claiming it was.

        The account stays, unconfirmed. Logging in to it sends a new mail, so
        the pause between two mails is lifted as well.
        """
        address = emailconfirmation.email_address
        try:
            super().send_confirmation_mail(request, emailconfirmation, signup)
        except Exception:
            logger.exception("Confirmation mail for user %s was not sent", address.user_id)
            request.confirmation_mail_failed = True
            ratelimit.clear(request, action="confirm_email", key=address.email.lower())

    def send_account_already_exists_mail(self, email):
        """What a signup with a known address gets. It must not look different when mail is down."""
        try:
            super().send_account_already_exists_mail(email)
        except Exception:
            logger.exception("Mail about an existing account was not sent")
            allauth_context.request.confirmation_mail_failed = True

    def send_mail(self, template_prefix, email, context):
        if not template_prefix.startswith(("account/email/email_confirmation", "account/email/account_already_exists")):
            return super().send_mail(template_prefix, email, context)
        # allauth ignores that the backend may decline a mail without an error.
        request = allauth_context.request
        defaults = {"request": request, "email": email, "current_site": get_current_site(request)}
        send_or_raise(self.render_mail(template_prefix, email, {**defaults, **context}))

    def add_message(self, request, level, message_template=None, *args, **kwargs):
        if message_template == "account/messages/email_confirmation_sent.txt" and getattr(
            request, "confirmation_mail_failed", False
        ):
            return
        super().add_message(request, level, message_template, *args, **kwargs)

    def respond_email_verification_sent(self, request, user):
        if getattr(request, "confirmation_mail_failed", False):
            messages.error(
                request,
                "We could not send the email to confirm your address right now. "
                "Please try to log in again in a few minutes, then we send it again.",
            )
            return redirect("account_login")
        return super().respond_email_verification_sent(request, user)

    def render_mail(self, template_prefix, email, context, headers=None):
        if "signup_url" in context:
            request = context.get("request")
            custom = custom_signup_url(request)
            if custom:
                context = {**context, "signup_url": build_absolute_uri(request, custom)}
        return super().render_mail(
            template_prefix,
            email,
            context,
            headers={**(headers or {}), **transactional()},
        )


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    """Custom adapter that syncs Google social logins to OAuthConnection."""

    def is_open_for_signup(self, request, sociallogin):
        """Honor ``SIGNUP_ALLOWED_EMAIL_DOMAINS`` for a first login with Google."""
        return signup_allowed_for(request, sociallogin.user.email)

    def populate_user(self, request, sociallogin, data):
        """Set user.name from Google profile (custom User model has 'name', not first/last)."""
        user = super().populate_user(request, sociallogin, data)
        first_name = data.get("first_name", "")
        last_name = data.get("last_name", "")
        full_name = f"{first_name} {last_name}".strip()
        if full_name and not user.name:
            user.name = full_name
        return user

    def save_user(self, request, sociallogin, form=None):
        """Create OAuthConnection after saving a new social signup."""
        user = super().save_user(request, sociallogin, form)
        self._sync_oauth_connection(user, sociallogin)
        return user

    def pre_social_login(self, request, sociallogin):
        """Sync OAuthConnection for returning users and auto-connected accounts."""
        super().pre_social_login(request, sociallogin)
        if settings.GOOGLE_LOGIN_ONLY and not any(ea.verified for ea in sociallogin.email_addresses):
            messages.error(request, "Google has not verified the email address of this account.")
            raise ImmediateHttpResponse(redirect("account_login"))
        if sociallogin.is_existing:
            self._sync_oauth_connection(sociallogin.user, sociallogin)

    def _sync_oauth_connection(self, user, sociallogin):
        account = sociallogin.account
        if account.provider != "google":
            return
        provider_email = ""
        for ea in sociallogin.email_addresses:
            provider_email = ea.email
            break
        OAuthConnection.objects.update_or_create(
            provider=OAuthConnection.Provider.GOOGLE,
            provider_user_id=account.uid,
            defaults={"user": user, "provider_email": provider_email},
        )
