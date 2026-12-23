"""Two-factor authentication: every way to log in, the MFA_REQUIRED switch, and what must not notice it."""

import re
import time

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import format_hotp_value, hotp_value
from django.contrib.auth.models import Permission
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.tests.google import google_login  # noqa: F401
from apps.api_keys import services as api_keys
from apps.client_portal.models import MagicLinkToken
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

PASSWORD = "a-long-test-password-1"
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _no_leftover_rate_limits():
    cache.clear()


def _code(secret=SECRET):
    return format_hotp_value(hotp_value(secret, int(time.time()) // 30))


def _make_user(email, **kwargs):
    user = User.objects.create_user(
        email=email, password=PASSWORD, name="Test", tos_accepted_at=timezone.now(), **kwargs
    )
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=True)
    return user


def _give_authenticator(user):
    from allauth.mfa.totp.internal.auth import TOTP

    return TOTP.activate(user, SECRET).instance


def _logged_in(client):
    return "_auth_user_id" in client.session


def _password_login(client, user, **extra):
    return client.post(reverse("account_login"), {"login": user.email, "password": PASSWORD, **extra})


@pytest.fixture
def person(db):
    return _make_user("person@example.org")


@pytest.fixture
def protected(person):
    _give_authenticator(person)
    return person


class TestLogins:
    def test_without_authenticator_the_password_is_enough(self, client, person):
        _password_login(client, person)

        assert _logged_in(client)
        assert client.get(reverse("accounts:settings")).status_code == 200

    def test_password_asks_for_a_code(self, client, protected):
        response = _password_login(client, protected, next="/accounts/settings/")

        assert response["Location"] == reverse("mfa_authenticate")
        assert not _logged_in(client)
        client.post(reverse("mfa_authenticate"), {"code": "000000"})
        assert not _logged_in(client)
        response = client.post(reverse("mfa_authenticate"), {"code": _code()})
        assert response["Location"] == "/accounts/settings/"
        assert client.get("/accounts/settings/").status_code == 200

    def test_a_code_works_once(self, protected):
        code, first, second = _code(), Client(), Client()
        for browser in (first, second):
            _password_login(browser, protected)
            browser.post(reverse("mfa_authenticate"), {"code": code})

        assert _logged_in(first)
        assert not _logged_in(second)

    def test_guessing_codes_is_stopped(self, client, protected):
        _password_login(client, protected)
        for _ in range(5):
            client.post(reverse("mfa_authenticate"), {"code": "000000"})

        client.post(reverse("mfa_authenticate"), {"code": _code()})

        assert not _logged_in(client)

    def test_google_asks_for_a_code(self, client, protected, google_login):  # noqa: F811
        response = google_login(client, protected.email)

        assert response["Location"] == reverse("mfa_authenticate")
        assert not _logged_in(client)

    def test_admin_login_leads_to_the_normal_one(self, client, protected):
        User.objects.filter(pk=protected.pk).update(is_staff=True, is_superuser=True)

        response = client.post("/admin/login/", {"username": protected.email, "password": PASSWORD})

        assert response.status_code == 302
        assert response["Location"].startswith(reverse("account_login"))
        assert not _logged_in(client)

    def test_password_reset_does_not_log_in(self, client, protected):
        client.post(reverse("account_reset_password"), {"email": protected.email})
        link = re.search(r"https?://[^/]+(/accounts/password/reset/key/\S+)", mail.outbox[0].body).group(1)
        form = client.get(link)["Location"]
        client.post(form, {"password1": PASSWORD + "2", "password2": PASSWORD + "2"})

        protected.refresh_from_db()
        assert protected.check_password(PASSWORD + "2")
        assert not _logged_in(client)

    def test_a_session_without_a_code_has_to_log_in_again(self, client, person):
        client.force_login(person)
        _give_authenticator(person)

        assert client.get("/accounts/settings/", headers={"HX-Request": "true"}).status_code == 403
        response = client.get("/accounts/settings/")

        assert response["Location"] == "/accounts/login/?next=%2Faccounts%2Fsettings%2F"
        assert not _logged_in(client)


def _input(client, url, name):
    """The input as the page has it; a post from the test client does not need one."""
    page = client.get(url).content.decode()
    return next((tag for tag in re.findall(r"<input[^>]*>", page) if f'name="{name}"' in tag), "")


class TestSetup:
    def test_the_forms_can_be_filled_in(self, client, person):
        _password_login(client, person)
        assert 'type="password"' in _input(client, reverse("account_reauthenticate"), "password")
        _give_authenticator(person)
        client.logout()
        _password_login(client, person)
        assert _input(client, reverse("mfa_authenticate"), "code")

    @pytest.mark.django_db(transaction=True)
    def test_set_up_and_turn_off(self, client, person):
        other_session = Client()
        other_session.force_login(person)
        _password_login(client, person)
        client.post(reverse("account_reauthenticate"), {"password": PASSWORD})
        page = client.get(reverse("mfa_activate_totp"))
        secret = page.context["form"].secret
        client.post(reverse("mfa_activate_totp"), {"code": _code(secret)})

        authenticator = Authenticator.objects.get(user=person)
        assert secret not in str(authenticator.data)
        assert client.get(reverse("accounts:settings")).status_code == 200
        assert other_session.get(reverse("accounts:settings")).status_code == 302

        client.post(reverse("mfa_deactivate_totp"))
        assert not Authenticator.objects.exists()

    def test_the_password_is_asked_before_setting_it_up(self, client, person):
        _password_login(client, person)

        response = client.get(reverse("mfa_activate_totp"))

        assert response["Location"].startswith(reverse("account_reauthenticate"))

    def test_settings_link_to_it(self, client, person):
        client.force_login(person)

        assert reverse("mfa_index") in client.get(reverse("accounts:settings")).content.decode()


class TestRequired:
    @pytest.fixture(autouse=True)
    def _required(self, settings):
        settings.MFA_REQUIRED = True

    def test_without_authenticator_only_the_setup_opens(self, client, person):
        _password_login(client, person)

        for path in ("/", "/accounts/settings/", "/members/", "/organizations/api-keys/", "/oauth/authorize/"):
            assert client.get(path)["Location"] == reverse("mfa_activate_totp"), path
        assert client.get(reverse("mfa_activate_totp"))["Location"].startswith(reverse("account_reauthenticate"))
        client.post(reverse("account_reauthenticate"), {"password": PASSWORD})
        assert client.get(reverse("mfa_activate_totp")).status_code == 200
        client.get(reverse("accounts:logout"))
        assert not _logged_in(client)

    def test_json_and_htmx_requests_get_403(self, client, person):
        client.force_login(person)

        for headers in ({"Accept": "application/json"}, {"HX-Request": "true"}):
            assert client.get("/notifications/", headers=headers).status_code == 403

    def test_someone_who_has_yet_to_accept_the_terms_gets_there(self, client, person):
        User.objects.filter(pk=person.pk).update(tos_accepted_at=None)
        client.force_login(person)

        assert client.get("/")["Location"] == reverse("accounts:accept_terms")
        assert client.get(reverse("accounts:accept_terms")).status_code == 200

    def test_with_a_code_everything_opens_but_turning_it_off(self, client, protected):
        _password_login(client, protected)
        client.post(reverse("mfa_authenticate"), {"code": _code()})

        assert client.get(reverse("accounts:settings")).status_code == 200
        assert reverse("mfa_deactivate_totp") not in client.get(reverse("mfa_index")).content.decode()
        client.post(reverse("account_reauthenticate"), {"password": PASSWORD})
        client.post(reverse("mfa_deactivate_totp"))
        assert Authenticator.objects.filter(user=protected).exists()

    def test_public_pages_stay_open(self, client):
        assert client.get(reverse("account_login")).status_code == 200
        assert client.get("/health/").status_code == 200


@pytest.fixture
def workspace(organization):
    return Workspace.objects.create(organization=organization, name="Shared")


@pytest.mark.parametrize("required", [False, True])
class TestUnaffected:
    @pytest.fixture(autouse=True)
    def _switch(self, settings, required):
        settings.MFA_REQUIRED = required

    def test_api_key(self, client, person, organization, workspace):
        OrgMembership.objects.create(user=person, organization=organization, org_role="owner")
        WorkspaceMembership.objects.create(user=person, workspace=workspace, workspace_role="owner")
        _give_authenticator(person)
        account = SocialAccount.objects.create(workspace=workspace, platform="bluesky", account_platform_id="a")
        key = api_keys.issue_api_key(
            workspace=workspace, issued_by=person, name="k", permissions=["create_posts"], social_accounts=[account]
        )

        response = client.get("/api/v1/me/", secure=True, headers={"Authorization": f"Bearer {key.plaintext_token}"})

        assert response.status_code == 200

    @pytest.mark.parametrize("has_authenticator", [False, True])
    def test_portal_link(self, client, person, workspace, required, has_authenticator):
        WorkspaceMembership.objects.create(user=person, workspace=workspace, workspace_role="client")
        if has_authenticator:
            _give_authenticator(person)
        token = MagicLinkToken.objects.create(user=person, workspace=workspace)

        client.post(reverse("client_portal:magic_link_entry", args=[token.token]))

        assert client.get(reverse("client_portal:dashboard")).status_code == 200
        # The link alone must not open more than the portal where a code is due.
        response = client.get("/accounts/settings/")
        if required or has_authenticator:
            assert response["Location"] == reverse("client_portal:dashboard")
        else:
            assert response.status_code == 200


class TestAdmin:
    def _admin(self, client, **kwargs):
        user = _make_user("staff@example.org", is_staff=True, **kwargs)
        client.force_login(user)
        return user

    def test_a_superuser_removes_a_lost_authenticator_without_seeing_the_secret(self, client, protected):
        self._admin(client, is_superuser=True)
        authenticator = Authenticator.objects.get(user=protected)
        page = client.get(reverse("admin:mfa_authenticator_change", args=[authenticator.pk])).content.decode()
        assert protected.email in page
        assert authenticator.data["secret"] not in page

        client.post(reverse("admin:mfa_authenticator_delete", args=[authenticator.pk]), {"post": "yes"})

        assert not Authenticator.objects.exists()

    def test_other_staff_can_look_but_not_change_accounts(self, client, protected):
        staff = self._admin(client)
        staff.user_permissions.set(
            Permission.objects.filter(content_type__model__in=["user", "authenticator", "emailaddress"])
        )
        authenticator = Authenticator.objects.get(user=protected)
        address = EmailAddress.objects.get(user=protected)

        assert client.get(reverse("admin:accounts_user_change", args=[protected.pk])).status_code == 200
        for url in (
            reverse("admin:accounts_user_change", args=[protected.pk]),
            reverse("admin:auth_user_password_change", args=[protected.pk]),
            reverse("admin:accounts_user_add"),
            reverse("admin:account_emailaddress_change", args=[address.pk]),
            reverse("admin:mfa_authenticator_delete", args=[authenticator.pk]),
        ):
            assert client.post(url, {"post": "yes"}).status_code == 403, url
