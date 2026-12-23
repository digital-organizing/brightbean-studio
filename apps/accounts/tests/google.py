"""A login with Google, without Google: the real views, a made-up answer."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
from allauth.socialaccount.providers.oauth2.client import OAuth2Client


def _complete_login(self, request, app, token, **kwargs):
    return self.get_provider().sociallogin_from_response(request, _complete_login.answer)


@pytest.fixture
def google_login(settings):
    google = settings.SOCIALACCOUNT_PROVIDERS["google"]
    settings.SOCIALACCOUNT_PROVIDERS = {"google": {**google, "APP": {"client_id": "id", "secret": "secret"}}}

    def login(client, email, verified=True):
        _complete_login.answer = {"sub": f"uid-{email}", "email": email, "email_verified": verified, "name": "G"}
        start = client.post("/accounts/google/login/")
        state = parse_qs(urlsplit(start["Location"]).query)["state"][0]
        with (
            patch.object(OAuth2Client, "get_access_token", return_value={"access_token": "made-up"}),
            patch.object(GoogleOAuth2Adapter, "complete_login", _complete_login),
        ):
            return client.get("/accounts/google/login/callback/", {"code": "c", "state": state})

    return login
