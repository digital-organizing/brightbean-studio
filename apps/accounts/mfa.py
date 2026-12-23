"""Two-factor authentication on top of allauth's own (``allauth.mfa``).

allauth asks for the code in every login it handles: password, Google, and the
login after a signup or an email confirmation. ``/admin/login/`` leads there too
(config/urls.py). What is left is here: the setup page as a duty when
``MFA_REQUIRED`` is set, sessions that never entered a code, and the client
portal, whose links log people in without going through allauth.
"""

from urllib.parse import urlencode

from allauth.account.internal.flows.login import get_authentication_records, record_authentication
from allauth.mfa.adapter import DefaultMFAAdapter
from allauth.mfa.models import Authenticator
from allauth.mfa.signals import authenticator_added
from django.conf import settings
from django.contrib.auth import logout
from django.dispatch import receiver
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

from apps.common.encryption import decrypt_value, encrypt_value

# Uploads and the health check are public. The API only knows bearer tokens, a
# session means nothing to it.
UNAFFECTED_PATH_PREFIXES = ("/static/", "/media/", "/health/", "/api/")

# What a person who has to set up an authenticator can still open.
SETUP_VIEWS = {
    "mfa_activate_totp",
    "mfa_reauthenticate",
    "account_reauthenticate",
    "account_request_reauthentication_code",
    "account_confirm_reauthentication_code",
    "account_logout",
    "accounts:logout",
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


def _came_by_portal_link(request: HttpRequest) -> bool:
    """A client portal link opened this session, and nobody logged in to it since."""
    return bool(request.session.get("is_portal_session")) and not get_authentication_records(request, request.user)


def _is_page_visit(request: HttpRequest) -> bool:
    return "text/html" in request.headers.get("Accept", "text/html") and "HX-Request" not in request.headers


def mfa_required(request: HttpRequest) -> dict[str, bool]:
    """Template context: whether the setup page is a duty."""
    return {"MFA_REQUIRED": settings.MFA_REQUIRED}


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
        if view_name in ("account_logout", "accounts:logout"):
            return None

        if _came_by_portal_link(request):
            # The link is for the portal, which works as it always did. The rest
            # of the app takes a real login.
            if request.resolver_match.app_name == "client_portal":
                return None
            if _is_page_visit(request):
                return redirect("client_portal:dashboard")
        elif authenticators:
            # Logged in before the authenticator was set up, or in another way
            # that did not ask for it.
            if _is_page_visit(request):
                next_url = request.get_full_path() if request.method == "GET" else "/"
                logout(request)
                return redirect(f"{reverse('account_login')}?{urlencode({'next': next_url})}")
        elif view_name in SETUP_VIEWS:
            return None
        elif _is_page_visit(request):
            return redirect("mfa_activate_totp")

        return JsonResponse({"error": "Two-factor authentication required."}, status=403)
