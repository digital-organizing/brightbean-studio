"""The creatives library: versions per language, files, and creatives on plan lines."""

import io
import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.accounts.models import User
from apps.ads import creatives, plans
from apps.ads.models import AdCreative, AdCreativeVersion, AdPlan, AdPlanRowCreative
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.workspaces.models import Workspace


def _login(client, organization, workspace, role, email="member@example.com"):
    user = User.objects.create_user(email=email, password="x", name="M", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.MEMBER)
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=role)
    client.force_login(user)
    return user


def _url(name, workspace, **kwargs):
    return reverse(f"ads:{name}", kwargs={"workspace_id": workspace.id, **kwargs})


def _picture(width, height, name="visual.png"):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, "PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


@pytest.fixture
def editor(client, organization, workspace):
    return _login(client, organization, workspace, "editor")


@pytest.fixture
def creative(workspace):
    return AdCreative.objects.create(workspace=workspace, name="Keyvisual")


@pytest.fixture
def plan(workspace):
    return AdPlan.objects.create(workspace=workspace, name="Autumn", currency="CHF")


def _form(creative, **extra):
    """What the creative's page posts: its name and every version's fields."""
    data = {"name": creative.name, "notes": creative.notes}
    for version in creative.versions.all():
        for field in creatives.AdCreativeVersionForm.Meta.fields:
            data[f"v-{version.id}-{field}"] = getattr(version, field)
    data.update(extra)
    return data


@pytest.mark.django_db
def test_a_creative_is_created_from_the_library_and_opened(client, editor, workspace):
    response = client.post(_url("creative_list", workspace), {"name": "Keyvisual"})

    created = AdCreative.objects.get()
    assert response.status_code == 302 and response.url == _url("creative_detail", workspace, creative_id=created.id)
    assert (created.workspace, created.created_by) == (workspace, editor)
    listing = client.get(_url("creative_list", workspace))
    assert [s["creative"] for s in listing.context["summaries"]] == [created]


@pytest.mark.django_db
def test_languages_are_added_one_each_and_a_new_one_can_start_as_a_copy(client, editor, workspace, creative):
    url = _url("creative_detail", workspace, creative_id=creative.id)

    client.post(url, _form(creative, then="add:de"))
    german = creative.versions.get()
    client.post(
        url,
        _form(
            creative, **{f"v-{german.id}-headline": "Ja zur Initiative", "then": "add:fr", "copy_from": str(german.id)}
        ),
    )

    french = creative.versions.get(language="fr")
    # What was typed is saved before the language is added, and copied into it.
    assert creative.versions.get(language="de").headline == "Ja zur Initiative"
    assert french.headline == "Ja zur Initiative"
    # The same language twice, or "all languages" beside single ones, is not offered or taken.
    client.post(url, _form(creative, then="add:de"))
    client.post(url, _form(creative, then="add:"))
    assert sorted(creative.versions.values_list("language", flat=True)) == ["de", "fr"]
    assert dict(creatives.free_languages(creative)).keys() == {"it", "en", "rm"}


@pytest.mark.django_db
def test_saving_stores_every_version_and_a_bad_link_is_refused_at_its_field(client, editor, workspace, creative):
    german = AdCreativeVersion.objects.create(creative=creative, language="de")
    url = _url("creative_detail", workspace, creative_id=creative.id)

    bad = client.post(url, _form(creative, **{f"v-{german.id}-link_url": "not a link", "name": "Renamed"}))
    assert bad.status_code == 400 and "link_url" in bad.context["version_forms"][0].errors
    creative.refresh_from_db()
    assert creative.name == "Keyvisual"  # nothing is half-saved

    good = client.post(url, _form(creative, **{f"v-{german.id}-link_url": "https://example.org/ja", "name": "Renamed"}))
    creative.refresh_from_db()
    german.refresh_from_db()
    assert good.status_code == 302 and (creative.name, german.link_url) == ("Renamed", "https://example.org/ja")


@pytest.mark.django_db
def test_a_changed_text_or_file_sends_an_approved_version_back_to_draft(
    client, editor, workspace, creative, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    german = AdCreativeVersion.objects.create(creative=creative, language="de", headline="Ja", status="approved")
    french = AdCreativeVersion.objects.create(creative=creative, language="fr", headline="Oui", status="approved")
    url = _url("creative_detail", workspace, creative_id=creative.id)

    client.post(url, _form(creative, **{f"v-{german.id}-headline": "Ja!"}))
    german.refresh_from_db()
    french.refresh_from_db()
    assert (german.status, french.status) == ("draft", "approved")  # only the language that changed

    assets = _url("creative_assets", workspace, creative_id=creative.id, version_id=french.id)
    client.post(assets, {"files": [_picture(1080, 1350)]})
    french.refresh_from_db()
    assert french.status == "draft"


@pytest.mark.django_db
def test_uploaded_files_land_in_the_media_library_and_show_their_format(
    client, editor, workspace, creative, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    version = AdCreativeVersion.objects.create(creative=creative, language="de")
    url = _url("creative_assets", workspace, creative_id=creative.id, version_id=version.id)

    response = client.post(url, {"files": [_picture(1080, 1080, "feed.png"), _picture(1080, 1920, "story.png")]})

    assert response.status_code == 200
    assert [asset.ratio for asset in version.assets.all()] == ["1:1", "9:16"]
    assert all(asset.media.workspace == workspace for asset in version.assets.all())
    assert b"1:1" in response.content and b"9:16" in response.content

    not_media = client.post(url, {"files": [SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")]})
    assert b"Not added." in not_media.content and version.assets.count() == 2

    first = version.assets.first()
    removed = client.post(
        _url("creative_asset_delete", workspace, creative_id=creative.id, version_id=version.id, asset_id=first.id)
    )
    assert removed.status_code == 200 and version.assets.count() == 1
    assert type(first.media).objects.filter(id=first.media_id).exists()  # the file stays in the library


@pytest.mark.django_db
def test_a_creative_on_a_line_cannot_be_deleted_and_says_where_it_is_used(client, editor, workspace, creative, plan):
    row = plans.create_row(plan, {"name": "fb-ig_feed"})
    AdPlanRowCreative.objects.create(row=row, creative=creative)
    url = _url("creative_detail", workspace, creative_id=creative.id)

    refused = client.post(url, _form(creative, then="delete"), follow=True)
    assert AdCreative.objects.filter(id=creative.id).exists()
    assert "used on plan lines" in refused.content.decode() and "fb-ig_feed" in refused.content.decode()

    row.creative_links.all().delete()
    client.post(url, _form(creative, then="delete"))
    assert not AdCreative.objects.exists()


@pytest.mark.django_db
def test_a_line_takes_creatives_from_its_own_workspace_and_reports_missing_languages(
    client, editor, organization, workspace, creative, plan
):
    AdCreativeVersion.objects.create(creative=creative, language="de")
    snippets = AdCreative.objects.create(workspace=workspace, name="Snippets")
    AdCreativeVersion.objects.create(creative=snippets, language="")
    foreign = AdCreative.objects.create(
        workspace=Workspace.objects.create(organization=organization, name="B"), name="Theirs"
    )
    row = plans.create_row(plan, {"name": "a", "languages": "DE 70 / FR 30"})
    url = _url("plan_row_creatives", workspace, plan_id=plan.id, row_id=row.id)

    offered = client.get(url).json()["creatives"]
    assert [(c["name"], [v["label"] for v in c["versions"]]) for c in offered] == [
        ("Keyvisual", ["DE"]),
        ("Snippets", ["All languages"]),
    ]

    put = lambda ids: client.put(url, data=json.dumps({"creatives": ids}), content_type="application/json")  # noqa: E731
    stored = put([str(creative.id), str(snippets.id)])
    assert stored.status_code == 200
    assert stored.json()["row"]["creatives"] == [
        {"id": str(creative.id), "name": "Keyvisual", "missing": ["FR"], "empty": False, "state": "draft"},
        {"id": str(snippets.id), "name": "Snippets", "missing": [], "empty": False, "state": "draft"},
    ]
    assert put([str(foreign.id)]).status_code == 400
    assert put([str(snippets.id)]).json()["row"]["creatives"][0]["name"] == "Snippets"
    assert list(row.creative_links.values_list("creative__name", flat=True)) == ["Snippets"]


@pytest.mark.django_db
def test_viewers_see_creatives_but_cannot_change_them(client, organization, workspace, creative, plan):
    _login(client, organization, workspace, "viewer")
    row = plans.create_row(plan, {"name": "a"})
    detail = _url("creative_detail", workspace, creative_id=creative.id)

    assert client.get(_url("creative_list", workspace)).status_code == 200
    assert client.get(detail).status_code == 200
    assert client.post(_url("creative_list", workspace), {"name": "X"}).status_code == 403
    assert client.post(detail, _form(creative, name="X")).status_code == 403
    put = client.put(
        _url("plan_row_creatives", workspace, plan_id=plan.id, row_id=row.id),
        data=json.dumps({"creatives": [str(creative.id)]}),
        content_type="application/json",
    )
    assert put.status_code == 403
    other = Workspace.objects.create(organization=organization, name="B")
    assert client.get(_url("creative_detail", other, creative_id=creative.id)).status_code in (403, 404)


@pytest.mark.django_db
def test_an_ad_link_is_a_web_address_and_a_bare_domain_becomes_https(client, editor, workspace, creative):
    german = AdCreativeVersion.objects.create(creative=creative, language="de")
    url = _url("creative_detail", workspace, creative_id=creative.id)

    assert client.post(url, _form(creative, **{f"v-{german.id}-link_url": "ftp://example.org/x"})).status_code == 400
    client.post(url, _form(creative, **{f"v-{german.id}-link_url": "www.example.org/ja"}))

    german.refresh_from_db()
    assert german.link_url == "https://www.example.org/ja"


@pytest.mark.django_db
def test_the_library_is_searched_by_any_part_of_a_file_name(client, editor, workspace, creative, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    version = AdCreativeVersion.objects.create(creative=creative, language="de")
    client.post(
        _url("creative_assets", workspace, creative_id=creative.id, version_id=version.id),
        {"files": [_picture(1080, 1080, "feed-visual.png"), _picture(1080, 1920, "story.png")]},
    )

    found = creatives.library_media(workspace, "visu")

    assert [media.filename for media in found] == ["feed-visual.png"]
    assert len(creatives.library_media(workspace)) == 2


@pytest.mark.django_db
def test_languages_and_formats_are_listed_in_the_agencys_order(workspace, creative):
    for code in ("it", "en", "de", "fr"):
        AdCreativeVersion.objects.create(creative=creative, language=code)

    assert [form.instance.language for form in creatives.version_forms(creative)] == ["de", "fr", "it", "en"]
    assert [v["label"] for v in creatives.summaries(workspace.id)[0]["versions"]] == ["DE", "FR", "IT", "EN"]


@pytest.mark.django_db
def test_the_plans_own_creative_text_suggests_library_creatives_and_makes_missing_ones(
    client, editor, workspace, creative, plan
):
    row = plans.create_row(plan, {"name": "a", "creative": "keyvisual, Snippets"})
    url = _url("plan_row_creatives", workspace, plan_id=plan.id, row_id=row.id)

    answer = client.get(url).json()
    assert (answer["text"], answer["unmatched"]) == ("keyvisual, Snippets", ["Snippets"])
    assert [(c["name"], c["suggested"]) for c in answer["creatives"]] == [("Keyvisual", True)]

    made = client.put(
        url, data=json.dumps({"creatives": [str(creative.id)], "create": ["Snippets"]}), content_type="application/json"
    )
    assert [c["name"] for c in made.json()["row"]["creatives"]] == ["Keyvisual", "Snippets"]
    assert AdCreative.objects.get(name="Snippets").workspace == workspace
    assert plans.serialize_one(row)["creative"] == "keyvisual, Snippets"  # the plan's text is kept
