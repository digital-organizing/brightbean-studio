"""The plan pages and the grid's JSON endpoints: access and behaviour."""

import json

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.ads.models import AdPlan, AdPlanPhase, AdPlanRow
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


def _send(client, method, url, data=None):
    return getattr(client, method)(url, data=json.dumps(data or {}), content_type="application/json")


@pytest.fixture
def plan(workspace):
    return AdPlan.objects.create(workspace=workspace, name="Autumn", currency="CHF")


@pytest.fixture
def editor(client, organization, workspace):
    return _login(client, organization, workspace, "editor")


@pytest.mark.django_db
def test_creating_a_plan_opens_its_grid(client, editor, workspace, account):
    listing = client.get(_url("plan_list", workspace))
    assert listing.context["form"].initial == {"currency": "CHF"}  # from the workspace's ad account

    response = client.post(
        _url("plan_list", workspace),
        {"name": "Autumn", "goal": "Win", "currency": "chf", "total_budget": "30000", "vat_rate": "8.1"},
    )

    plan = AdPlan.objects.get()
    assert response.status_code == 302 and response.url == _url("plan_detail", workspace, plan_id=plan.id)
    assert (plan.currency, plan.created_by, plan.workspace) == ("CHF", editor, workspace)

    page = client.get(response.url)
    config = page.context["grid_config"]
    assert page.status_code == 200 and config["canEdit"] is True
    assert (config["totalBudget"], config["vatRate"], config["phases"]) == (30000.0, 8.1, [])
    assert str(account.id) in config["accounts"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("data", "field"),
    [
        ({"name": "", "currency": "CHF"}, "name"),
        ({"name": "A", "currency": "francs"}, "currency"),
        ({"name": "A", "currency": "CHF", "total_budget": "-1"}, "total_budget"),
        ({"name": "A", "currency": "CHF", "vat_rate": "150"}, "vat_rate"),
        ({"name": "A", "currency": "CHF", "start_date": "2026-09-10", "end_date": "2026-09-01"}, "end_date"),
    ],
)
def test_invalid_plans_are_not_created(client, editor, workspace, data, field):
    response = client.post(_url("plan_list", workspace), data)

    assert response.status_code == 200 and field in response.context["form"].errors
    assert not AdPlan.objects.exists()


@pytest.mark.django_db
def test_view_only_roles_can_read_a_plan_but_change_nothing(client, organization, workspace, plan):
    _login(client, organization, workspace, "viewer")
    phase = AdPlanPhase.objects.create(plan=plan, name="Phase 1")
    row = AdPlanRow.objects.create(plan=plan, name="kept")
    rows_url = _url("plan_rows", workspace, plan_id=plan.id)

    page = client.get(_url("plan_detail", workspace, plan_id=plan.id))
    assert page.status_code == 200 and page.context["grid_config"]["canEdit"] is False
    assert client.get(rows_url).json()["rows"][0]["name"] == "kept"

    assert client.post(_url("plan_list", workspace), {"name": "X", "currency": "CHF"}).status_code == 403
    assert _send(client, "post", rows_url).status_code == 403
    assert _send(client, "patch", rows_url + f"{row.id}/", {"name": "x"}).status_code == 403
    assert client.delete(rows_url + f"{row.id}/").status_code == 403
    assert _send(client, "post", rows_url + "reorder/", {"order": []}).status_code == 403
    assert _send(client, "post", _url("plan_phases", workspace, plan_id=plan.id), {"name": "P"}).status_code == 403
    assert client.delete(_url("plan_phase", workspace, plan_id=plan.id, phase_id=phase.id)).status_code == 403
    assert client.post(_url("plan_update", workspace, plan_id=plan.id), {"action": "archive"}).status_code == 403
    row.refresh_from_db()
    assert row.name == "kept" and AdPlan.objects.count() == 1 and not AdPlan.objects.get().is_archived


@pytest.mark.django_db
def test_a_role_without_view_ads_sees_no_plans(client, organization, workspace, plan):
    _login(client, organization, workspace, "contributor")
    assert client.get(_url("plan_list", workspace)).status_code == 403
    assert client.get(_url("plan_rows", workspace, plan_id=plan.id)).status_code == 403
    assert client.get(_url("plan_chart", workspace, plan_id=plan.id)).status_code == 403


@pytest.mark.django_db
def test_a_plan_is_only_reachable_through_its_own_workspace(client, organization, workspace, plan):
    other = Workspace.objects.create(organization=organization, name="Other")
    _login(client, organization, other, "owner")
    row = AdPlanRow.objects.create(plan=plan, name="kept")

    # Not a member of the plan's workspace.
    assert client.get(_url("plan_detail", workspace, plan_id=plan.id)).status_code == 403
    # A member of another workspace, asking for the plan under that workspace's URL.
    assert client.get(_url("plan_detail", other, plan_id=plan.id)).status_code == 404
    assert client.get(_url("plan_rows", other, plan_id=plan.id)).status_code == 404
    assert (
        _send(client, "patch", _url("plan_row", other, plan_id=plan.id, row_id=row.id), {"name": "x"}).status_code
        == 404
    )


@pytest.mark.django_db
def test_grid_round_trip_phases_lines_edits_and_order(client, editor, workspace, plan):
    phases_url = _url("plan_phases", workspace, plan_id=plan.id)
    rows_url = _url("plan_rows", workspace, plan_id=plan.id)

    first = _send(client, "post", phases_url, {"name": "Phase 1"}).json()["phase"]
    second = _send(client, "post", phases_url, {"name": "Phase 2"}).json()["phase"]
    assert _send(client, "post", phases_url, {"name": ""}).status_code == 400

    created = _send(client, "post", rows_url, {"phase": first["id"]})
    row_id = created.json()["row"]["id"]
    assert created.status_code == 201 and created.json()["row"]["phase"] == first["id"]
    other_id = _send(client, "post", rows_url, {"phase": second["id"], "name": "b"}).json()["row"]["id"]

    edited = _send(client, "patch", rows_url + f"{row_id}/", {"name": "a", "planned_cpm": 15, "volume": 1000})
    assert edited.status_code == 200 and edited.json()["row"]["budget"] == 15.0

    refused = _send(client, "patch", rows_url + f"{row_id}/", {"budget": "-5", "name": "must not stick"})
    assert refused.status_code == 400 and "budget" in refused.json()["errors"]
    assert AdPlanRow.objects.get(id=row_id).name == "a"

    renamed = _send(
        client,
        "patch",
        phases_url + f"{first['id']}/",
        {"name": "Teppich", "start_date": "2026-09-01", "budget": "5000"},
    )
    assert renamed.json()["phase"] == {
        "id": first["id"],
        "name": "Teppich",
        "start_date": "2026-09-01",
        "end_date": "",
        "budget": 5000.0,
    }
    chart = client.get(_url("plan_chart", workspace, plan_id=plan.id))
    # Neither the line's cost nor the phase's spare budget has dates to be drawn over.
    assert chart.status_code == 200 and chart.json()["undated"] == 2

    reordered = _send(client, "post", phases_url, {"order": [second["id"], first["id"]]})
    assert [p["name"] for p in reordered.json()["phases"]] == ["Phase 2", "Teppich"]
    assert [r["name"] for r in client.get(rows_url).json()["rows"]] == ["b", "a"]

    assert _send(client, "post", rows_url + "reorder/", {"order": [row_id, other_id]}).status_code == 200
    assert _send(client, "post", rows_url + "reorder/", {"order": [row_id]}).status_code == 400
    assert _send(client, "post", rows_url + "reorder/", {"order": "x"}).status_code == 400

    assert client.delete(phases_url + f"{first['id']}/").status_code == 200
    assert AdPlanRow.objects.get(id=row_id).phase is None
    assert client.delete(rows_url + f"{row_id}/").status_code == 200
    assert list(AdPlanRow.objects.values_list("name", flat=True)) == ["b"]


@pytest.mark.django_db
def test_malformed_json_is_a_400_not_a_500(client, editor, workspace, plan):
    rows_url = _url("plan_rows", workspace, plan_id=plan.id)
    for body in ("{nope", "[1, 2]"):
        assert client.post(rows_url, data=body, content_type="application/json").status_code == 400
    assert not AdPlanRow.objects.exists()


@pytest.mark.django_db
def test_settings_archive_restore_and_duplicate(client, editor, workspace, plan):
    update_url = _url("plan_update", workspace, plan_id=plan.id)
    row = AdPlanRow.objects.create(plan=plan, name="kept")

    saved = client.post(update_url, {"name": "Renamed", "currency": "EUR", "total_budget": "500"})
    plan.refresh_from_db()
    assert saved.status_code == 302 and (plan.name, plan.currency, plan.total_budget) == ("Renamed", "EUR", 500)

    invalid = client.post(update_url, {"name": "", "currency": "EUR"})
    plan.refresh_from_db()
    assert invalid.status_code == 400 and invalid.context["settings_open"] is True and plan.name == "Renamed"
    assert invalid.context["plan"].name == "Renamed"  # the page shows what is stored, not the rejected value

    duplicated = client.post(update_url, {"action": "duplicate"})
    copy = AdPlan.objects.exclude(id=plan.id).get()
    assert duplicated.url == _url("plan_detail", workspace, plan_id=copy.id) and copy.rows.get().name == "kept"

    assert client.post(update_url, {"action": "archive"}).url == _url("plan_list", workspace)
    rows_url = _url("plan_rows", workspace, plan_id=plan.id)
    assert client.get(_url("plan_detail", workspace, plan_id=plan.id)).context["grid_config"]["canEdit"] is False
    assert _send(client, "post", rows_url).status_code == 403
    assert _send(client, "patch", rows_url + f"{row.id}/", {"name": "x"}).status_code == 403
    assert _send(client, "post", _url("plan_phases", workspace, plan_id=plan.id), {"name": "P"}).status_code == 403
    assert ">Renamed</a>" not in client.get(_url("plan_list", workspace)).content.decode()
    assert ">Renamed</a>" in client.get(_url("plan_list", workspace) + "?archived=1").content.decode()

    client.post(update_url, {"action": "restore"})
    plan.refresh_from_db()
    assert plan.is_archived is False


# ---------------------------------------------------------------------------
# Saved column views
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_grid_is_given_built_in_and_saved_views(client, editor, workspace, plan):
    from apps.ads import plans
    from apps.ads.models import AdPlanView

    AdPlanView.objects.create(workspace=workspace, name="Client call", columns=["budget", "gone_column", "actual"])

    config = client.get(_url("plan_detail", workspace, plan_id=plan.id)).context["grid_config"]

    assert [view["id"] for view in config["builtinViews"]] == ["planning", "reporting", "linking", "all"]
    # Every built-in view only names columns the grid has.
    assert all(set(view["columns"]) <= set(plans.VIEW_COLUMNS) for view in config["builtinViews"])
    # A column the grid no longer has is dropped from a saved view instead of breaking it.
    assert [(view["name"], view["columns"]) for view in config["savedViews"]] == [("Client call", ["budget", "actual"])]
    assert config["canSaveViews"] is True


@pytest.mark.django_db
def test_saving_a_view_stores_columns_in_grid_order_and_resaving_replaces_it(client, editor, workspace):
    from apps.ads.models import AdPlanView

    url = _url("plan_views", workspace)

    created = _send(client, "post", url, {"name": " Client call ", "columns": ["actual", "budget", "start_date"]})
    assert created.status_code == 201
    assert created.json()["view"]["columns"] == ["start_date", "budget", "actual"]

    again = _send(client, "post", url, {"name": "client CALL", "columns": ["budget"]})
    view = AdPlanView.objects.get()
    assert again.json()["view"]["id"] == created.json()["view"]["id"]
    assert (view.name, view.columns, view.created_by, view.workspace) == ("Client call", ["budget"], editor, workspace)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("data", "field"),
    [
        ({"name": "", "columns": ["budget"]}, "name"),
        ({"name": "x" * 61, "columns": ["budget"]}, "name"),
        ({"name": "Reporting", "columns": ["budget"]}, "name"),  # a built-in view's name
        ({"name": "Mine", "columns": ["budget", "password"]}, "columns"),
        ({"name": "Mine", "columns": "budget"}, "columns"),
        ({"name": "Mine"}, "columns"),
    ],
)
def test_invalid_views_are_refused(client, editor, workspace, data, field):
    from apps.ads.models import AdPlanView

    response = _send(client, "post", _url("plan_views", workspace), data)

    assert response.status_code == 400 and field in response.json()["errors"]
    assert not AdPlanView.objects.exists()


@pytest.mark.django_db
def test_views_are_shared_within_a_workspace_and_private_to_it(client, organization, workspace, plan):
    from apps.ads.models import AdPlanView

    other = Workspace.objects.create(organization=organization, name="Other")
    mine = AdPlanView.objects.create(workspace=workspace, name="Mine", columns=["budget"])
    theirs = AdPlanView.objects.create(workspace=other, name="Theirs", columns=["budget"])

    # A viewer sees the workspace's saved views but cannot add or delete any.
    _login(client, organization, workspace, "viewer", email="viewer@example.com")
    config = client.get(_url("plan_detail", workspace, plan_id=plan.id)).context["grid_config"]
    assert [view["name"] for view in config["savedViews"]] == ["Mine"] and config["canSaveViews"] is False
    assert _send(client, "post", _url("plan_views", workspace), {"name": "X", "columns": []}).status_code == 403
    assert client.delete(_url("plan_view", workspace, view_id=mine.id)).status_code == 403

    _login(client, organization, workspace, "editor", email="editor@example.com")
    assert client.delete(_url("plan_view", workspace, view_id=theirs.id)).status_code == 404
    assert client.delete(_url("plan_view", workspace, view_id=mine.id)).status_code == 200
    assert list(AdPlanView.objects.values_list("name", flat=True)) == ["Theirs"]


# ---------------------------------------------------------------------------
# Pasted blocks: several lines at once
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_pasted_block_creates_its_lines_together(client, editor, workspace, plan):
    phase = AdPlanPhase.objects.create(plan=plan, name="Phase 1")
    rows_url = _url("plan_rows", workspace, plan_id=plan.id)
    block = [
        {
            "phase": str(phase.id),
            "section": "Keyvisual",
            "name": "a",
            "budget": "10'000.00",
            "start_date": "01.09.2026",
        },
        {"phase": str(phase.id), "section": "Keyvisual", "name": "b", "targeting": "Alter: 55+\nDE: 70%"},
    ]

    created = _send(client, "post", rows_url, {"rows": block})

    assert created.status_code == 201
    assert [(r["name"], r["phase"], r["section"]) for r in created.json()["rows"]] == [
        ("a", str(phase.id), "Keyvisual"),
        ("b", str(phase.id), "Keyvisual"),
    ]
    assert created.json()["rows"][0]["budget"] == 10000.0 and created.json()["rows"][0]["start_date"] == "2026-09-01"
    assert created.json()["rows"][1]["targeting"] == "Alter: 55+\nDE: 70%"
    assert [r.position for r in AdPlanRow.objects.order_by("position")] == [0, 1]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("block", "message"),
    [
        ([{"name": "ok"}, {"name": "bad", "budget": "-5"}], "Line 2"),
        ([{"name": "ok"}, "not a line"], "Line 2"),
        ([], "Between 1 and"),
        ("nope", "Expected a list"),
        ([{"name": "x"}] * 301, "Between 1 and"),
    ],
)
def test_one_bad_line_refuses_the_whole_block_and_says_which(client, editor, workspace, plan, block, message):
    response = _send(client, "post", _url("plan_rows", workspace, plan_id=plan.id), {"rows": block})

    assert response.status_code == 400 and message in " ".join(response.json()["errors"].values())
    assert not AdPlanRow.objects.exists()


@pytest.mark.django_db
def test_a_paste_updates_and_adds_lines_in_one_action(client, editor, workspace, plan):
    phase = AdPlanPhase.objects.create(plan=plan, name="Phase 1")
    first = AdPlanRow.objects.create(plan=plan, phase=phase, name="old", position=0)
    url = _url("plan_rows_paste", workspace, plan_id=plan.id)

    response = _send(
        client,
        "post",
        url,
        {
            "updates": [{"id": str(first.id), "change": {"name": "one", "budget": "1'000.00"}}],
            "creates": [{"phase": str(phase.id), "name": "two", "start_date": "22.09.2025"}],
        },
    )

    assert response.status_code == 200
    assert [r["name"] for r in response.json()["updated"]] == ["one"]
    assert [(r["name"], r["start_date"], r["phase"]) for r in response.json()["created"]] == [
        ("two", "2025-09-22", str(phase.id))
    ]
    assert list(AdPlanRow.objects.order_by("position").values_list("name", "budget")) == [("one", 1000), ("two", None)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("creates", "message"),
    [
        # The mistake is named by clipboard row and by the column's title, not by an internal field name.
        ([{"name": "two"}, {"name": "three", "budget": "abc"}], "Row 3, Cost: Enter an amount."),
        ([{"name": "two", "start_date": "soon"}], "Row 2, Start:"),
        (["nope"], "Row 2 is not readable."),
    ],
)
def test_one_bad_cell_stores_nothing_and_says_where_it_is(client, editor, workspace, plan, creates, message):
    first = AdPlanRow.objects.create(plan=plan, name="old")
    url = _url("plan_rows_paste", workspace, plan_id=plan.id)

    response = _send(
        client, "post", url, {"updates": [{"id": str(first.id), "change": {"name": "one"}}], "creates": creates}
    )

    assert response.status_code == 400 and message in " ".join(response.json()["errors"].values())
    # Not even the valid first row was stored.
    assert list(AdPlanRow.objects.values_list("name", flat=True)) == ["old"]


@pytest.mark.django_db
def test_paste_refuses_lines_it_cannot_find_or_does_not_own(client, editor, workspace, plan):
    other_plan = AdPlan.objects.create(workspace=workspace, name="Other", currency="CHF")
    foreign = AdPlanRow.objects.create(plan=other_plan, name="theirs")
    url = _url("plan_rows_paste", workspace, plan_id=plan.id)

    for updates in (
        [{"id": str(foreign.id), "change": {"name": "x"}}],
        [{"id": "junk", "change": {}}],
        [{"change": {}}],
    ):
        response = _send(client, "post", url, {"updates": updates, "creates": []})
        assert response.status_code == 400 and "Row 1" in " ".join(response.json()["errors"].values())
    assert _send(client, "post", url, {"updates": [], "creates": []}).status_code == 400
    assert _send(client, "post", url, {"updates": "x"}).status_code == 400
    foreign.refresh_from_db()
    assert foreign.name == "theirs"


@pytest.mark.django_db
def test_a_section_is_renamed_for_its_lines_only_by_someone_who_may_edit(client, organization, workspace, plan):
    row = AdPlanRow.objects.create(plan=plan, section="Zielgruppen Kampagne")
    other_plan = AdPlan.objects.create(workspace=workspace, name="Other", currency="CHF")
    foreign = AdPlanRow.objects.create(plan=other_plan, section="Theirs")
    url = _url("plan_rows_section", workspace, plan_id=plan.id)

    _login(client, organization, workspace, "viewer", email="viewer2@example.com")
    assert _send(client, "post", url, {"rows": [str(row.id)], "section": "X"}).status_code == 403

    _login(client, organization, workspace, "editor", email="editor2@example.com")
    renamed = _send(client, "post", url, {"rows": [str(row.id)], "section": "Zielgruppen-Kampagne"})
    assert renamed.status_code == 200 and renamed.json()["rows"][0]["section"] == "Zielgruppen-Kampagne"
    assert _send(client, "post", url, {"rows": [str(foreign.id)], "section": "X"}).status_code == 400
    assert _send(client, "post", url, {"rows": "x"}).status_code == 400
    foreign.refresh_from_db()
    assert foreign.section == "Theirs"


@pytest.mark.django_db
def test_the_push_preview_is_for_planners_and_creating_needs_the_right_to_push(
    client, organization, workspace, plan, account
):
    row = AdPlanRow.objects.create(plan=plan, name="fb-ig_awareness_dfi", ad_account=account)
    url = _url("plan_row_push", workspace, plan_id=plan.id, row_id=row.id)

    _login(client, organization, workspace, "viewer", email="v@example.com")
    assert client.get(url).status_code == 403

    _login(client, organization, workspace, "editor")
    preview = client.get(url).json()
    assert preview["canPush"] is False and any("not switched on" in text for text in preview["preview"]["blockers"])
    assert _send(client, "post", url, {"action": "push"}).status_code == 403

    _login(client, organization, workspace, "manager", email="m@example.com")
    assert client.get(url).json()["canPush"] is True
    # Still blocked by what the line lacks: nothing is sent, and it says why.
    refused = _send(client, "post", url, {"action": "push"})
    assert refused.status_code == 400 and "not switched on" in refused.json()["errors"]["push"]
    row.refresh_from_db()
    assert row.platform_campaign_id == ""


@pytest.mark.django_db
def test_a_plans_special_ad_categories_are_set_in_its_settings(client, editor, workspace, plan):
    url = _url("plan_update", workspace, plan_id=plan.id)

    client.post(
        url, {"name": plan.name, "currency": "CHF", "special_ad_categories": ["ISSUES_ELECTIONS_POLITICS", "HOUSING"]}
    )
    plan.refresh_from_db()
    assert plan.special_ad_categories == ["ISSUES_ELECTIONS_POLITICS", "HOUSING"]

    bad = client.post(url, {"name": plan.name, "currency": "CHF", "special_ad_categories": ["WHATEVER"]})
    plan.refresh_from_db()
    assert bad.status_code in (200, 400) and plan.special_ad_categories == ["ISSUES_ELECTIONS_POLITICS", "HOUSING"]


@pytest.mark.django_db
def test_a_plans_pages_are_set_in_its_settings_one_for_all_and_one_per_language(client, editor, workspace, plan):
    url = _url("plan_update", workspace, plan_id=plan.id)

    client.post(
        url,
        {"name": plan.name, "currency": "CHF", "page": "111", "instagram": "900", "page_fr": "222", "page_it": ""},
    )
    plan.refresh_from_db()
    assert plan.pages == {"": "111", "fr": "222"} and plan.instagram_accounts == {"": "900"}

    page = client.get(_url("plan_detail", workspace, plan_id=plan.id))
    assert (page.context["form"]["page"].value(), page.context["form"]["page_fr"].value()) == ("111", "222")

    client.post(url, {"name": plan.name, "currency": "CHF", "page": "not a number"})
    plan.refresh_from_db()
    assert plan.pages == {"": "111", "fr": "222"}  # refused, nothing changed
