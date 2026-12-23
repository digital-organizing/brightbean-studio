"""Logging in with Google and in no other way (``GOOGLE_LOGIN_ONLY``).

allauth's ``SOCIALACCOUNT_ONLY`` takes away its pages for passwords, signup and
mailed links, and ``/admin/login/`` leads to the normal login
(config/urls.py). What is left is here: sessions that began in another way.
"""

from allauth.account.internal.flows.login import get_authentication_records
from django.http import HttpResponse

from .sessions import LOGOUT_VIEWS, UNAFFECTED_PATH_PREFIXES, came_by_portal_link, log_in_again, only_the_portal

ERROR = "Please log in with Google."


class GoogleOnlyMiddleware:
    """Ends sessions from before the switch, and keeps client portal links to the portal."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs) -> HttpResponse | None:
        if request.path.startswith(UNAFFECTED_PATH_PREFIXES) or not request.user.is_authenticated:
            return None
        if any(r.get("method") == "socialaccount" for r in get_authentication_records(request, request.user)):
            return None
        if request.resolver_match.view_name in LOGOUT_VIEWS:
            return None
        if came_by_portal_link(request):
            return only_the_portal(request, ERROR)
        return log_in_again(request, ERROR)
