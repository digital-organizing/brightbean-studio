"""A person connecting their own Meta account, for pushes only a person may make."""

from datetime import UTC, datetime, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.ads import connect
from apps.ads.models import AdUserToken
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.notifications.models import Notification
from providers.ads.types import AdsTokenInfo


class FakeMeta:
    def __init__(self, scopes=("ads_management", "ads_read"), valid=True):
        self.scopes, self.valid, self.seen = set(scopes), valid, {}

    def login_url(self, redirect_uri, state, config_id=""):
        self.seen["redirect_uri"] = redirect_uri
        return f"https://www.facebook.com/dialog/oauth?state={state}"

    def exchange_code(self, code, redirect_uri):
        self.seen["code"] = code
        return "long-lived-token"

    def inspect_token(self, token):
        return AdsTokenInfo(
            is_valid=self.valid,
            token_type="USER",
            app_id="1",
            subject_id="p-1",
            scopes=self.scopes,
            expires_at=datetime(2026, 12, 4, tzinfo=UTC),
            raw={},
        )

    def user_name(self, token):
        return "Sandro Covo"


def _member(client, organization, workspace, role):
    user = User.objects.create_user(
        email=f"{role}@example.com", password="x", name=role, tos_accepted_at=timezone.now()
    )
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.MEMBER)
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=role)
    client.force_login(user)
    return user


def _connect_url(workspace, query=""):
    return reverse("ads:meta_connect", kwargs={"workspace_id": workspace.id}) + query


@pytest.fixture
def meta(monkeypatch):
    fake = FakeMeta()
    monkeypatch.setattr(connect, "get_ads_provider_for_org", lambda platform, org_id: fake)
    return fake


@pytest.mark.django_db
def test_a_manager_connects_their_own_account_and_lands_back_on_the_plan(client, organization, workspace, meta):
    user = _member(client, organization, workspace, "manager")
    back = f"/workspace/{workspace.id}/ads/plans/"

    start = client.get(_connect_url(workspace, f"?next={back}"))
    assert start.status_code == 302 and start.url.startswith("https://www.facebook.com/dialog/oauth?state=")
    assert meta.seen["redirect_uri"].endswith("/ads/meta/callback/")
    state = start.url.split("state=")[1]

    done = client.get(reverse("ads_meta_callback"), {"code": "abc", "state": state})

    stored = AdUserToken.objects.get()
    assert done.status_code == 302 and done.url == back
    assert (stored.user, stored.organization, stored.subject_name, stored.access_token) == (
        user,
        organization,
        "Sandro Covo",
        "long-lived-token",
    )
    assert stored.token_expires_at == datetime(2026, 12, 4, tzinfo=UTC)
    assert connect.is_usable(stored, datetime(2026, 10, 5, tzinfo=UTC))
    # The same state cannot be used a second time.
    again = client.get(reverse("ads_meta_callback"), {"code": "abc", "state": state})
    assert again.status_code == 302 and AdUserToken.objects.count() == 1


@pytest.mark.django_db
def test_the_way_back_stays_inside_the_workspaces_ads_pages(client, organization, workspace, meta):
    _member(client, organization, workspace, "manager")

    start = client.get(_connect_url(workspace, "?next=https://evil.example/"))
    done = client.get(reverse("ads_meta_callback"), {"code": "abc", "state": start.url.split("state=")[1]})

    assert done.url == f"/workspace/{workspace.id}/ads/plans/"


@pytest.mark.django_db
def test_a_login_without_the_ads_permission_or_a_cancelled_one_stores_nothing(client, organization, workspace, meta):
    _member(client, organization, workspace, "manager")
    meta.scopes = {"ads_read"}
    start = client.get(_connect_url(workspace))
    client.get(reverse("ads_meta_callback"), {"code": "abc", "state": start.url.split("state=")[1]})
    assert not AdUserToken.objects.exists()

    start = client.get(_connect_url(workspace))
    client.get(reverse("ads_meta_callback"), {"error": "access_denied", "state": start.url.split("state=")[1]})
    assert not AdUserToken.objects.exists()


@pytest.mark.django_db
def test_connecting_needs_the_right_to_push_and_a_state_from_this_session(client, organization, workspace, meta):
    _member(client, organization, workspace, "editor")
    assert client.get(_connect_url(workspace)).status_code == 403

    _member(client, organization, workspace, "manager")
    forged = client.get(reverse("ads_meta_callback"), {"code": "abc", "state": "not-a-state"})
    assert forged.status_code == 302 and not AdUserToken.objects.exists()


@pytest.mark.django_db
def test_disconnecting_forgets_only_ones_own_token(client, organization, workspace, user):
    AdUserToken.objects.create(user=user, organization=organization, platform="meta", subject_id="a", access_token="t1")
    me = _member(client, organization, workspace, "manager")
    AdUserToken.objects.create(user=me, organization=organization, platform="meta", subject_id="b", access_token="t2")

    client.post(reverse("ads:meta_disconnect", kwargs={"workspace_id": workspace.id}))

    assert list(AdUserToken.objects.values_list("user", flat=True)) == [user.pk]


@pytest.mark.django_db
def test_the_owner_is_told_once_a_week_before_the_connection_ends(user, organization):
    now = timezone.now()
    token = AdUserToken.objects.create(
        user=user,
        organization=organization,
        platform="meta",
        subject_id="a",
        access_token="t",
        token_expires_at=now + timedelta(days=20),
    )

    assert connect.remind_expiring(now) == 0
    assert connect.remind_expiring(now + timedelta(days=14)) == 1
    assert connect.remind_expiring(now + timedelta(days=15)) == 0
    assert Notification.objects.filter(user=user, event_type="ad_connection_expiring").count() == 1
    token.refresh_from_db()
    assert token.expiry_notified_at is not None
