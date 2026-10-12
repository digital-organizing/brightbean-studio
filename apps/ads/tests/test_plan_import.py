"""Importing a spreadsheet media plan: what is read, and what is stored."""

import datetime as dt
import io
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from apps.accounts.models import User
from apps.ads import plan_import
from apps.ads.models import AdPlan
from apps.members.models import OrgMembership, WorkspaceMembership

HEADER = [
    "Name",
    "KPI",
    "Publisher",
    "Position",
    "Targeting",
    "Format",
    "Sujets",
    "Startdatum",
    "Enddatum",
    "Volumen",
    "CPM",
    "Kosten",
]


def _line(name, publisher, start, end, cpm, cost, **extra):
    volume = cost / cpm * 1000 if cpm and cost else None
    return [
        name,
        extra.get("kpi", "CPM"),
        publisher,
        "RoS",
        extra.get("targeting", "Broad"),
        "Feed Ads",
        "Keyvisual",
        start,
        end,
        volume,
        cpm,
        cost,
    ]


def _plan_sheet(ws, *, budget=30000, total=30000):
    """A sheet shaped like the agency's plans: meta block, phases, sections, tables, totals."""
    rows = [
        ["Kunde:", "Musterverein"],
        ["Kampagne:", "Musterkampagne"],
        ["Laufzeit:", "11.08. - 28.09.2025"],
        ["Budget:", budget],
        ["Ziel:", "Abstimmung gewinnen"],
        [],
        ["Phase 1"],
        [],
        ["Keyvisual"],
        HEADER,
        _line("goldbach_awareness", "Goldbach", dt.datetime(2025, 8, 11), dt.datetime(2025, 9, 28), 30, 10000),
        # An unlabelled remark beside the table, and a reporting block after a gap.
        [
            *_line(
                "fb-ig_awareness", "Facebook/Instagram", dt.datetime(2025, 8, 11), dt.datetime(2025, 9, 7), 15, 10000
            ),
            "d: 7000, f: 3000",
        ],
        [],
        ["Zielgruppen-Kampagne"],
        [*HEADER, None, "Kosten", "Impressions", "CPM"],
        [
            *_line(
                "fb-ig_alte",
                "Facebook/Instagram",
                dt.datetime(2025, 8, 11),
                dt.datetime(2025, 9, 7),
                15,
                5000,
                targeting="Alter: 55+\nDE: 70%",
            ),
            None,
            4999.5,
            400000,
            12.5,
        ],
        [],
        ["Phase 2"],
        [],
        ["Keyvisual"],
        HEADER,
        _line("youtube_awareness", "Youtube", dt.datetime(2025, 9, 1), dt.datetime(2025, 9, 27), 15, 5000),
        # A leftover template row: no name, no cost, old dates.
        [
            None,
            "CPA",
            "Google",
            "RoS",
            "Keyword",
            "Search Ads",
            "TBD",
            dt.datetime(2022, 8, 22),
            dt.datetime(2022, 9, 25),
            0,
            1.0,
            None,
        ],
        [],
        [None] * 10 + ["Total:", total],
        [None] * 10 + ["MwSt:", 0.081],
        [None] * 10 + ["inkl. MwSt:", total * 1.081],
        [],
        [None] * 11 + [1234.5],  # a stray figure under the totals
    ]
    for row in rows:
        ws.append(row)


def _workbook(*titles, **kwargs) -> io.BytesIO:
    wb = Workbook()
    wb.remove(wb.active)
    for title in titles:
        _plan_sheet(wb.create_sheet(title), **kwargs)
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer


def test_a_sheet_is_read_into_meta_phases_sections_and_lines():
    (sheet,) = plan_import.parse_workbook(_workbook("Mediaplan"))

    assert (sheet.name, sheet.goal, sheet.client) == ("Musterkampagne", "Abstimmung gewinnen", "Musterverein")
    assert (sheet.budget, sheet.vat_rate) == ("30000.00", "8.10")
    # "11.08. - 28.09.2025": the first date borrows the year of the second.
    assert (sheet.start_date, sheet.end_date) == ("2025-08-11", "2025-09-28")
    assert sheet.phases == ["Phase 1", "Phase 2"]
    assert [(line.phase, line.section, line.fields.get("name", "")) for line in sheet.lines] == [
        ("Phase 1", "Keyvisual", "goldbach_awareness"),
        ("Phase 1", "Keyvisual", "fb-ig_awareness"),
        ("Phase 1", "Zielgruppen-Kampagne", "fb-ig_alte"),
        ("Phase 2", "Keyvisual", "youtube_awareness"),
        ("Phase 2", "Keyvisual", ""),
    ]
    first = sheet.lines[0].fields
    assert (first["publisher"], first["kpi"], first["creative"], first["planned_cpm"], first["budget"]) == (
        "Goldbach",
        "CPM",
        "Keyvisual",
        "30.00",
        "10000.00",
    )
    assert (first["start_date"], first["end_date"]) == ("2025-08-11", "2025-09-28")


def test_the_lines_add_up_to_the_sheets_own_total():
    (sheet,) = plan_import.parse_workbook(_workbook("Mediaplan"))
    assert (sheet.lines_total, sheet.sheet_total, sheet.totals_match) == ("30000.00", "30000.00", True)

    (off,) = plan_import.parse_workbook(_workbook("Mediaplan", total=31000))
    assert off.totals_match is False


def test_remarks_become_notes_and_the_reporting_block_is_left_out():
    (sheet,) = plan_import.parse_workbook(_workbook("Mediaplan"))
    remark, reported = sheet.lines[1].fields, sheet.lines[2].fields

    assert remark["notes"] == "d: 7000, f: 3000"
    # The reporting block's "Kosten" (4999.5) must not replace the planned cost.
    assert reported["budget"] == "5000.00" and "notes" not in reported
    assert reported["targeting"] == "Alter: 55+\nDE: 70%"


def test_an_extra_language_column_and_a_non_cpm_price_are_kept_readable():
    wb = Workbook()
    ws = wb.active
    ws.append(["Phase 1"])
    ws.append(["Consideration"])
    ws.append(
        ["Name", "KPI", "Publisher", "Targeting", "Sprache", "Startdatum", "Enddatum", "Volumen", "CPC", "Kosten"]
    )
    ws.append(["google_clicks", "CPC", "Google", "Age: 45+", "DE/FR", "11.12.2023", "07.01.2024", 5000, 1.5, 7500])
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    (sheet,) = plan_import.parse_workbook(buffer)
    fields = sheet.lines[0].fields

    # The "Sprache" column fills the grid's language column instead of the targeting.
    assert (fields["targeting"], fields["languages"]) == ("Age: 45+", "DE / FR")
    # A click price in the CPM column would make the derived volume nonsense.
    assert "planned_cpm" not in fields and fields["notes"] == "CPC: 1.5"
    assert (fields["start_date"], fields["budget"]) == ("2023-12-11", "7500.00")
    assert (sheet.start_date, sheet.end_date) == ("2023-12-11", "2024-01-07")  # from the lines; no Laufzeit


def test_headings_that_only_stand_over_tables_are_phases_and_header_remarks_are_kept(workspace):
    wb = Workbook()
    ws = wb.active
    header = [
        "Name",
        "KPI",
        "Publisher",
        "Targeting",
        "Format",
        "Sprachen",
        "Sujets",
        "Startdatum",
        "Enddatum",
        "Kosten",
    ]
    for row in [
        ["Kampagne:", "Sammelphase"],
        ["Budget:", 40000, "inkl. Mwst", "Übertrag Fr. 10'000"],
        [None, None, None, "Kantonstargeting:"],
        [None, None, None, " BL, SO, LU"],
        ["Testphase"],
        header,
        [
            "fb-ig_leadads",
            "CPA",
            "Meta",
            "Kantonstargeting",
            "Lead Ads",
            "DE/FR/IT",
            "Keyvisual",
            "03.06.2025",
            "03.08.2025",
            15000,
        ],
        ["Welle 2"],
        header,
        ["fb-ig_leadads_2", "CPA", "Meta", "Open", "Lead Ads", "DE/FR", "Keyvisual", "06.10.2025", "30.11.2025", 10000],
    ]:
        ws.append(row)
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    (sheet,) = plan_import.parse_workbook(buffer)

    # With no heading above them, the tables' own headings are the phases.
    assert sheet.phases == ["Testphase", "Welle 2"]
    assert [(line.phase, line.section, line.fields["languages"]) for line in sheet.lines] == [
        ("Testphase", "", "DE / FR / IT"),
        ("Welle 2", "", "DE / FR"),
    ]
    # "inkl. Mwst" beside the budget is a remark, not the sheet's totals row.
    assert sheet.budget == "40000.00"
    assert sheet.notes == "Budget: inkl. Mwst; Übertrag Fr. 10'000\nKantonstargeting: BL, SO, LU"
    plan = plan_import.create_plan(workspace, sheet, currency="CHF")
    assert plan.notes == sheet.notes and plan.phases.count() == 2


def test_several_sheets_are_variants_named_after_their_sheet():
    one, two = plan_import.parse_workbook(_workbook("Mediaplan", "Update 30k"))
    assert (one.name, two.name) == ("Musterkampagne – Mediaplan", "Musterkampagne – Update 30k")


@pytest.mark.parametrize(
    "content",
    [b"not a spreadsheet", b"PK\x03\x04 truncated zip"],
)
def test_files_that_are_not_plans_are_refused_with_a_message(content):
    with pytest.raises(plan_import.PlanImportError):
        plan_import.parse_workbook(io.BytesIO(content))


def test_a_workbook_without_a_plan_table_is_refused():
    wb = Workbook()
    wb.active.append(["Just", "some", "numbers", 1, 2, 3])
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    with pytest.raises(plan_import.PlanImportError, match="No media plan found"):
        plan_import.parse_workbook(buffer)


def test_a_parsed_sheet_survives_the_trip_through_the_session():
    (sheet,) = plan_import.parse_workbook(_workbook("Mediaplan"))
    again = plan_import.ParsedSheet.from_dict(sheet.to_dict())
    assert again == sheet and again.totals_match is True


@pytest.mark.django_db
def test_create_plan_stores_the_sheet_faithfully(workspace, user):
    (sheet,) = plan_import.parse_workbook(_workbook("Mediaplan"))

    plan = plan_import.create_plan(workspace, sheet, currency="CHF", user=user)

    assert (plan.name, plan.goal, plan.currency, plan.total_budget, plan.vat_rate, plan.created_by) == (
        "Musterkampagne",
        "Abstimmung gewinnen",
        "CHF",
        Decimal("30000.00"),
        Decimal("8.10"),
        user,
    )
    assert (plan.start_date, plan.end_date) == (dt.date(2025, 8, 11), dt.date(2025, 9, 28))
    first, second = plan.phases.all()
    assert (first.name, first.start_date, first.end_date) == ("Phase 1", dt.date(2025, 8, 11), dt.date(2025, 9, 28))
    # The cost-less template row with 2022 dates must not stretch the phase.
    assert (second.name, second.start_date, second.end_date) == ("Phase 2", dt.date(2025, 9, 1), dt.date(2025, 9, 27))

    rows = list(plan.rows.all())
    assert sum(row.budget or 0 for row in rows) == Decimal("30000.00")
    assert [(row.phase.name, row.section, row.name, row.publisher) for row in rows[:3]] == [
        ("Phase 1", "Keyvisual", "goldbach_awareness", "Goldbach"),
        ("Phase 1", "Keyvisual", "fb-ig_awareness", "Facebook/Instagram"),
        ("Phase 1", "Zielgruppen-Kampagne", "fb-ig_alte", "Facebook/Instagram"),
    ]
    assert rows[0].settings == {
        "kpi": "CPM",
        "position": "RoS",
        "targeting": "Broad",
        "format": "Feed Ads",
        "creative": "Keyvisual",
    }
    template = rows[-1]
    assert (template.name, template.budget, template.start_date) == ("", None, dt.date(2022, 8, 22))


@pytest.mark.django_db
def test_a_cell_the_grid_would_refuse_is_kept_in_the_notes_not_lost(workspace):
    sheet = plan_import.ParsedSheet(
        title="x",
        name="Odd",
        phases=["P"],
        lines=[
            plan_import.ParsedLine(
                phase="P",
                fields={"name": "kept", "start_date": "2025-09-10", "end_date": "2025-09-01", "budget": "100.00"},
            )
        ],
    )

    row = plan_import.create_plan(workspace, sheet, currency="CHF").rows.get()

    assert (row.name, row.budget, row.start_date, row.end_date) == (
        "kept",
        Decimal("100.00"),
        dt.date(2025, 9, 10),
        None,
    )
    assert "end_date: 2025-09-01" in row.notes


# ---------------------------------------------------------------------------
# The two-step import page
# ---------------------------------------------------------------------------


def _login(client, organization, workspace, role):
    user = User.objects.create_user(email=f"{role}@example.com", password="x", name="M", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.MEMBER)
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=role)
    client.force_login(user)
    return user


def _upload(buffer, name="plan.xlsx"):
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="application/vnd.ms-excel")


@pytest.mark.django_db
def test_upload_previews_without_storing_then_confirm_creates_the_chosen_sheets(
    client, organization, workspace, account
):
    user = _login(client, organization, workspace, "editor")
    url = reverse("ads:plan_import", kwargs={"workspace_id": workspace.id})

    preview = client.post(url, {"file": _upload(_workbook("Mediaplan", "Update 30k"))})

    assert preview.status_code == 200 and not AdPlan.objects.exists()
    assert [entry["sheet"].name for entry in preview.context["sheets"]] == [
        "Musterkampagne – Mediaplan",
        "Musterkampagne – Update 30k",
    ]
    assert preview.context["currency"] == "CHF"  # from the workspace's ad account
    assert "Matches the sheet" in preview.content.decode()
    assert [entry["checked"] for entry in preview.context["sheets"]] == [True, True]
    # Coming back to the page shows the same preview rather than losing the upload.
    assert len(client.get(url).context["sheets"]) == 2

    nothing_chosen = client.post(url, {"action": "confirm", "currency": "CHF"})
    bad_currency = client.post(url, {"action": "confirm", "currency": "francs", "sheet": ["1"]})
    assert nothing_chosen.status_code == 400 and bad_currency.status_code == 400 and not AdPlan.objects.exists()
    assert [entry["checked"] for entry in bad_currency.context["sheets"]] == [False, True]

    done = client.post(url, {"action": "confirm", "currency": "chf", "sheet": ["1"]})

    plan = AdPlan.objects.get()
    assert (plan.name, plan.currency, plan.created_by, plan.workspace) == (
        "Musterkampagne – Update 30k",
        "CHF",
        user,
        workspace,
    )
    assert done.url == reverse("ads:plan_detail", kwargs={"workspace_id": workspace.id, "plan_id": plan.id})
    # The pending upload is gone: confirming again must not import a second copy.
    client.post(url, {"action": "confirm", "currency": "CHF", "sheet": ["0"]})
    assert AdPlan.objects.count() == 1


@pytest.mark.django_db
def test_importing_several_sheets_lands_on_the_plan_list(client, organization, workspace):
    _login(client, organization, workspace, "editor")
    url = reverse("ads:plan_import", kwargs={"workspace_id": workspace.id})
    client.post(url, {"file": _upload(_workbook("A", "B"))})

    done = client.post(url, {"action": "confirm", "currency": "CHF", "sheet": ["0", "1"]})

    assert done.url == reverse("ads:plan_list", kwargs={"workspace_id": workspace.id})
    assert AdPlan.objects.count() == 2


@pytest.mark.django_db
def test_bad_uploads_explain_themselves(client, organization, workspace):
    _login(client, organization, workspace, "editor")
    url = reverse("ads:plan_import", kwargs={"workspace_id": workspace.id})

    not_excel = client.post(url, {"file": SimpleUploadedFile("plan.xlsx", b"hello")})
    missing = client.post(url, {})

    assert not_excel.status_code == 400 and "not an Excel file" in not_excel.content.decode()
    assert missing.status_code == 400 and "Choose an Excel file" in missing.content.decode()


@pytest.mark.django_db
def test_import_needs_the_right_to_edit_plans_and_stays_in_its_workspace(client, organization, workspace):
    from apps.workspaces.models import Workspace

    url = reverse("ads:plan_import", kwargs={"workspace_id": workspace.id})
    _login(client, organization, workspace, "viewer")
    assert client.get(url).status_code == 403
    assert client.post(url, {"file": _upload(_workbook("A"))}).status_code == 403

    # A preview waiting in the session belongs to the workspace it was uploaded in.
    other = Workspace.objects.create(organization=organization, name="Other")
    editor = _login(client, organization, workspace, "editor")
    WorkspaceMembership.objects.create(user=editor, workspace=other, workspace_role="editor")
    client.post(url, {"file": _upload(_workbook("A"))})
    other_url = reverse("ads:plan_import", kwargs={"workspace_id": other.id})

    assert client.get(other_url).context["sheets"] is None
    client.post(other_url, {"action": "confirm", "currency": "CHF", "sheet": ["0"]})
    assert not AdPlan.objects.exists()


@pytest.mark.django_db
def test_a_sheet_whose_lines_do_not_add_up_is_not_ticked_for_import(client, organization, workspace):
    """Importing a sheet the importer misread should be a decision, not the default."""
    _login(client, organization, workspace, "editor")
    url = reverse("ads:plan_import", kwargs={"workspace_id": workspace.id})

    preview = client.post(url, {"file": _upload(_workbook("Mediaplan", total=31000))})

    (entry,) = preview.context["sheets"]
    assert entry["sheet"].totals_match is False and entry["checked"] is False
    assert "Differs from the sheet" in preview.content.decode()
