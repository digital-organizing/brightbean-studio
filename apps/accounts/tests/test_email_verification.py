"""ACCOUNT_EMAIL_VERIFICATION=mandatory: signup, login, invitations, Google, and mail that is down."""

import re
from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.tests.google import google_login  # noqa: F401
from apps.members.models import Invitation, OrgMembership

PASSWORD = "a-long-test-password-1"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _mandatory(settings):
    settings.ACCOUNT_EMAIL_VERIFICATION = "mandatory"
    cache.clear()


@pytest.fixture
def invitation(organization):
    return Invitation.objects.create(
        organization=organization, email="invitee@example.org", expires_at=timezone.now() + timedelta(days=7)
    )


def _logged_in(client):
    return "_auth_user_id" in client.session


def _signup(client, email):
    return client.post(reverse("account_signup"), {"email": email, "password1": PASSWORD})


def _login(client, email):
    return client.post(reverse("account_login"), {"login": email, "password": PASSWORD})


def _confirm(client, message):
    link = re.search(r"https?://[^/]+(/accounts/confirm-email/\S+)", message.body).group(1)
    return client.post(link)


def test_signup_waits_for_the_confirmation(client):
    response = _signup(client, "new@example.org")

    assert response["Location"] == reverse("account_email_verification_sent")
    assert not _logged_in(client)
    _confirm(client, mail.outbox[0])
    _login(client, "new@example.org")
    assert _logged_in(client)


@pytest.mark.parametrize("has_address_row", [True, False])
def test_an_older_account_confirms_at_its_next_login(client, has_address_row):
    """Accounts from before the setting, or made in the admin or on the command line."""
    user = User.objects.create_user(email="old@example.org", password=PASSWORD, tos_accepted_at=timezone.now())
    if has_address_row:
        EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=False)

    response = _login(client, user.email)

    assert response["Location"] == reverse("account_email_verification_sent")
    _confirm(client, mail.outbox[0])
    _login(client, user.email)
    assert _logged_in(client)


def test_a_known_address_looks_like_a_new_one(client):
    User.objects.create_user(email="old@example.org", password=PASSWORD)
    EmailAddress.objects.create(user=User.objects.get(), email="old@example.org", primary=True, verified=True)

    response = _signup(client, "old@example.org")

    assert response["Location"] == reverse("account_email_verification_sent")


@pytest.mark.parametrize("backend_answer", [OSError("connection refused"), 0])
def test_signup_says_so_when_the_mail_cannot_be_sent(client, monkeypatch, backend_answer):
    def send(self, messages):
        if isinstance(backend_answer, Exception):
            raise backend_answer
        return backend_answer

    with monkeypatch.context() as patched:
        patched.setattr("django.core.mail.backends.locmem.EmailBackend.send_messages", send)
        response = client.post(
            reverse("account_signup"), {"email": "new@example.org", "password1": PASSWORD}, follow=True
        )

    assert response.redirect_chain[-1][0] == reverse("account_login")
    page = response.content.decode()
    assert "could not send the email" in page
    assert "Confirmation email sent" not in page
    assert not _logged_in(client)

    # Mail is back: logging in sends it, without a wait.
    _login(client, "new@example.org")
    assert len(mail.outbox) == 1


def test_an_invited_address_needs_no_second_mail(client, invitation):
    client.get(reverse("members:accept_invite", args=[invitation.token]))

    _signup(client, invitation.email)

    assert _logged_in(client)
    assert mail.outbox == []
    assert OrgMembership.objects.get(user__email=invitation.email).organization == invitation.organization


@pytest.mark.parametrize("with_google", [False, True])
def test_an_invitation_is_only_for_the_invited_address(client, invitation, google_login, with_google):  # noqa: F811
    client.get(reverse("members:accept_invite", args=[invitation.token]))

    if with_google:
        google_login(client, "someone@example.org")
    else:
        _signup(client, "someone@example.org")

    assert OrgMembership.objects.get(user__email="someone@example.org").organization != invitation.organization
    invitation.refresh_from_db()
    assert invitation.accepted_at is None


@pytest.mark.parametrize("verified", [True, False])
def test_google_connects_only_an_address_it_verified(client, google_login, verified):  # noqa: F811
    user = User.objects.create_user(email="old@example.org", password=PASSWORD, tos_accepted_at=timezone.now())
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)

    google_login(client, user.email, verified=verified)

    assert user.socialaccount_set.exists() is verified
    assert _logged_in(client) is verified


def test_an_address_belongs_to_whoever_confirms_it(client, google_login):  # noqa: F811
    stranger = Client()
    _signup(stranger, "owner@example.org")
    assert not _logged_in(stranger)

    google_login(client, "owner@example.org")
    _confirm(client, mail.outbox[0])
    google_login(client, "owner@example.org")

    assert _logged_in(client)
    _login(stranger, "owner@example.org")
    assert not _logged_in(stranger)
