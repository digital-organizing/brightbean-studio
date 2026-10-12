"""Client approval of creatives: sending, deciding, and what a client sees in the portal."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.ads import plans, review
from apps.ads.models import AdComment, AdCreative, AdCreativeVersion, AdPlan, AdPlanRowCreative
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.notifications.models import Notification
from apps.workspaces.models import Workspace


def _member(organization, workspace, role, email):
    user = User.objects.create_user(
        email=email, password="x", name=email.split("@")[0].title(), tos_accepted_at=timezone.now()
    )
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.MEMBER)
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=role)
    return user


def _portal(client, user, workspace):
    client.force_login(user)
    session = client.session
    session["is_portal_session"] = True
    session["portal_workspace_id"] = str(workspace.id)
    session.save()
    return client


@pytest.fixture
def planner(organization, workspace):
    return _member(organization, workspace, "editor", "planner@agency.ch")


@pytest.fixture
def anna(organization, workspace):
    return _member(organization, workspace, "client", "anna@client.ch")


@pytest.fixture
def beat(organization, workspace):
    return _member(organization, workspace, "client", "beat@client.ch")


@pytest.fixture
def creative(workspace, planner):
    return AdCreative.objects.create(workspace=workspace, name="Keyvisual", created_by=planner)


@pytest.fixture
def german(creative):
    return AdCreativeVersion.objects.create(creative=creative, language="de", headline="Ja zur Initiative")


@pytest.fixture
def french(creative):
    return AdCreativeVersion.objects.create(creative=creative, language="fr", headline="Oui à l'initiative")


@pytest.mark.django_db
def test_a_version_is_approved_only_when_everyone_asked_has_approved(planner, anna, beat, german):
    review.send_to_client([german], [anna, beat], planner, note="Bitte bis Freitag.")
    german.refresh_from_db()
    assert german.status == "in_review" and german.sent_at
    # Each of them is mailed a link to the portal; the note is a comment they can see.
    asked = Notification.objects.filter(event_type="ad_creative_approval_requested")
    assert {n.user for n in asked} == {anna, beat} and all("/portal/ads/" in n.data["action_url"] for n in asked)
    assert AdComment.objects.get().visibility == "external"

    assert review.approve(german, anna) is False
    german.refresh_from_db()
    assert german.status == "in_review"  # Beat has not decided

    assert review.approve(german, beat) is True
    german.refresh_from_db()
    assert german.status == "approved" and german.approved_at
    assert Notification.objects.filter(user=planner, event_type="ad_creative_approved").count() == 1


@pytest.mark.django_db
def test_one_request_for_changes_sends_it_back_and_needs_a_reason(planner, anna, beat, german):
    review.send_to_client([german], [anna, beat], planner)
    review.approve(german, anna)

    with pytest.raises(review.ReviewError):
        review.request_changes(german, beat, "  ")
    review.request_changes(german, beat, "Das Logo fehlt.")

    german.refresh_from_db()
    assert german.status == "changes_requested"
    told = Notification.objects.get(user=planner, event_type="ad_creative_changes_requested")
    assert "Das Logo fehlt." in told.body
    # Anna can no longer act on it, and sending again asks everyone afresh.
    with pytest.raises(review.ReviewError):
        review.approve(german, anna)
    review.send_to_client([german], [anna, beat], planner)
    assert set(german.approvals.values_list("decision", flat=True)) == {"pending"}


@pytest.mark.django_db
def test_only_named_client_contacts_decide_and_only_what_is_ready_is_sent(
    organization, workspace, planner, anna, beat, creative, german
):
    empty = AdCreativeVersion.objects.create(creative=creative, language="it")
    outsider = _member(
        organization, Workspace.objects.create(organization=organization, name="B"), "client", "x@other.ch"
    )

    with pytest.raises(review.ReviewError, match="no text and no files"):
        review.send_to_client([german, empty], [anna], planner)
    with pytest.raises(review.ReviewError, match="client contact"):
        review.send_to_client([german], [planner, outsider], planner)  # neither is a client of this workspace
    german.refresh_from_db()
    assert german.status == "draft"  # nothing was half-sent

    review.send_to_client([german], [anna], planner)
    with pytest.raises(review.ReviewError):
        review.approve(german, beat)  # a client contact, but not asked for this one
    with pytest.raises(review.ReviewError, match="already with the client"):
        review.send_to_client([german], [anna], planner)


@pytest.mark.django_db
def test_changing_or_taking_back_a_sent_version_ends_the_round(client, organization, workspace, planner, anna, german):
    review.send_to_client([german], [anna], planner)
    review.withdraw(german, planner)
    german.refresh_from_db()
    assert german.status == "draft" and not german.approvals.exists()

    review.send_to_client([german], [anna], planner)
    review.approve(german, anna)
    client.force_login(planner)
    url = reverse("ads:creative_detail", kwargs={"workspace_id": workspace.id, "creative_id": german.creative_id})
    fields = {
        f"v-{german.id}-{name}": getattr(german, name)
        for name in ("primary_text", "description", "link_url", "call_to_action")
    }
    client.post(url, {"name": "Keyvisual", "notes": "", **fields, f"v-{german.id}-headline": "Ja!"})

    german.refresh_from_db()
    assert german.status == "draft" and german.approved_at is None and not german.approvals.exists()
    log = list(german.review_actions.all())
    assert [a.action for a in log] == ["sent", "withdrawn", "sent", "approved", "edited"]
    assert log[-1].user == planner  # the history names who changed it


@pytest.mark.django_db
def test_the_creative_page_sends_takes_back_and_comments(
    client, organization, workspace, planner, anna, beat, german, french
):
    client.force_login(planner)
    url = reverse("ads:creative_detail", kwargs={"workspace_id": workspace.id, "creative_id": german.creative_id})
    base = {"name": "Keyvisual", "notes": ""}
    for version in (german, french):
        base.update(
            {
                f"v-{version.id}-{n}": getattr(version, n)
                for n in ("primary_text", "headline", "description", "link_url", "call_to_action")
            }
        )

    page = client.get(url)
    assert [u.email for u in page.context["client_contacts"]] == ["anna@client.ch", "beat@client.ch"]

    sent = client.post(
        url, {**base, "then": "send", "send_versions": [str(german.id)], "approvers": [str(anna.id)]}, follow=True
    )
    assert "Sent to Anna for approval" in sent.content.decode()
    german.refresh_from_db()
    french.refresh_from_db()
    assert (german.status, french.status) == ("in_review", "draft")
    assert list(german.approvals.values_list("user__email", flat=True)) == ["anna@client.ch"]

    nobody = client.post(url, {**base, "then": "send", "send_versions": [str(french.id)]}, follow=True)
    assert "Choose at least one client contact" in nobody.content.decode()

    client.post(url, {**base, "then": f"withdraw:{german.id}"})
    german.refresh_from_db()
    assert german.status == "draft"

    client.post(url, {**base, "then": "comment", "comment_body": "Logo noch offen", "comment_visibility": "internal"})
    client.post(
        url, {**base, "then": "comment", "comment_body": "Neue Version folgt", "comment_visibility": "external"}
    )
    assert [c.visibility for c in AdComment.objects.all()] == ["internal", "external"]
    seen_by_client = [entry["text"] for entry in review.timeline(german.creative, for_client=True) if entry["text"]]
    assert seen_by_client == ["Neue Version folgt"]


@pytest.mark.django_db
def test_the_portal_shows_a_contact_what_they_were_asked_and_takes_their_decision(
    client, organization, workspace, planner, anna, beat, creative, german, french
):
    other = AdCreative.objects.create(workspace=workspace, name="Not for Anna")
    hidden = AdCreativeVersion.objects.create(creative=other, language="de", headline="Geheim")
    review.send_to_client([german, french], [anna, beat], planner)
    review.send_to_client([hidden], [beat], planner)
    review.add_comment(creative, planner, "intern: Budget knapp", external=False)
    _portal(client, anna, workspace)

    page = client.get(reverse("client_portal:ads_queue"))
    html = page.content.decode()
    assert page.status_code == 200
    assert [card["creative"].name for card in page.context["pending"]] == ["Keyvisual"]
    assert "Ja zur Initiative" in html and "Oui à l&#x27;initiative" in html
    assert "Geheim" not in html and "Budget knapp" not in html and "Approve all 2 languages" in html

    # A version she was not asked about cannot be decided by guessing its address.
    assert client.post(reverse("client_portal:ads_approve", kwargs={"version_id": hidden.id})).status_code == 400
    hidden.refresh_from_db()
    assert hidden.status == "in_review" and not hidden.approvals.filter(decision="approved").exists()

    assert client.post(reverse("client_portal:ads_approve", kwargs={"version_id": german.id})).status_code == 302
    refused = client.post(
        reverse("client_portal:ads_request_changes", kwargs={"version_id": french.id}), {"comment": ""}
    )
    assert refused.status_code == 400
    client.post(
        reverse("client_portal:ads_request_changes", kwargs={"version_id": french.id}), {"comment": "Titre trop long"}
    )

    german.refresh_from_db()
    french.refresh_from_db()
    assert (german.status, french.status) == ("in_review", "changes_requested")
    after = client.get(reverse("client_portal:ads_queue"))
    assert not after.context["pending"] and "Titre trop long" in after.content.decode()

    _portal(client, beat, workspace)
    client.post(reverse("client_portal:ads_approve_all", kwargs={"creative_id": creative.id}))
    german.refresh_from_db()
    assert german.status == "approved"


@pytest.mark.django_db
def test_the_portal_needs_a_portal_session(client, workspace, planner, german, anna):
    review.send_to_client([german], [anna], planner)
    client.force_login(anna)  # signed in, but not through the portal

    response = client.get(reverse("client_portal:ads_queue"))

    assert response.status_code == 302 and "expired" in response.url


@pytest.mark.django_db
def test_a_waiting_contact_is_reminded_after_two_days_and_twice_at_most(planner, anna, beat, german):
    review.send_to_client([german], [anna, beat], planner)
    review.approve(german, anna)
    now = timezone.now()

    assert review.remind_waiting_approvers(now + timedelta(hours=47)) == 0
    assert review.remind_waiting_approvers(now + timedelta(hours=49)) == 1  # Beat only
    assert review.remind_waiting_approvers(now + timedelta(hours=60)) == 0  # not again so soon
    assert review.remind_waiting_approvers(now + timedelta(hours=100)) == 1
    assert review.remind_waiting_approvers(now + timedelta(hours=200)) == 0  # two were enough

    reminders = Notification.objects.filter(user=beat, title__startswith="Reminder")
    assert reminders.count() == 2 and not Notification.objects.filter(user=anna, title__startswith="Reminder").exists()


@pytest.mark.django_db
def test_a_plan_line_shows_how_far_its_creatives_are_with_the_client(
    workspace, planner, anna, creative, german, french
):
    plan = AdPlan.objects.create(workspace=workspace, name="Autumn", currency="CHF")
    row = plans.create_row(plan, {"name": "a", "languages": "DE / FR"})
    AdPlanRowCreative.objects.create(row=row, creative=creative)
    state = lambda: plans.serialize_one(row)["creatives"][0]["state"]  # noqa: E731

    assert state() == "draft"
    review.send_to_client([german, french], [anna], planner)
    review.approve(german, anna)
    assert state() == "in_review"  # French still waits: the line needs both
    review.approve(french, anna)
    assert state() == "approved"


@pytest.mark.django_db
def test_a_contact_only_sees_the_history_of_languages_they_were_asked_about(
    planner, anna, beat, creative, german, french
):
    review.send_to_client([german], [anna, beat], planner)
    review.send_to_client([french], [anna], planner)
    review.approve(french, anna)

    for_beat = review.timeline(creative, for_client=True, versions=[german])

    assert {entry["language"] for entry in for_beat} == {"DE"}


@pytest.mark.django_db
def test_client_contacts_cannot_open_the_agencys_ads_pages(client, organization, workspace, anna, creative, german):
    review.add_comment(creative, anna, "x", external=False)
    client.force_login(anna)

    for name, kwargs in (
        ("overview", {}),
        ("plan_list", {}),
        ("creative_list", {}),
        ("creative_detail", {"creative_id": creative.id}),
    ):
        url = reverse(f"ads:{name}", kwargs={"workspace_id": workspace.id, **kwargs})
        assert client.get(url).status_code == 403, name
