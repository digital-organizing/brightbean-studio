"""Media plans: what a grid edit may do to a line, and planned versus actual."""

import uuid as uuid_mod
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError

from apps.ads import plans
from apps.ads.models import (
    AdAccount,
    AdCampaign,
    AdCreative,
    AdCreativeAsset,
    AdCreativeVersion,
    AdPlan,
    AdPlanPhase,
    AdPlanRow,
    AdPlanRowCreative,
    SpendSnapshot,
)
from apps.media_library.models import MediaAsset
from apps.workspaces.models import Workspace


@pytest.fixture
def plan(workspace):
    return AdPlan.objects.create(
        workspace=workspace, name="Autumn", currency="CHF", start_date=date(2026, 9, 1), end_date=date(2026, 9, 28)
    )


@pytest.fixture
def phase(plan):
    return AdPlanPhase.objects.create(plan=plan, name="Phase 1", position=0)


def _spend(account, spend, *, campaign="c1", adset="a1", impressions=1000, link_clicks=10, day=date(2026, 9, 2)):
    return SpendSnapshot.objects.create(
        ad_account=account,
        date=day,
        platform_campaign_id=campaign,
        campaign_name="Autumn campaign",
        platform_adset_id=adset,
        adset_name=f"Ad set {adset}",
        spend=Decimal(spend),
        impressions=impressions,
        link_clicks=link_clicks,
    )


def _errors(row, data) -> dict:
    with pytest.raises(plans.RowError) as excinfo:
        plans.apply_row_changes(row, data)
    return excinfo.value.errors


@pytest.mark.django_db
def test_a_line_takes_plain_and_descriptive_cells(plan):
    row = plans.create_row(
        plan,
        {
            "name": " fb-ig_awareness ",
            "publisher": "Facebook/Instagram",
            "kpi": "CPM",
            "targeting": "Alter: 55+\nDE: 70%",
            "planned_cpm": "15",
            "budget": "10000",
        },
    )

    row.refresh_from_db()
    assert (row.name, row.publisher, row.planned_cpm, row.budget) == (
        "fb-ig_awareness",
        "Facebook/Instagram",
        Decimal("15.00"),
        Decimal("10000.00"),
    )
    assert row.settings == {"kpi": "CPM", "targeting": "Alter: 55+\nDE: 70%"}
    data = plans.serialize_one(row)
    assert (data["kpi"], data["position"], data["budget"], round(data["volume"])) == ("CPM", "", 10000.0, 666667)
    assert (data["actual"], data["link"]) == (None, "")


@pytest.mark.django_db
def test_clearing_a_descriptive_cell_removes_it_from_settings(plan):
    row = plans.create_row(plan, {"kpi": "CPM", "format": "Feed Ads"})
    plans.apply_row_changes(row, {"kpi": ""})
    assert row.settings == {"format": "Feed Ads"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("raw", "expected"),
    [("2026-08-11", date(2026, 8, 11)), ("11.08.2026", date(2026, 8, 11)), ("2026-08-11 00:00:00", date(2026, 8, 11))],
)
def test_dates_are_read_as_the_grid_and_a_spreadsheet_write_them(plan, raw, expected):
    row = plans.create_row(plan, {"start_date": raw, "end_date": ""})
    assert (row.start_date, row.end_date) == (expected, None)


@pytest.mark.django_db
@pytest.mark.parametrize(("raw", "expected"), [("10'000.00", "10000.00"), ("1,500.5", "1500.50"), (2500, "2500.00")])
def test_amounts_tolerate_spreadsheet_formatting(plan, raw, expected):
    assert plans.create_row(plan, {"budget": raw}).budget == Decimal(expected)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("data", "bad_field"),
    [
        ({"budget": "-5"}, "budget"),
        ({"budget": "lots"}, "budget"),
        ({"planned_cpm": "NaN"}, "planned_cpm"),
        ({"start_date": "soon"}, "start_date"),
        ({"end_date": "2026-08-01"}, "end_date"),  # before the inherited start
        ({"phase": "not-a-phase"}, "phase"),
        ({"ad_account": "not-an-account"}, "ad_account"),
        ({"actual": "5"}, "actual"),
        ({"plan": "x"}, "plan"),
        ({"volume": "1000"}, "volume"),  # no CPM to price it with
    ],
)
def test_bad_edits_are_refused_and_name_their_field(plan, data, bad_field):
    row = plans.create_row(plan)
    assert list(_errors(row, data)) == [bad_field]


@pytest.mark.django_db
def test_volume_sets_the_cost_from_the_cpm_unless_a_cost_comes_with_it(plan):
    row = plans.create_row(plan, {"planned_cpm": "15"})

    plans.apply_row_changes(row, {"volume": "500'000"})
    assert row.budget == Decimal("7500.00")

    # A pasted line carries both; the agreed cost wins over the arithmetic.
    plans.apply_row_changes(row, {"volume": "666667", "budget": "9'999.00"})
    assert row.budget == Decimal("9999.00")


@pytest.mark.django_db
def test_ids_from_another_workspace_or_plan_are_unknown(plan, phase, connection, organization):
    other_workspace = Workspace.objects.create(organization=organization, name="Other")
    foreign_account = AdAccount.objects.create(
        connection=connection, workspace=other_workspace, platform_account_id="9"
    )
    other_plan = AdPlan.objects.create(workspace=plan.workspace, name="Other", currency="CHF")
    foreign_phase = AdPlanPhase.objects.create(plan=other_plan, name="Elsewhere")
    row = plans.create_row(plan)

    assert list(_errors(row, {"ad_account": str(foreign_account.id)})) == ["ad_account"]
    assert list(_errors(row, {"phase": str(foreign_phase.id)})) == ["phase"]


@pytest.mark.django_db
def test_a_new_line_inherits_phase_dates_and_the_section_above(plan, phase):
    later = AdPlanPhase.objects.create(
        plan=plan, name="Phase 2", position=1, start_date=date(2026, 9, 15), end_date=date(2026, 9, 28)
    )
    first = plans.create_row(plan, {"phase": str(phase.id), "section": "Keyvisual"})
    second = plans.create_row(plan, {"phase": str(phase.id)})
    in_later = plans.create_row(plan)  # no phase named: the plan's last

    assert (first.start_date, first.end_date) == (plan.start_date, plan.end_date)  # phase has no dates
    assert (second.phase, second.section) == (phase, "Keyvisual")
    assert (in_later.phase, in_later.section) == (later, "")
    assert (in_later.start_date, in_later.end_date) == (date(2026, 9, 15), date(2026, 9, 28))
    assert [first.position, second.position, in_later.position] == [0, 1, 2]


@pytest.mark.django_db
def test_lines_are_listed_by_phase_order_with_unphased_lines_last(plan, phase):
    second_phase = AdPlanPhase.objects.create(plan=plan, name="Phase 2", position=1)
    b = plans.create_row(plan, {"phase": str(second_phase.id), "name": "b"})
    loose = plans.create_row(plan, {"phase": "", "name": "loose"})
    a = plans.create_row(plan, {"phase": str(phase.id), "name": "a"})

    assert [r["name"] for r in plans.serialize_rows(plan)] == ["a", "b", "loose"]

    plans.reorder_phases(plan, [str(second_phase.id), str(phase.id)])
    assert [r["name"] for r in plans.serialize_rows(plan)] == ["b", "a", "loose"]

    plans.reorder_rows(plan, [str(loose.id), str(a.id), str(b.id)])
    assert [r.name for r in plan.rows.all()] == ["loose", "a", "b"]
    with pytest.raises(plans.RowError):
        plans.reorder_rows(plan, [str(a.id)])


@pytest.mark.django_db
def test_phase_edits_are_validated(plan, phase):
    plans.apply_phase_changes(phase, {"name": "Persuasion", "start_date": "01.09.2026", "end_date": "2026-09-14"})
    assert (phase.name, phase.start_date, phase.end_date) == ("Persuasion", date(2026, 9, 1), date(2026, 9, 14))
    phase.save()

    for data, field in [
        ({"name": " "}, "name"),
        ({"end_date": "2026-08-01"}, "end_date"),
        ({"position": 3}, "position"),
    ]:
        phase.refresh_from_db()  # a refused edit leaves the object dirty; it must not be saved
        with pytest.raises(plans.RowError) as excinfo:
            plans.apply_phase_changes(phase, data)
        assert list(excinfo.value.errors) == [field]


@pytest.mark.django_db
def test_deleting_a_phase_keeps_its_lines(plan, phase):
    row = plans.create_row(plan, {"phase": str(phase.id), "budget": "100"})
    phase.delete()
    row.refresh_from_db()
    assert (row.phase, row.budget) == (None, Decimal("100.00"))


@pytest.mark.django_db
def test_linking_adopts_names_and_dates_and_reads_actual_delivery(plan, account):
    AdCampaign.objects.create(
        ad_account=account,
        platform_campaign_id="c1",
        name="Autumn campaign",
        start_time=datetime(2026, 9, 3, tzinfo=UTC),
        stop_time=datetime(2026, 9, 20, tzinfo=UTC),
        last_seen_at=datetime(2026, 9, 3, tzinfo=UTC),
    )
    _spend(account, "40", adset="a1", impressions=4000, link_clicks=40)
    _spend(account, "60", adset="a2", impressions=6000, link_clicks=20)
    plan.start_date = plan.end_date = None
    plan.save()

    adset_row = plans.create_row(plan, {"ad_account": str(account.id), "link": "c1/a1", "budget": "100"})
    campaign_row = plans.create_row(plan, {"ad_account": str(account.id), "link": "c1", "name": "Mine"})

    assert (adset_row.name, adset_row.start_date, adset_row.end_date) == (
        "Ad set a1",
        date(2026, 9, 3),
        date(2026, 9, 20),
    )
    assert campaign_row.name == "Mine"  # a filled cell is not overwritten
    adset_data, campaign_data = plans.serialize_rows(plan)
    assert (adset_data["link"], adset_data["actual"], adset_data["actual_impressions"]) == ("c1/a1", 40.0, 4000)
    assert (campaign_data["actual"], campaign_data["actual_impressions"], campaign_data["actual_link_clicks"]) == (
        100.0,
        10000,
        60,
    )


@pytest.mark.django_db
def test_link_rules(plan, account, connection):
    _spend(account, "40")
    row = plans.create_row(plan)

    assert list(_errors(row, {"link": "c1"})) == ["link"]  # no ad account yet
    plans.apply_row_changes(row, {"ad_account": str(account.id), "link": "c1/a1"})
    assert list(_errors(row, {"link": "unknown"})) == ["link"]
    assert list(_errors(row, {"link": "c1/unknown"})) == ["link"]

    # Switching the ad account drops a link that belonged to the old one.
    other = AdAccount.objects.create(connection=connection, workspace=plan.workspace, platform_account_id="222")
    plans.apply_row_changes(row, {"ad_account": str(other.id)})
    assert (row.platform_campaign_id, row.platform_adset_id) == ("", "")

    plans.apply_row_changes(row, {"ad_account": str(account.id), "link": "c1"})
    plans.apply_row_changes(row, {"link": ""})
    assert row.platform_campaign_id == ""


@pytest.mark.django_db
def test_a_linked_line_without_delivery_is_zero_and_an_unlinked_one_is_unknown(plan, account):
    AdCampaign.objects.create(
        ad_account=account, platform_campaign_id="c9", name="Quiet", last_seen_at=datetime(2026, 9, 3, tzinfo=UTC)
    )
    linked = plans.create_row(plan, {"ad_account": str(account.id), "link": "c9"})
    unlinked = plans.create_row(plan)

    assert plans.serialize_one(linked)["actual"] == 0.0
    assert plans.serialize_one(unlinked)["actual"] is None


@pytest.mark.django_db
def test_link_options_list_campaigns_with_their_ad_sets(plan, account):
    AdCampaign.objects.create(
        ad_account=account, platform_campaign_id="c1", name="Autumn", last_seen_at=datetime(2026, 9, 3, tzinfo=UTC)
    )
    _spend(account, "1", adset="a1")
    _spend(account, "1", campaign="gone", adset="g1")  # campaign no longer listed by the platform

    options = plans.link_options(plan.workspace_id)[str(account.id)]

    assert [o["value"] for o in options] == ["c1", "c1/a1", "gone", "gone/g1"]
    assert options[0]["label"] == "Autumn (whole campaign)"
    assert options[1]["label"] == "Autumn › Ad set a1"


@pytest.mark.django_db
def test_duplicating_a_plan_copies_phases_and_lines_independently(plan, phase, user):
    plans.create_row(plan, {"phase": str(phase.id), "name": "a", "budget": "100"})
    plans.create_row(plan, {"phase": "", "name": "loose"})

    copy = plans.duplicate_plan(plan, user)

    assert (copy.name, copy.currency, copy.created_by) == ("Autumn (copy)", "CHF", user)
    copied_phase = copy.phases.get()
    assert copied_phase.id != phase.id and copied_phase.name == "Phase 1"
    assert [(r.name, r.phase_id) for r in copy.rows.all()] == [("a", copied_phase.id), ("loose", None)]
    assert plan.rows.count() == 2 and AdPlanRow.objects.count() == 4


@pytest.mark.django_db
def test_plan_summaries_add_up_planned_and_actual(plan, account):
    _spend(account, "40")
    plans.create_row(plan, {"budget": "100", "ad_account": str(account.id), "link": "c1"})
    plans.create_row(plan, {"budget": "50"})
    archived = AdPlan.objects.create(workspace=plan.workspace, name="Old", currency="CHF", is_archived=True)

    (summary,) = plans.plan_summaries(plan.workspace_id)
    assert (summary["plan"], summary["row_count"], summary["planned"], summary["actual"], summary["has_actual"]) == (
        plan,
        2,
        Decimal("150.00"),
        Decimal("40"),
        True,
    )
    assert {s["plan"] for s in plans.plan_summaries(plan.workspace_id, include_archived=True)} == {plan, archived}


# ---------------------------------------------------------------------------
# Spend over time
# ---------------------------------------------------------------------------


def _series(chart, name):
    return next(p for p in chart["phases"] if p["name"] == name)


@pytest.mark.django_db
def test_a_lines_cost_is_spread_evenly_over_its_flight(plan, phase):
    plans.create_row(
        plan, {"phase": str(phase.id), "budget": "1000", "start_date": "2026-09-01", "end_date": "2026-09-10"}
    )
    plans.create_row(
        plan, {"phase": str(phase.id), "budget": "600", "start_date": "2026-09-08", "end_date": "2026-09-10"}
    )

    chart = plans.spend_over_time(plan)

    assert chart["labels"][0] == "2026-09-01" and chart["labels"][-1] == "2026-09-10"
    allocated = _series(chart, "Phase 1")["allocated"]
    assert allocated == [100.0] * 7 + [300.0] * 3
    assert sum(allocated) == 1600.0  # the area under the curve is the planned money
    assert _series(chart, "Phase 1")["unallocated"] is None
    assert (chart["plan_rest"], chart["actual"], chart["undated"]) == (None, None, 0)


@pytest.mark.django_db
def test_a_phase_budget_shows_what_its_lines_do_not_use_yet(plan, phase):
    phase.budget, phase.start_date, phase.end_date = Decimal("1500"), date(2026, 9, 1), date(2026, 9, 10)
    phase.save()
    plans.create_row(
        plan, {"phase": str(phase.id), "budget": "1000", "start_date": "2026-09-01", "end_date": "2026-09-05"}
    )

    series = _series(plans.spend_over_time(plan), "Phase 1")

    assert series["allocated"] == [200.0] * 5 + [0.0] * 5
    assert series["unallocated"] == [50.0] * 10  # 500 left, over the phase's own ten days

    # Lines beyond the budget leave nothing unallocated (and nothing negative).
    plans.create_row(
        plan, {"phase": str(phase.id), "budget": "900", "start_date": "2026-09-06", "end_date": "2026-09-10"}
    )
    assert _series(plans.spend_over_time(plan), "Phase 1")["unallocated"] is None


@pytest.mark.django_db
def test_plan_budget_beyond_the_phases_is_drawn_over_the_plans_dates(plan, phase):
    plan.total_budget = Decimal("3800")  # the plan runs 28 days
    plan.save()
    phase.budget = Decimal("1000")
    phase.save()
    plans.create_row(
        plan, {"phase": str(phase.id), "budget": "400", "start_date": "2026-09-01", "end_date": "2026-09-04"}
    )

    chart = plans.spend_over_time(plan)

    # 3800 - 1000 (the phase's budget, not just its 400 of lines) = 2800 over 28 days.
    assert chart["plan_rest"] == [100.0] * 28
    assert len(chart["labels"]) == 28


@pytest.mark.django_db
def test_lines_fall_back_on_phase_then_plan_dates_and_undated_money_is_counted(workspace):
    plan = AdPlan.objects.create(workspace=workspace, name="No dates", currency="CHF")
    dated = AdPlanPhase.objects.create(plan=plan, name="Dated", start_date=date(2026, 9, 1), end_date=date(2026, 9, 2))
    loose = AdPlanPhase.objects.create(plan=plan, name="Loose", position=1)
    plans.create_row(plan, {"phase": str(dated.id), "budget": "100", "start_date": "", "end_date": ""})
    plans.create_row(plan, {"phase": str(loose.id), "budget": "100"})
    plans.create_row(plan, {"phase": str(loose.id)})  # no cost: nothing is missing from the chart

    chart = plans.spend_over_time(plan)

    assert [p["name"] for p in chart["phases"]] == ["Dated"]
    assert _series(chart, "Dated")["allocated"] == [50.0, 50.0]
    assert chart["undated"] == 1

    plan.rows.all().delete()
    assert plans.spend_over_time(plan)["labels"] == []


@pytest.mark.django_db
def test_actual_spend_is_per_day_counts_each_ad_set_once_and_widens_the_range(plan, phase, account):
    _spend(account, "40", adset="a1", day=date(2026, 9, 2))
    _spend(account, "60", adset="a2", day=date(2026, 9, 2))
    _spend(account, "25", adset="a1", day=date(2026, 9, 4))  # after the planned flight
    _spend(account, "999", campaign="other", adset="z", day=date(2026, 9, 2))  # not linked
    common = {
        "phase": str(phase.id),
        "ad_account": str(account.id),
        "start_date": "2026-09-01",
        "end_date": "2026-09-02",
    }
    plans.create_row(plan, {**common, "budget": "200", "link": "c1"})
    # A second line on one ad set of the same campaign must not count it twice.
    plans.create_row(plan, {**common, "budget": "0", "link": "c1/a1"})

    chart = plans.spend_over_time(plan)

    assert chart["labels"] == ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"]
    assert chart["actual"] == [0.0, 100.0, 0.0, 25.0]
    assert _series(chart, "Phase 1")["allocated"] == [100.0, 100.0, 0.0, 0.0]


@pytest.mark.django_db
def test_lines_without_a_phase_get_their_own_series(plan):
    plans.create_row(plan, {"phase": "", "budget": "280"})  # inherits the plan's 28 days

    chart = plans.spend_over_time(plan)

    assert [(p["id"], p["name"]) for p in chart["phases"]] == [("", "No phase")]
    assert chart["phases"][0]["allocated"] == [10.0] * 28


# ---------------------------------------------------------------------------
# Sections: one heading per name, however it is typed
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_section_that_differs_only_by_punctuation_or_case_joins_the_existing_one(plan, phase):
    plans.create_row(plan, {"phase": str(phase.id), "section": "Zielgruppen-Kampagne"})

    typed = plans.create_row(plan, {"phase": str(phase.id), "section": "zielgruppen kampagne"})
    other = plans.create_row(plan, {"phase": str(phase.id), "section": "Keyvisual"})

    assert typed.section == "Zielgruppen-Kampagne"
    assert other.section == "Keyvisual"  # a different name is a different section


@pytest.mark.django_db
def test_the_lines_own_phase_decides_the_spelling_before_the_rest_of_the_plan(plan, phase):
    later = AdPlanPhase.objects.create(plan=plan, name="Phase 2", position=1)
    plans.create_row(plan, {"phase": str(phase.id), "section": "Zielgruppen-Kampagne"})
    AdPlanRow.objects.create(plan=plan, phase=later, section="Zielgruppen Kampagne", position=5)

    in_later = plans.create_row(plan, {"phase": str(later.id), "section": "ZIELGRUPPEN_KAMPAGNE"})
    in_new_phase = AdPlanPhase.objects.create(plan=plan, name="Phase 3", position=2)
    elsewhere = plans.create_row(plan, {"phase": str(in_new_phase.id), "section": "zielgruppenkampagne"})

    assert in_later.section == "Zielgruppen Kampagne"
    # No such section in its own phase yet: take the plan's first spelling, so
    # the same section is not spelled a third way.
    assert elsewhere.section == "Zielgruppen-Kampagne"


@pytest.mark.django_db
def test_a_line_moved_to_another_phase_joins_that_phases_spelling_of_its_section(plan, phase):
    later = AdPlanPhase.objects.create(plan=plan, name="Phase 2", position=1)
    AdPlanRow.objects.create(plan=plan, phase=later, section="Zielgruppen Kampagne", position=5)
    stays = AdPlanRow.objects.create(plan=plan, phase=phase, section="Zielgruppen-Kampagne", position=0)
    moved = AdPlanRow.objects.create(plan=plan, phase=phase, section="Zielgruppen-Kampagne", position=1)
    alone = AdPlanRow.objects.create(plan=plan, phase=phase, section="Keyvisual", position=2)

    plans.apply_row_changes(moved, {"phase": str(later.id)})
    plans.apply_row_changes(alone, {"phase": str(later.id)})

    assert moved.section == "Zielgruppen Kampagne"
    assert alone.section == "Keyvisual"  # nothing like it in the new phase: kept
    assert stays.section == "Zielgruppen-Kampagne"


@pytest.mark.django_db
def test_an_exact_existing_spelling_is_kept_as_chosen(plan, phase):
    AdPlanRow.objects.create(plan=plan, phase=phase, section="Zielgruppen-Kampagne", position=0)
    AdPlanRow.objects.create(plan=plan, phase=phase, section="Zielgruppen Kampagne", position=1)

    row = plans.create_row(plan, {"phase": str(phase.id), "section": "Zielgruppen Kampagne"})

    assert row.section == "Zielgruppen Kampagne"


@pytest.mark.django_db
def test_an_imported_sheet_that_spells_a_section_two_ways_gets_one_spelling(workspace):
    from apps.ads import plan_import

    sheet = plan_import.ParsedSheet(
        title="x",
        name="Two spellings",
        phases=["Phase 2", "Phase 3"],
        lines=[
            plan_import.ParsedLine(phase="Phase 2", section="Zielgruppen-Kampagne", fields={"name": "a"}),
            plan_import.ParsedLine(phase="Phase 3", section="Zielgruppen Kampagne", fields={"name": "b"}),
        ],
    )

    imported = plan_import.create_plan(workspace, sheet, currency="CHF")

    assert set(imported.rows.values_list("section", flat=True)) == {"Zielgruppen-Kampagne"}


@pytest.mark.django_db
def test_renaming_a_section_sets_the_exact_name_and_can_merge_two_spellings(plan, phase):
    a = AdPlanRow.objects.create(plan=plan, phase=phase, section="Zielgruppen Kampagne", position=0)
    b = AdPlanRow.objects.create(plan=plan, phase=phase, section="Zielgruppen-Kampagne", position=1)

    # Merge: the first spelling's line takes the second's name.
    plans.set_section(plan, [str(a.id)], "Zielgruppen-Kampagne")
    # Rename to a spelling that only differs by case: taken literally, not matched back.
    plans.set_section(plan, [str(a.id), str(b.id)], "zielgruppen-kampagne")

    assert set(plan.rows.values_list("section", flat=True)) == {"zielgruppen-kampagne"}
    for ids in ([str(uuid_mod.uuid4())], ["junk"], []):
        with pytest.raises(plans.RowError):
            plans.set_section(plan, ids, "X")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "typed, stored, shown",
    [
        (
            "DE 7000 / FR 2'000.00 / IT: 1000",
            [
                {"code": "de", "amount": "7000.00"},
                {"code": "fr", "amount": "2000.00"},
                {"code": "it", "amount": "1000.00"},
            ],
            "DE 7000 / FR 2000 / IT 1000",
        ),
        # A split in percent, as the spreadsheet plans write it, becomes amounts of the line's cost.
        (
            "DE: 70% / \nFR: 20 / IT: 10",
            [
                {"code": "de", "amount": "7000.00"},
                {"code": "fr", "amount": "2000.00"},
                {"code": "it", "amount": "1000.00"},
            ],
            "DE 7000 / FR 2000 / IT 1000",
        ),
        ("de, fr", [{"code": "de", "amount": None}, {"code": "fr", "amount": None}], "DE / FR"),
        ("d/f/i", [{"code": c, "amount": None} for c in ("de", "fr", "it")], "DE / FR / IT"),
        ("DE 2499.5", [{"code": "de", "amount": "2499.50"}], "DE 2499.50"),
        # Only French is capped, as in the agency's campaigns.
        (
            "DE / FR 2000 / IT",
            [{"code": "de", "amount": None}, {"code": "fr", "amount": "2000.00"}, {"code": "it", "amount": None}],
            "DE / FR 2000 / IT",
        ),
    ],
)
def test_a_lines_languages_are_stored_with_an_amount_each_and_shown_as_text(plan, typed, stored, shown):
    row = plans.create_row(plan, {"budget": "10000", "languages": typed})

    assert row.settings["languages"] == stored
    assert plans.serialize_one(row)["languages"] == shown
    # The grid's own text reads back as the same split (undo sends it).
    plans.apply_row_changes(row, {"languages": shown})
    assert row.settings["languages"] == stored


@pytest.mark.django_db
def test_a_split_in_percent_without_a_cost_keeps_the_languages_only(plan):
    row = plans.create_row(plan, {"languages": "DE 70% / FR 30%"})

    assert row.settings["languages"] == [{"code": "de", "amount": None}, {"code": "fr", "amount": None}]
    assert plans.serialize_one(row)["language_split"] == [
        {"code": "de", "amount": None},
        {"code": "fr", "amount": None},
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("typed", ["DE 70% / FR 20%", "DE 70% / FR", "DE / DE", "Deutsch", "XX 100", "DE 70 FR 30"])
def test_a_language_split_that_does_not_add_up_or_names_no_language_is_refused(plan, typed):
    row = AdPlanRow(plan=plan)

    assert "languages" in _errors(row, {"languages": typed})


@pytest.mark.django_db
def test_clearing_the_languages_removes_the_split(plan):
    row = plans.create_row(plan, {"languages": "DE / FR"})

    plans.apply_row_changes(row, {"languages": ""})

    assert "languages" not in row.settings and plans.serialize_one(row)["languages"] == ""


@pytest.mark.parametrize(
    "targeting, name, stated, expected",
    [
        (
            "Broad\nDE: 70% / \nFR: 20 / IT: 10",
            "fb-ig_awareness_phase1_broad_feedads_dfi",
            "",
            "DE 70% / FR 20% / IT 10%",
        ),
        ("Broad", "fb-ig_awareness_phase1_broad_feedads_df", "", "DE / FR"),
        ("Age: 45+", "youtube_views", "DE/FR", "DE / FR"),
        ("DE: 70% / FR: 20", "x_d", "", "DE"),  # shares that do not add up: fall back to the name
        ("Rubrik: News", "goldbach_display", "", ""),
    ],
)
def test_an_imported_lines_languages_are_read_from_where_the_sheet_has_them(targeting, name, stated, expected):
    assert plans.guess_languages(targeting, name, stated) == expected


@pytest.mark.django_db
def test_a_duplicated_plan_uses_the_same_creatives(plan, phase):
    creative = AdCreative.objects.create(workspace=plan.workspace, name="Keyvisual")
    row = plans.create_row(plan, {"phase": str(phase.id), "name": "a"})
    AdPlanRowCreative.objects.create(row=row, creative=creative, languages=["de"])

    copy = plans.duplicate_plan(plan)

    link = AdPlanRowCreative.objects.get(row__plan=copy)
    assert (link.creative, link.languages) == (creative, ["de"])
    assert AdCreative.objects.count() == 1
    assert AdPlanRowCreative.objects.filter(row__plan=plan).count() == 1


@pytest.mark.django_db
def test_a_creative_has_one_version_per_language_and_cannot_be_deleted_while_a_line_uses_it(plan):
    creative = AdCreative.objects.create(workspace=plan.workspace, name="Keyvisual")
    AdCreativeVersion.objects.create(creative=creative, language="de")
    row = plans.create_row(plan, {"name": "a"})
    AdPlanRowCreative.objects.create(row=row, creative=creative)

    with pytest.raises(IntegrityError), transaction.atomic():
        AdCreativeVersion.objects.create(creative=creative, language="de")
    with pytest.raises(ProtectedError):
        creative.delete()
    assert AdCreativeVersion.objects.get().status == "draft"


@pytest.mark.parametrize(
    "width, height, expected",
    [
        (1080, 1080, "1:1"),
        (1080, 1350, "4:5"),
        (1080, 1920, "9:16"),
        (1920, 1080, "16:9"),
        (1200, 628, "1.91:1"),
        (1000, 700, "1000×700"),
        (0, 0, ""),
    ],
)
def test_an_assets_format_is_read_from_its_file(width, height, expected):
    asset = AdCreativeAsset(media=MediaAsset(width=width, height=height))

    assert asset.ratio == expected


@pytest.mark.django_db
def test_a_lines_objective_is_one_of_the_platforms_and_can_be_read_from_its_name(plan):
    row = plans.create_row(plan, {"objective": "leads"})
    assert row.settings["objective"] == "OUTCOME_LEADS" and plans.serialize_one(row)["objective"] == "OUTCOME_LEADS"
    assert "objective" in _errors(row, {"objective": "Go viral"})
    assert "objective" in _errors(row, {"objective": "a"})  # Awareness or App promotion
    plans.apply_row_changes(row, {"objective": "Aw"})
    assert row.settings["objective"] == "OUTCOME_AWARENESS"
    plans.apply_row_changes(row, {"objective": ""})
    assert "objective" not in row.settings

    assert plans.guess_objective("fb-ig_action-conversions_sammelphase_open_leadads_dfi") == "OUTCOME_LEADS"
    assert plans.guess_objective("fb-ig_awareness-reach_phase1_broad_feedads_dfi") == "OUTCOME_AWARENESS"
    assert plans.guess_objective("goldbach_display") == ""
