import re
from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.contrib import admin
from django.core import mail
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.tests.google import google_login  # noqa: F401
from apps.api_keys import services as api_keys
from apps.client_portal.models import MagicLinkToken
from apps.members.models import Invitation, OrgMembership, WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

PASSWORD = "a-long-test-password-1"
HOST = "studio.example.org"

pytestmark = pytest.mark.django_db


@pytest.fixture
def client(client):
    client.defaults["HTTP_HOST"] = HOST
    return client


def _logged_in(client):
    return "_auth_user_id" in client.session


def _user(email="person@example.org", **kwargs):
    return User.objects.create_user(email=email, password=PASSWORD, tos_accepted_at=timezone.now(), **kwargs)


def test_the_configuration_passes_the_checks():
    call_command("check")


class TestNoOtherWayIn:
    @pytest.mark.parametrize("path", ["/accounts/login/", "/admin/login/"])
    def test_a_password_does_not_log_in(self, client, path):
        user = _user(is_staff=True, is_superuser=True)

        client.post(path, {"login": user.email, "username": user.email, "password": PASSWORD})

        assert not _logged_in(client)

    def test_the_admin_sends_people_to_the_normal_login(self, client):
        response = client.get("/admin/", follow=True)

        assert response.redirect_chain[-1][0].startswith("/accounts/login/")
        page = response.content.decode()
        assert "/accounts/google/login/" in page
        assert 'type="password"' not in page
        assert "Sign up" not in page

    def test_signup_leads_to_the_login_and_creates_nothing(self, client):
        response = client.post("/accounts/signup/?next=/x/", {"email": "new@example.org", "password1": PASSWORD})

        assert response["Location"] == "/accounts/login/?next=/x/"
        assert not User.objects.exists()

    @pytest.mark.parametrize(
        "path",
        ["password/reset/", "password/change/", "password/set/", "login/code/", "confirm-email/", "email/", "2fa/"],
    )
    def test_pages_for_passwords_and_mailed_links_are_gone(self, client, path):
        assert client.get(f"/accounts/{path}").status_code == 404

    def test_the_settings_neither_offer_nor_change_a_password(self, client, google_login):  # noqa: F811
        google_login(client, "new@example.org")
        user = User.objects.get()
        user.tos_accepted_at = timezone.now()
        user.set_password(PASSWORD)
        user.save()
        google_login(client, user.email)

        assert 'type="password"' not in client.get("/accounts/settings/").content.decode()
        client.post(
            "/accounts/settings/",
            {
                "action": "update_password",
                "current_password": PASSWORD,
                "password": PASSWORD + "2",
                "password_confirm": PASSWORD + "2",
            },
        )
        user.refresh_from_db()
        assert user.check_password(PASSWORD)

    def test_a_session_from_before_the_switch_ends(self, client):
        client.force_login(_user())

        assert client.get("/accounts/settings/", headers={"HX-Request": "true"}).status_code == 403
        response = client.get("/accounts/settings/")

        assert response["Location"] == "/accounts/login/?next=%2Faccounts%2Fsettings%2F"
        assert not _logged_in(client)


class TestGoogle:
    @pytest.mark.parametrize("address_row", [None, False, True])
    def test_an_existing_superuser_keeps_their_account(self, client, google_login, address_row):  # noqa: F811
        """However the address is stored: made on the command line, unconfirmed or confirmed."""
        user = _user(is_staff=True, is_superuser=True)
        if address_row is not None:
            EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=address_row)
        organizations = set(user.org_memberships.values_list("organization_id", "org_role"))

        for _ in range(2):  # the first time by address, then by the Google account
            client.get("/accounts/logout/")
            google_login(client, "Person@example.org")
            assert client.get("/admin/").status_code == 200

        user = User.objects.get()
        assert user.is_superuser and user.is_staff and user.is_active
        assert set(user.org_memberships.values_list("organization_id", "org_role")) == organizations

    @pytest.mark.parametrize("known", [False, True])
    def test_an_address_google_did_not_verify_is_refused(self, client, google_login, known):  # noqa: F811
        if known:
            _user()

        response = google_login(client, "person@example.org", verified=False)

        assert not _logged_in(client)
        assert User.objects.count() == known
        assert "has not verified" in client.get(response["Location"]).content.decode()

    def test_a_new_account_needs_an_allowed_domain(self, client, google_login, settings):  # noqa: F811
        settings.SIGNUP_ALLOWED_EMAIL_DOMAINS = ["example.org"]

        google_login(client, "someone@elsewhere.example")
        assert not _logged_in(client)
        google_login(client, "someone@example.org")
        assert _logged_in(client)

    @pytest.mark.parametrize("known", [False, True])
    def test_an_invitation_leads_to_google_and_the_organization(
        self,
        client,
        google_login,  # noqa: F811
        settings,
        organization,
        known,
    ):
        settings.SIGNUP_ALLOWED_EMAIL_DOMAINS = ["example.org"]
        invitation = Invitation.objects.create(
            organization=organization, email="guest@elsewhere.example", expires_at=timezone.now() + timedelta(days=7)
        )
        if known:
            _user(email=invitation.email)
        url = reverse("members:accept_invite", args=[invitation.token])
        link = re.search(r'href="(/accounts/[^"]+)"', client.get(url).content.decode()).group(1)

        assert "/accounts/google/login/" in client.get(link).content.decode()
        google_login(client, invitation.email)
        if known:
            client.post(url)

        assert OrgMembership.objects.filter(user__email=invitation.email, organization=organization).exists()
        assert mail.outbox == []

    def test_an_invitation_is_only_for_the_invited_address(self, client, google_login, organization):  # noqa: F811
        invitation = Invitation.objects.create(
            organization=organization, email="guest@example.org", expires_at=timezone.now() + timedelta(days=7)
        )
        url = reverse("members:accept_invite", args=[invitation.token])
        client.get(url)

        google_login(client, "someone@example.org")
        User.objects.update(tos_accepted_at=timezone.now())
        client.post(url)

        assert _logged_in(client)
        assert not OrgMembership.objects.filter(organization=organization).exists()


class TestUnaffected:
    @pytest.fixture
    def workspace(self, organization):
        return Workspace.objects.create(organization=organization, name="Shared")

    def test_api_key(self, client, organization, workspace):
        user = _user()
        OrgMembership.objects.create(user=user, organization=organization, org_role="owner")
        WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="owner")
        account = SocialAccount.objects.create(workspace=workspace, platform="bluesky", account_platform_id="a")
        key = api_keys.issue_api_key(
            workspace=workspace, issued_by=user, name="k", permissions=["create_posts"], social_accounts=[account]
        )

        response = client.get("/api/v1/me/", secure=True, headers={"Authorization": f"Bearer {key.plaintext_token}"})

        assert response.status_code == 200

    def test_a_portal_link_opens_the_portal_and_no_more(self, client, workspace):
        user = _user()
        WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="client")
        token = MagicLinkToken.objects.create(user=user, workspace=workspace)

        client.post(reverse("client_portal:magic_link_entry", args=[token.token]))

        assert client.get(reverse("client_portal:dashboard")).status_code == 200
        assert client.get("/accounts/settings/")["Location"] == reverse("client_portal:dashboard")


def test_the_admin_opens_every_list(client, google_login):  # noqa: F811
    """Without allauth.mfa installed, the admin has one model fewer to register."""
    _user(is_staff=True, is_superuser=True)
    google_login(client, "person@example.org")

    for model in (User, EmailAddress):
        assert admin.site.is_registered(model)
        assert client.get(reverse(f"admin:{model._meta.label_lower.replace('.', '_')}_changelist")).status_code == 200
