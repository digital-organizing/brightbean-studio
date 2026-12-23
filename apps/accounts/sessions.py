"""What the login rules need to know about a session (mfa.py, google_only.py)."""

from urllib.parse import urlencode

from allauth.account.internal.flows.login import get_authentication_records
from django.contrib.auth import logout
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

# Uploads and the health check are public. The API only knows bearer tokens, a
# session means nothing to it.
UNAFFECTED_PATH_PREFIXES = ("/static/", "/media/", "/health/", "/api/")

LOGOUT_VIEWS = ("account_logout", "accounts:logout")


def came_by_portal_link(request: HttpRequest) -> bool:
    """A client portal link opened this session, and nobody logged in to it since."""
    return bool(request.session.get("is_portal_session")) and not get_authentication_records(request, request.user)


def is_page_visit(request: HttpRequest) -> bool:
    return "text/html" in request.headers.get("Accept", "text/html") and "HX-Request" not in request.headers


def only_the_portal(request: HttpRequest, error: str) -> HttpResponse | None:
    """The link is for the portal, which works as it always did. The rest of the app takes a real login."""
    if request.resolver_match and request.resolver_match.app_name == "client_portal":
        return None
    if is_page_visit(request):
        return redirect("client_portal:dashboard")
    return JsonResponse({"error": error}, status=403)


def log_in_again(request: HttpRequest, error: str) -> HttpResponse:
    if not is_page_visit(request):
        return JsonResponse({"error": error}, status=403)
    next_url = request.get_full_path() if request.method == "GET" else "/"
    logout(request)
    return redirect(f"{reverse('account_login')}?{urlencode({'next': next_url})}")
