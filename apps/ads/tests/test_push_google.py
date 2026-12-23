"""Pushing a plan line to Google Ads: one paused campaign per language, with a budget per day."""

from datetime import date
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.ads import plans, push
from apps.ads.models import AdAccount, AdCampaign, AdConnection, AdPlan, AdPlanRow, AdPushLog, SpendSnapshot
from providers.exceptions import APIError

TODAY = date(2026, 10, 5)


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    """Push and sync read the date themselves; the flights in here have to stay ahead of it."""
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: TODAY)


class FakeGoogle:
    """Stands in for the Google Ads client: keeps what it is asked to create, and answers from it."""

    def __init__(self, role="STANDARD", fail_at: int | None = None):
        self.role, self.fail_at = role, fail_at
        self.calls: list[tuple] = []
        self.campaigns: dict[str, dict] = {}

    def access_role(self, token, account_id):
        return self.role

    def create_campaign(self, token, account_id, payload, *, validate_only=False):
        made = len([call for call in self.calls if call[0] == "create"])
        self.calls.append(("create", account_id, payload, validate_only))
        if self.fail_at == made:
            raise APIError("Google Ads API error 400: The budget is too low.", platform="Google Ads")
        if validate_only:
            return ""
        campaign_id = str(900 + len(self.campaigns) + 1)
        self.campaigns[campaign_id] = {
            "id": campaign_id,
            "name": payload["name"],
            "status": payload["status"],
            "channel": payload["channel"],
            "start": payload.get("start", ""),
            "end": payload["end"],
            "budget_resource": f"customers/{account_id}/campaignBudgets/{campaign_id}",
            "daily_budget_micros": payload["daily_budget_micros"],
            "shared_budget": False,
        }
        return campaign_id

    def update_campaign(self, token, account_id, campaign_id, changes, *, validate_only=False):
        self.calls.append(("update", campaign_id, changes, validate_only))
        if not validate_only:
            self.campaigns[campaign_id].update({k: v for k, v in changes.items() if k != "budget_resource"})

    def get_campaigns(self, token, account_id, campaign_ids):
        return {cid: dict(self.campaigns[cid]) for cid in campaign_ids if cid in self.campaigns}


@pytest.fixture
def google_account(organization, workspace):
    connection = AdConnection.objects.create(
        organization=organization, platform="google", subject_id="sa@p.iam.gserviceaccount.com", access_token="{}"
    )
    return AdAccount.objects.create(
        connection=connection,
        workspace=workspace,
        platform_account_id="1741",
        name="Agency",
        currency="CHF",
        timezone_name="Europe/Zurich",
        allow_push=True,
    )


@pytest.fixture
def line(workspace, google_account):
    plan = AdPlan.objects.create(workspace=workspace, name="Autumn", currency="CHF", campaign_prefix="2026_initiative")
    return plans.create_row(
        plan,
        {
            "name": "google_search_brand_dfi",
            "publisher": "Google Search",
            "objective": "Search",
            "budget": "2800",
            "start_date": "2026-10-12",
            "end_date": "2026-11-08",  # 28 days
            "languages": "DE / FR 700 / IT",
            "ad_account": str(google_account.id),
        },
    )


def _fresh(line):
    return AdPlanRow.objects.select_related("plan__workspace", "ad_account__connection").get(pk=line.pk)


@pytest.mark.django_db
def test_a_line_becomes_one_paused_campaign_per_language_with_its_share_as_a_daily_budget(line):
    built = push.build(line, TODAY)

    assert built.blockers == [] and built.platform == "google"
    assert [(c["language"], c["payload"]["name"], c["action"]) for c in built.campaigns] == [
        ("de", "2026_initiative_google_search_brand_d", "create"),
        ("fr", "2026_initiative_google_search_brand_f", "create"),
        ("it", "2026_initiative_google_search_brand_i", "create"),
    ]
    french = built.campaigns[1]["payload"]
    assert french == {
        "name": "2026_initiative_google_search_brand_f",
        "channel": "SEARCH",
        "status": "PAUSED",
        "languages": [1002],
        "locations": [2756],
        "eu_political": False,
        "start": "2026-10-12 00:00:00",
        "end": "2026-11-08 23:59:59",
        "daily_budget_micros": 25_000_000,  # 700 over 28 days
    }
    # German and Italian share what French leaves: 1050 each, 37.50 a day.
    assert [c["payload"]["daily_budget_micros"] for c in built.campaigns] == [37_500_000, 25_000_000, 37_500_000]
    preview = push.describe(built)
    assert (preview["platform"], preview["type"], preview["campaigns"][1]["daily"]) == (
        "google",
        "Search (Google)",
        25.0,
    )


@pytest.mark.django_db
def test_a_daily_budget_is_cut_to_whole_rappen_and_a_flight_under_way_counts_from_today(line):
    plans.apply_row_changes(line, {"start_date": "2026-10-01", "budget": "1000", "languages": "DE"})
    line.save()

    (campaign,) = push.build(_fresh(line), TODAY).campaigns

    # 1000 over the 35 days from today to the end is 28.5714…
    assert (campaign["payload"]["start"], campaign["payload"]["daily_budget_micros"]) == (
        "2026-10-05 00:00:00",
        28_570_000,
    )


@pytest.mark.django_db
def test_what_is_missing_is_named_and_nothing_is_sent(line, google_account):
    google_account.allow_push = False
    google_account.save()
    plans.apply_row_changes(line, {"objective": "Awareness", "languages": "DE 2000 / FR 800 / IT"})
    line.save()
    fake = FakeGoogle(role="READ_ONLY")

    blockers = " ".join(push.prepare(_fresh(line), provider=fake).blockers)

    for expected in ("not switched on", "may only read", "set it to Search or Display", "nothing is left for IT"):
        assert expected in blockers
    with pytest.raises(push.PushError):
        push.execute(_fresh(line), None, fake)
    assert fake.calls == [] and not AdPushLog.objects.exists()


@pytest.mark.django_db
def test_a_youtube_line_is_sent_to_google_ads_to_be_created_there(line):
    plans.apply_row_changes(line, {"objective": "Video"})
    line.save()

    assert "cannot" not in " ".join(push.build(_fresh(line), TODAY).blockers)
    assert "Create it there and link this line" in " ".join(push.build(_fresh(line), TODAY).blockers)


@pytest.mark.django_db
def test_a_push_creates_the_campaigns_links_the_line_and_adds_up_what_they_deliver(line, google_account, user):
    fake = FakeGoogle()

    log = push.execute(line, user, fake)

    line.refresh_from_db()
    assert [(c[0], c[1], c[2]["status"], c[3]) for c in fake.calls] == [("create", "1741", "PAUSED", False)] * 3
    assert line.pushed_campaigns == {"de": "901", "fr": "902", "it": "903"} and line.platform_campaign_id == "901"
    assert (log.status, log.result) == ("done", {"campaign_id": "901", "campaigns": line.pushed_campaigns})
    assert AdCampaign.objects.filter(ad_account=google_account, status="PAUSED").count() == 3
    for campaign_id, spend in (("901", "10.00"), ("903", "2.50"), ("555", "99.00")):
        SpendSnapshot.objects.create(
            ad_account=google_account,
            date=date(2026, 10, 13),
            platform_campaign_id=campaign_id,
            platform_adset_id=f"campaign-{campaign_id}",
            spend=Decimal(spend),
            impressions=100,
        )
    actual = plans.actual_delivery([_fresh(line)])[line.id]
    assert (actual.spend, actual.impressions) == (Decimal("12.50"), 200)
    # Pushing again with nothing changed has nothing to do, and says so.
    with pytest.raises(push.PushError, match="nothing to create or change"):
        push.execute(line, user, fake)
    assert len(fake.calls) == 3


@pytest.mark.django_db
def test_pushing_again_changes_what_differs_adds_a_language_and_never_the_status(line, user):
    fake = FakeGoogle()
    push.execute(line, user, fake)
    fake.campaigns["901"]["status"] = "ENABLED"
    del fake.campaigns["903"]  # removed in Google Ads
    line.refresh_from_db()
    plans.apply_row_changes(line, {"end_date": "2026-11-22", "languages": "DE / FR 700 / IT / EN 420"})
    line.save()

    built = push.prepare(_fresh(line), provider=fake)
    assert [(c["language"], c["action"]) for c in built.campaigns] == [
        ("de", "update"),
        ("fr", "update"),
        ("it", "create"),
        ("en", "create"),
    ]
    assert built.campaigns[0]["changes"] == ["end: 08.11.2026 becomes 22.11.2026", "daily budget: 37.50 becomes 20.00"]
    assert any("running on Google" in note for note in built.notes)

    push.execute(_fresh(line), user, fake)

    line.refresh_from_db()
    updates = [call for call in fake.calls if call[0] == "update"]
    assert updates[0][1:3] == (
        "901",
        {
            "end": "2026-11-22 23:59:59",
            "daily_budget_micros": 20_000_000,
            "budget_resource": "customers/1741/campaignBudgets/901",
        },
    )
    assert all("status" not in call[2] for call in updates) and fake.campaigns["901"]["status"] == "ENABLED"
    assert line.pushed_campaigns == {"de": "901", "fr": "902", "it": "903", "en": "904"}
    assert AdPushLog.objects.first().result["campaigns"] == {"de": "901", "fr": "902", "it": "903", "en": "904"}


@pytest.mark.django_db
def test_a_push_that_fails_halfway_says_what_exists_and_the_next_one_finishes_it(line, user):
    fake = FakeGoogle(fail_at=1)

    with pytest.raises(push.PushError, match="campaign for FR could not be created.*exist: DE"):
        push.execute(line, user, fake)

    line.refresh_from_db()
    assert (line.pushed_campaigns, line.platform_campaign_id) == ({"de": "901"}, "901")
    assert AdPushLog.objects.get().status == "partial"
    fake.fail_at = None
    push.execute(line, user, fake)
    line.refresh_from_db()
    assert line.pushed_campaigns == {"de": "901", "fr": "902", "it": "903"}


@pytest.mark.django_db
def test_campaigns_made_by_hand_are_not_changed_and_a_line_linked_elsewhere_counts_only_that(line, google_account):
    fake = FakeGoogle()
    push.execute(line, None, fake)
    AdPlanRow.objects.filter(pk=line.pk).update(platform_campaign_id="555")
    line = _fresh(line)

    assert "not created from here" in " ".join(push.prepare(line, provider=fake).blockers)
    assert plans.campaign_ids(line) == ["555"]


@pytest.mark.django_db
def test_checking_asks_google_without_creating_and_names_the_language_it_refuses(line):
    fake = FakeGoogle()
    assert push.check(line, provider=fake) == ""
    assert [call[3] for call in fake.calls] == [True, True, True] and fake.campaigns == {}

    assert push.check(line, provider=FakeGoogle(fail_at=1)).startswith("FR: Google Ads API error 400")


@pytest.mark.django_db
def test_a_google_campaign_type_on_a_meta_account_is_refused_in_words(line, account):
    account.allow_push = True
    account.save()
    plans.apply_row_changes(line, {"ad_account": str(account.id)})
    line.save()

    assert "campaign type of Google Ads" in " ".join(push.build(_fresh(line), TODAY).blockers)


def test_the_campaign_type_is_guessed_from_the_publisher_and_the_name():
    assert plans.guess_objective("yt_awareness_broad_d", "YouTube") == "VIDEO"
    assert plans.guess_objective("brand_keywords_d", "Google Search") == "SEARCH"
    assert plans.guess_objective("google_display_retargeting_df", "Google") == "DISPLAY"
    assert plans.guess_objective("brand_d", "Google") == ""
    assert plans.guess_objective("fb-ig_awareness-reach_d", "Facebook") == "OUTCOME_AWARENESS"


@pytest.mark.django_db
def test_a_start_moved_into_the_past_moves_a_campaign_that_has_not_begun_to_today(line, user):
    fake = FakeGoogle()
    plans.apply_row_changes(line, {"languages": "DE", "budget": "1000"})
    line.save()
    push.execute(line, user, fake)  # starts 2026-10-12, so the fake is created on TODAY, before it
    line.refresh_from_db()
    plans.apply_row_changes(line, {"start_date": "2026-10-01", "name": "google_search_renamed_d"})
    line.save()

    remote = {"campaigns": fake.get_campaigns("", "", ["901"])}
    (campaign,) = push.build(_fresh(line), TODAY, remote=remote).campaigns
    assert "start: 12.10.2026 becomes 05.10.2026" in campaign["changes"]
    # Once it has begun it keeps its start, and the plan says why.
    fake.campaigns["901"]["start"] = "2026-10-03 00:00:00"
    built = push.build(_fresh(line), TODAY, remote={"campaigns": fake.get_campaigns("", "", ["901"])})
    assert built.campaigns[0]["payload"]["start"] == "2026-10-03 00:00:00"
    assert any("began on 03.10.2026" in note for note in built.notes)


@pytest.mark.django_db
def test_amounts_are_budgets_on_google_so_more_than_the_cost_is_refused_and_an_even_split_is_not_remarked_on(line):
    plans.apply_row_changes(line, {"budget": "1000", "languages": "DE / FR / IT"})
    line.save()
    built = push.build(_fresh(line), TODAY)
    assert built.blockers == [] and not any("add up" in note for note in built.notes)
    assert {c["amount"] for c in built.campaigns} == {Decimal("333.33")}

    plans.apply_row_changes(line, {"languages": "DE 800 / FR 700"})
    line.save()
    assert "more than the line's cost" in " ".join(push.build(_fresh(line), TODAY).blockers)


@pytest.mark.django_db
def test_a_renamed_line_renames_its_campaigns_here_too_and_a_type_that_cannot_be_pushed_says_only_that(line, user):
    fake = FakeGoogle()
    push.execute(line, user, fake)
    line.refresh_from_db()
    plans.apply_row_changes(line, {"name": "google_search_generic_dfi"})
    line.save()
    push.execute(_fresh(line), user, fake)
    assert AdCampaign.objects.get(platform_campaign_id="902").name == "2026_initiative_google_search_generic_f"

    plans.apply_row_changes(line, {"objective": "Video"})
    line.save()
    built = push.prepare(_fresh(line), provider=fake)
    assert built.campaigns == [] and not any("no longer has" in note for note in built.notes)
