"""Tests for SIGNUP_ALLOWED_EMAIL_DOMAINS: who may create an account."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from apps.accounts.adapters import SocialAccountAdapter
from apps.accounts.models import User
from apps.members.models import Invitation
from apps.organizations.models import Organization

PASSWORD = "a-long-test-password-1"


@pytest.fixture
def restricted(settings):
    settings.SIGNUP_ALLOWED_EMAIL_DOMAINS = ["example.org"]


def _signup(client, email):
    return client.post(reverse("account_signup"), {"email": email, "password1": PASSWORD})


@pytest.mark.django_db
class TestSignupDomains:
    def test_open_by_default(self, client):
        response = _signup(client, "anyone@elsewhere.test")

        assert response.status_code == 302
        assert User.objects.filter(email="anyone@elsewhere.test").exists()

    def test_allowed_domain_signs_up(self, client, restricted):
        response = _signup(client, "Person@Example.org")

        assert response.status_code == 302
        assert User.objects.filter(email__iexact="person@example.org").exists()

    def test_other_domain_is_refused(self, client, restricted):
        response = _signup(client, "anyone@elsewhere.test")

        assert response.status_code == 200
        assert "not open for this email address" in response.content.decode()
        assert not User.objects.filter(email="anyone@elsewhere.test").exists()

    def test_lookalike_domain_is_refused(self, client, restricted):
        response = _signup(client, "anyone@notexample.org")

        assert response.status_code == 200
        assert not User.objects.exists()

    def test_invited_address_signs_up(self, client, restricted):
        invitation = Invitation.objects.create(
            organization=Organization.objects.create(name="Inviting Org"),
            email="invitee@elsewhere.test",
            expires_at=timezone.now() + timedelta(days=7),
        )
        client.get(reverse("members:accept_invite", args=[invitation.token]))

        assert _signup(client, "other@elsewhere.test").status_code == 200
        assert _signup(client, "invitee@elsewhere.test").status_code == 302
        assert User.objects.filter(email="invitee@elsewhere.test").exists()

    def test_google_signup_follows_the_same_rule(self, restricted):
        request = RequestFactory().get("/")
        adapter = SocialAccountAdapter(request)

        def login(email):
            return SimpleNamespace(user=SimpleNamespace(email=email))

        assert adapter.is_open_for_signup(request, login("person@example.org"))
        assert not adapter.is_open_for_signup(request, login("anyone@elsewhere.test"))
