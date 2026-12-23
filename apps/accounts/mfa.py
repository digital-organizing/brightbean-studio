"""Two-factor authentication on top of allauth's own (``allauth.mfa``).

allauth asks for the code in every login it handles: password, Google, and the
login after a signup or an email confirmation. ``/admin/login/`` leads there too
(config/urls.py). What is left is here: the setup page as a duty when
``MFA_REQUIRED`` is set, sessions that never entered a code, and the client
portal, whose links log people in without going through allauth.
"""

from allauth.account.internal.flows.login import get_authentication_records, record_authentication
from allauth.mfa.adapter import DefaultMFAAdapter
from allauth.mfa.models import Authenticator
from allauth.mfa.signals import authenticator_added
from django.conf import settings
from django.dispatch import receiver
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect

from apps.common.encryption import decrypt_value, encrypt_value

from .sessions import (
    LOGOUT_VIEWS,
    UNAFFECTED_PATH_PREFIXES,
    came_by_portal_link,
    is_page_visit,
    log_in_again,
    only_the_portal,
)

ERROR = "Two-factor authentication required."

# What a person who has to set up an authenticator can still open.
SETUP_VIEWS = {
    "mfa_activate_totp",
    "mfa_reauthenticate",
    "account_reauthenticate",
    "account_request_reauthentication_code",
    "account_confirm_reauthentication_code",
    "accounts:accept_terms",
}


class MfaAdapter(DefaultMFAAdapter):
    """Keeps the secrets encrypted, and the authenticator on while it is a duty."""

    def encrypt(self, text: str) -> str:
        return encrypt_value(text)

    def decrypt(self, encrypted_text: str) -> str:
        return decrypt_value(encrypted_text)

    def can_delete_authenticator(self, authenticator: Authenticator) -> bool:
        return not settings.MFA_REQUIRED


@receiver(authenticator_added)
def activation_counts_as_code(request, user, authenticator, **kwargs):
    """Setting it up took a valid code, so this session need not ask for another."""
    record_authentication(request, user, "mfa", id=authenticator.pk, type=authenticator.type)


class RequireMfaMiddleware:
    """Sends sessions without a code to where they can enter or set one up."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs) -> HttpResponse | None:
        if request.path.startswith(UNAFFECTED_PATH_PREFIXES) or not request.user.is_authenticated:
            return None

        authenticators = set(
            Authenticator.objects.filter(user=request.user, type=Authenticator.Type.TOTP).values_list("pk", flat=True)
        )
        if authenticators:
            records = get_authentication_records(request, request.user)
            if any(r.get("method") == "mfa" and r.get("id") in authenticators for r in records):
                return None
        elif not settings.MFA_REQUIRED:
            return None

        view_name = request.resolver_match.view_name
        if view_name in LOGOUT_VIEWS:
            return None
        if came_by_portal_link(request):
            return only_the_portal(request, ERROR)
        if authenticators:
            # Logged in before the authenticator was set up, or in another way
            # that did not ask for it.
            return log_in_again(request, ERROR)
        if view_name in SETUP_VIEWS:
            return None
        if is_page_visit(request):
            return redirect("mfa_activate_totp")
        return JsonResponse({"error": ERROR}, status=403)
