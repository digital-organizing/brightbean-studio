"""The ads overview page: who gets in, what it shows."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.ads.models import AdAccount, AdCampaign, SpendSnapshot
from apps.ads.sync import account_today
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.workspaces.models import Workspace


def _member(organization, workspace, role, email="member@example.com"):
    user = User.objects.create_user(email=email, password="x", name="M", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.MEMBER)
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=role)
    return user


def _url(workspace, **params):
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return reverse("ads:overview", kwargs={"workspace_id": workspace.id}) + (f"?{query}" if query else "")


@pytest.fixture
def editor(client, organization, workspace):
    user = _member(organization, workspace, "editor")
    client.force_login(user)
    return user


@pytest.mark.django_db
def test_anonymous_users_are_sent_to_login(client, workspace):
    assert client.get(_url(workspace)).status_code == 302


@pytest.mark.django_db
def test_a_role_without_view_ads_is_refused(client, organization, workspace, account):
    client.force_login(_member(organization, workspace, "contributor"))

    assert client.get(_url(workspace)).status_code == 403


@pytest.mark.django_db
def test_a_non_member_cannot_read_another_workspaces_ads(client, organization, workspace, account):
    elsewhere = Workspace.objects.create(organization=organization, name="Other")
    client.force_login(_member(organization, elsewhere, "owner"))

    assert client.get(_url(workspace)).status_code == 403


@pytest.mark.django_db
def test_without_an_assigned_account_the_page_says_how_to_get_one(client, editor, workspace):
    response = client.get(_url(workspace))

    assert response.status_code == 200
    assert "No ad account assigned" in response.content.decode()
    assert str(workspace.id) in response.content.decode()


@pytest.mark.django_db
def test_overview_shows_totals_campaigns_and_the_sidebar_entry(client, editor, workspace, account):
    today = account_today(account)
    AdCampaign.objects.create(
        ad_account=account,
        platform_campaign_id="c1",
        name="Autumn push",
        status="ACTIVE",
        lifetime_budget_minor=1_500_000,
        last_seen_at=timezone.now(),
    )
    SpendSnapshot.objects.create(
        ad_account=account,
        date=today,
        platform_campaign_id="c1",
        platform_adset_id="a1",
        adset_name="Zurich 25-44",
        spend=Decimal("14999.26"),
        impressions=120_000,
        link_clicks=2400,
    )

    response = client.get(_url(workspace))
    html = response.content.decode()

    assert response.status_code == 200
    # Amounts and counts in the Swiss form the agency's plans use.
    assert "CHF 14’999.26" in html and "120’000" in html and "2.00%" in html
    assert "Autumn push" in html and "Zurich 25-44" in html and "CHF 15’000.00 / total" in html
    assert "delivering" in html
    assert response.context["days"] == 30
    assert f'href="{reverse("ads:overview", kwargs={"workspace_id": workspace.id})}"' in html


@pytest.mark.django_db
def test_range_and_account_parameters_are_validated(client, editor, workspace, account, connection, organization):
    second = AdAccount.objects.create(connection=connection, workspace=workspace, platform_account_id="222", name="B")
    foreign_workspace = Workspace.objects.create(organization=organization, name="Other")
    foreign = AdAccount.objects.create(connection=connection, workspace=foreign_workspace, platform_account_id="333")

    assert client.get(_url(workspace, range=90, account=second.id)).context["account"] == second
    assert client.get(_url(workspace, range=90)).context["days"] == 90
    assert client.get(_url(workspace, range="abc")).context["days"] == 30
    assert client.get(_url(workspace, range=12)).context["days"] == 30
    # An account from another workspace, or junk, falls back to this workspace's first.
    assert client.get(_url(workspace, account=foreign.id)).context["account"] == account
    assert client.get(_url(workspace, account="junk")).context["account"] == account


@pytest.mark.django_db
def test_a_failed_sync_is_shown_with_the_stale_numbers(client, editor, workspace, account):
    account.last_sync_error = "Meta Ads API error 400: no access"
    account.last_synced_at = timezone.now() - timedelta(hours=5)
    account.save()

    html = client.get(_url(workspace)).content.decode()

    assert "The last sync failed" in html and "no access" in html
