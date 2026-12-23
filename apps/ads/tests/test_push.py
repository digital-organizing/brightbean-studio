"""Pushing a plan line to the ad platform, pushing it again, and taking changes back."""

import io
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image

from apps.accounts.models import User
from apps.ads import creatives, plans, push
from apps.ads.models import (
    AdCampaign,
    AdCreative,
    AdCreativeVersion,
    AdPlan,
    AdPlanRow,
    AdPlanRowCreative,
    AdPushLog,
    AdUserToken,
)
from providers.exceptions import APIError

TODAY = date(2026, 10, 5)


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    """Push and sync read the date themselves; the flights in here have to stay ahead of it."""
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: TODAY)


class FakeMeta:
    """Stands in for the Meta client: keeps what it is asked to create, and answers from it."""

    def __init__(self, fail_adset: int | None = None, fail_campaign: bool = False):
        self.calls: list[tuple] = []
        self.fail_adset, self.fail_campaign = fail_adset, fail_campaign
        self.campaigns: dict[str, dict] = {}
        self.adsets: dict[str, dict] = {}
        self.ads: dict[str, dict] = {}
        self.creatives: dict[str, dict] = {}
        self.tokens: list[str] = []

    def minimum_daily_budget(self, token, account_id, currency):
        return None

    def create_campaign(self, token, account_id, payload, *, validate_only=False):
        self.calls.append(("campaign", account_id, payload, validate_only))
        self.tokens.append(token)
        if self.fail_campaign:
            raise APIError("Meta Ads API error 400 (code 100): Invalid parameter", platform="Meta Ads")
        if validate_only:
            return ""
        campaign_id = f"c-{len(self.campaigns) + 1}"
        self.campaigns[campaign_id] = {"id": campaign_id, "effective_status": "PAUSED", **payload}
        self.campaigns[campaign_id]["lifetime_budget"] = str(payload.get("lifetime_budget", ""))
        return campaign_id

    def create_adset(self, token, account_id, payload, *, validate_only=False):
        made = sum(1 for call in self.calls if call[0] == "adset")
        self.calls.append(("adset", account_id, payload, validate_only))
        self.tokens.append(token)
        if self.fail_adset == made:
            raise APIError("Meta Ads API error 400 (code 100): Spend cap too low", platform="Meta Ads")
        adset_id = f"s-{len(self.adsets) + 1}"
        stored = {"id": adset_id, **payload}
        if "lifetime_spend_cap" in stored:
            stored["lifetime_spend_cap"] = str(stored["lifetime_spend_cap"])
        self.adsets[adset_id] = stored
        return adset_id

    def upload_image(self, token, account_id, filename, content):
        self.calls.append(("image", account_id, filename, False))
        return f"hash-{filename}"

    def create_creative(self, token, account_id, payload, *, validate_only=False):
        self.calls.append(("creative", account_id, payload, validate_only))
        creative_id = f"cr-{len(self.creatives) + 1}"
        self.creatives[creative_id] = payload
        return creative_id

    def create_ad(self, token, account_id, payload, *, validate_only=False):
        self.calls.append(("ad", account_id, payload, validate_only))
        ad_id = f"a-{len(self.ads) + 1}"
        self.ads[ad_id] = {"id": ad_id, **payload}
        return ad_id

    def update_object(self, token, object_id, payload):
        self.calls.append(("update", object_id, payload, False))
        target = self.campaigns.get(object_id) or self.adsets[object_id]
        target.update(
            {
                key: str(value) if key in ("lifetime_budget", "lifetime_spend_cap") else value
                for key, value in payload.items()
            }
        )

    def get_campaign(self, token, campaign_id):
        return self.campaigns.get(campaign_id)

    def list_adsets(self, token, campaign_id):
        return [adset for adset in self.adsets.values() if adset.get("campaign_id") == campaign_id]

    def list_ads(self, token, campaign_id):
        return list(self.ads.values())

    def made(self, kind):
        return [call for call in self.calls if call[0] == kind]


def _picture(width, height, name):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, "PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


@pytest.fixture
def plan(workspace):
    return AdPlan.objects.create(
        workspace=workspace,
        name="Autumn",
        currency="CHF",
        campaign_prefix="2026_initiative_",
        special_ad_categories=["HOUSING"],
    )


@pytest.fixture
def line(plan, account):
    account.allow_push = True
    account.save()
    return plans.create_row(
        plan,
        {
            "name": "fb-ig_awareness-reach_phase1_broad_feedads_dfi",
            "objective": "Awareness",
            "budget": "10000",
            "start_date": "2026-10-12",
            "end_date": "2026-11-08",
            "languages": "DE / FR 2000 / IT",
            "ad_account": str(account.id),
        },
    )


def _fresh(line):
    return AdPlanRow.objects.select_related("plan__workspace", "ad_account__connection").get(pk=line.pk)


@pytest.mark.django_db
def test_a_line_becomes_a_paused_campaign_with_its_cost_and_one_ad_set_per_language(line):
    built = push.build(line, TODAY)

    assert built.blockers == []
    assert built.campaign == {
        "name": "2026_initiative_fb-ig_awareness-reach_phase1_broad_feedads_dfi",
        "objective": "OUTCOME_AWARENESS",
        "status": "PAUSED",
        "buying_type": "AUCTION",
        "special_ad_categories": ["HOUSING"],
        "special_ad_category_country": ["CH"],
        "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
        "lifetime_budget": 1000000,  # the line's cost, in Rappen
    }
    assert [(a["language"], a["payload"]["name"][-3:], a["payload"]["status"], a["action"]) for a in built.adsets] == [
        ("de", "s_d", "PAUSED", "create"),
        ("fr", "s_f", "PAUSED", "create"),
        ("it", "s_i", "PAUSED", "create"),
    ]
    french = built.adsets[1]["payload"]
    assert french["targeting"] == {"geo_locations": {"countries": ["CH"]}, "locales": [9, 44]}
    assert french["lifetime_spend_cap"] == 200000  # only French is capped
    assert "lifetime_spend_cap" not in built.adsets[0]["payload"] and "lifetime_budget" not in french
    assert (french["start_time"], french["end_time"]) == ("2026-10-12T00:00:00+02:00", "2026-11-08T23:59:00+01:00")


@pytest.mark.django_db
def test_what_is_missing_is_named_and_nothing_is_sent(line, account, plan):
    account.allow_push = False
    account.save()
    plan.campaign_prefix = ""
    plan.save()
    plans.apply_row_changes(
        line, {"objective": "", "languages": "", "end_date": "2026-10-01", "start_date": "2026-09-01"}
    )
    line.save()
    line = _fresh(line)
    fake = FakeMeta()

    blockers = " ".join(push.build(line, TODAY).blockers)
    for expected in (
        "not switched on",
        "no campaign name prefix",
        "no objective",
        "suggests Awareness",
        "ended on",
        "no languages",
    ):
        assert expected in blockers
    with pytest.raises(push.PushError):
        push.execute(line, None, fake)
    assert fake.calls == [] and not AdPushLog.objects.exists()


@pytest.mark.django_db
def test_a_push_creates_everything_paused_links_the_line_and_keeps_a_record(line, account, user):
    fake = FakeMeta()

    log = push.execute(line, user, fake)

    line.refresh_from_db()
    assert [(c[0], c[1]) for c in fake.calls] == [("campaign", account.platform_account_id)] + [
        ("adset", account.platform_account_id)
    ] * 3
    assert all(call[2]["status"] == "PAUSED" and call[3] is False for call in fake.calls)
    assert all(call[2]["campaign_id"] == "c-1" for call in fake.calls[1:])
    assert (line.platform_campaign_id, line.pushed_adsets) == ("c-1", {"de": "s-1", "fr": "s-2", "it": "s-3"})
    assert (log.status, log.user, log.result["campaign_id"]) == ("done", user, "c-1")
    assert AdCampaign.objects.get(platform_campaign_id="c-1").status == "PAUSED"
    # Pushing again with nothing changed has nothing to do, and says so.
    with pytest.raises(push.PushError, match="nothing to create or change"):
        push.execute(line, user, fake)
    assert len(fake.calls) == 4


@pytest.mark.django_db
def test_pushing_again_changes_what_differs_and_adds_what_is_new(line, user):
    fake = FakeMeta()
    push.execute(line, user, fake)

    line = _fresh(line)
    plans.apply_row_changes(line, {"budget": "12000", "end_date": "2026-11-15", "languages": "DE / FR 3000 / IT / EN"})
    line.save()
    line = _fresh(line)
    built = push.prepare(line, user, fake)

    assert built.blockers == [] and built.campaign_action == "update"
    assert built.campaign_changes == ["budget: 10000.00 becomes 12000.00"]
    assert [(a["language"], a["action"]) for a in built.adsets] == [
        ("de", "update"),
        ("fr", "update"),
        ("it", "update"),
        ("en", "create"),
    ]
    assert built.adsets[1]["changes"] == ["end: 08.11.2026 becomes 15.11.2026", "cap: 2000.00 becomes 3000.00"]

    fake.calls.clear()
    push.execute(line, user, fake)

    line.refresh_from_db()
    assert [call[0] for call in fake.calls] == ["update", "update", "update", "update", "adset"]
    assert fake.campaigns["c-1"]["lifetime_budget"] == "1200000" and len(fake.campaigns) == 1
    assert fake.adsets["s-2"]["lifetime_spend_cap"] == "300000"
    # A push never starts or stops anything: the status is not part of a change.
    assert all("status" not in call[2] for call in fake.calls if call[0] == "update")
    assert set(line.pushed_adsets) == {"de", "fr", "it", "en"}


@pytest.mark.django_db
def test_a_push_that_fails_halfway_says_what_exists_and_the_next_one_finishes_it(line, user):
    fake = FakeMeta(fail_adset=1)

    with pytest.raises(push.PushError, match="campaign exists.*ad set for FR could not be created.*exist: DE"):
        push.execute(line, user, fake)

    line.refresh_from_db()
    log = AdPushLog.objects.get()
    assert (line.platform_campaign_id, line.pushed_adsets) == ("c-1", {"de": "s-1"})
    assert (log.status, log.result["adsets"]) == ("partial", {"de": "s-1"})
    assert "Spend cap too low" in log.error

    # Pushing again finishes the job: the campaign is not made twice, only the missing ad sets are.
    fake.fail_adset = None
    fake.calls.clear()
    push.execute(_fresh(line), user, fake)
    line.refresh_from_db()
    assert [call[0] for call in fake.calls] == ["adset", "adset"] and len(fake.campaigns) == 1
    assert set(line.pushed_adsets) == {"de", "fr", "it"}


@pytest.mark.django_db
def test_a_refused_campaign_creates_nothing(line, user):
    with pytest.raises(push.PushError, match="Nothing was created"):
        push.execute(line, user, FakeMeta(fail_campaign=True))

    line.refresh_from_db()
    assert line.platform_campaign_id == "" and AdPushLog.objects.get().status == "failed"


@pytest.mark.django_db
def test_a_campaign_made_by_hand_is_not_changed_by_a_push(line):
    line.platform_campaign_id = "by-hand"
    line.save()

    assert any("not created from here" in text for text in push.build(_fresh(line), TODAY).blockers)


@pytest.mark.django_db
def test_an_engagement_campaign_is_created_without_ad_sets_and_says_why(line, user):
    plans.apply_row_changes(line, {"objective": "Engagement"})
    line.save()
    fake = FakeMeta()

    built = push.build(line, TODAY)
    assert built.blockers == [] and built.adsets == []
    assert "No ad sets are created" in built.no_adsets and "Facebook page to engage with" in built.no_adsets
    push.execute(line, user, fake)
    assert [call[0] for call in fake.calls] == ["campaign"]


@pytest.mark.django_db
def test_a_leads_ad_set_collects_for_the_plans_page_of_its_language(line, plan):
    plans.apply_row_changes(line, {"objective": "Leads"})
    line.save()
    line = _fresh(line)

    assert sum("No Facebook page is set" in text for text in push.build(line, TODAY).blockers) == 3

    plan.pages = {"": "111", "fr": "222"}
    plan.save()
    built = push.build(_fresh(line), TODAY)
    assert built.blockers == []
    assert [(a["language"], a["payload"]["promoted_object"]["page_id"]) for a in built.adsets] == [
        ("de", "111"),
        ("fr", "222"),  # French has a page of its own
        ("it", "111"),
    ]
    assert built.adsets[0]["payload"]["optimization_goal"] == "LEAD_GENERATION"
    assert built.adsets[0]["payload"]["destination_type"] == "ON_AD"


@pytest.mark.django_db
def test_approved_creatives_become_ads_and_one_approved_later_is_added_by_the_next_push(
    line, plan, user, workspace, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    plan.pages, plan.instagram_accounts = {"": "111", "fr": "222"}, {"": "900"}
    plan.save()
    plans.apply_row_changes(line, {"languages": "DE / FR"})
    line.save()
    keyvisual = AdCreative.objects.create(workspace=workspace, name="Key Visual")
    german = AdCreativeVersion.objects.create(
        creative=keyvisual,
        language="de",
        primary_text="Ja zur Initiative.",
        headline="Jetzt unterschreiben",
        link_url="https://example.org/ja",
        call_to_action="SIGN_UP",
    )
    french = AdCreativeVersion.objects.create(
        creative=keyvisual, language="fr", headline="Signez", link_url="https://example.org/oui"
    )
    creatives.attach_upload(german, _picture(1080, 1080, "feed.png"), user)
    creatives.attach_upload(german, _picture(1080, 1920, "story.png"), user)
    creatives.attach_upload(french, _picture(1080, 1080, "feed-fr.png"), user)
    AdCreativeVersion.objects.filter(pk=german.pk).update(status="approved")  # French is still a draft
    AdPlanRowCreative.objects.create(row=line, creative=keyvisual)
    fake = FakeMeta()

    built = push.build(_fresh(line), TODAY)
    assert [(ad["language"], ad["name"], ad["action"]) for ad in built.ads] == [
        ("de", "fb-ig_awareness-reach_phase1_broad_feedads_d_key-visual", "create")
    ]
    assert [(item["language"], item["reason"]) for item in built.not_ready] == [("fr", "is not approved yet (draft)")]

    push.execute(_fresh(line), user, fake)

    line.refresh_from_db()
    assert [call[2] for call in fake.made("image")] == ["feed.png", "story.png"]
    (creative,) = fake.creatives.values()
    # Runs as the plan's page and Instagram account, with a picture per placement.
    assert creative["object_story_spec"] == {"page_id": "111", "instagram_user_id": "900"}
    spec = creative["asset_feed_spec"]
    assert [image["hash"] for image in spec["images"]] == ["hash-feed.png", "hash-story.png"]
    assert spec["bodies"] == [{"text": "Ja zur Initiative."}] and spec["call_to_action_types"] == ["SIGN_UP"]
    assert spec["link_urls"] == [{"website_url": "https://example.org/ja"}]
    (ad,) = fake.ads.values()
    assert (ad["status"], ad["adset_id"], ad["creative"]) == ("PAUSED", "s-1", {"creative_id": "cr-1"})
    assert line.pushed_ads == {"de": {str(keyvisual.id): "a-1"}}

    # The client approves French: the next push adds that ad and nothing else.
    AdCreativeVersion.objects.filter(pk=french.pk).update(status="approved")
    fake.calls.clear()
    built = push.prepare(_fresh(line), user, fake)
    assert [(ad["language"], ad["action"]) for ad in built.ads] == [("de", "keep"), ("fr", "create")]
    push.execute(_fresh(line), user, fake)
    line.refresh_from_db()
    assert [call[0] for call in fake.calls] == ["image", "creative", "ad"]
    # One picture only: a plain link ad, as the French page (which has no Instagram account of its own).
    french_creative = fake.creatives["cr-2"]["object_story_spec"]
    assert french_creative["page_id"] == "222" and "instagram_user_id" not in french_creative
    assert french_creative["link_data"]["image_hash"] == "hash-feed-fr.png"
    assert set(line.pushed_ads) == {"de", "fr"} and len(fake.ads) == 2


@pytest.mark.django_db
def test_changes_made_in_the_ads_manager_are_taken_over_by_a_sync(line, user):
    fake = FakeMeta()
    push.execute(line, user, fake)
    line = _fresh(line)
    # In the ads manager: more budget, a week longer, a cap on German, the French cap raised.
    fake.campaigns["c-1"]["lifetime_budget"] = "1500000"
    for adset in fake.adsets.values():
        adset["end_time"] = "2026-11-15T23:59:00+0100"
    fake.adsets["s-1"]["lifetime_spend_cap"] = "400000"
    fake.adsets["s-2"]["lifetime_spend_cap"] = "250000"

    changes = push.pull(line, fake)
    line.save()

    line.refresh_from_db()
    assert changes == [
        "Cost: 10000.00 becomes 15000.00",
        "End: 08.11.2026 becomes 15.11.2026",
        "Cap for DE: none becomes 4000.00",
        "Cap for FR: 2000.00 becomes 2500.00",
    ]
    assert (line.budget, line.end_date) == (Decimal("15000.00"), date(2026, 11, 15))
    assert plans.serialize_one(line)["languages"] == "DE 4000 / FR 2500 / IT"
    assert push.pull(_fresh(line), fake) == []  # in step now
    # And with the line in step, a push has nothing to do.
    assert any("nothing to create or change" in text for text in push.prepare(_fresh(line), user, fake).blockers)


@pytest.mark.django_db
def test_a_sync_reads_a_campaign_made_by_hand_by_its_ad_sets_names_and_languages(line):
    fake = FakeMeta()
    fake.campaigns["x-1"] = {"id": "x-1", "name": "by hand", "lifetime_budget": "500000", "objective": "OUTCOME_LEADS"}
    fake.adsets["x-s1"] = {
        "id": "x-s1",
        "campaign_id": "x-1",
        "name": "sammelphase_open_leadads_f",
        "start_time": "2026-04-02T14:20:22+0200",
        "end_time": "2026-04-26T23:59:00+0200",
        "lifetime_spend_cap": "200000",
    }
    fake.adsets["x-s2"] = {
        "id": "x-s2",
        "campaign_id": "x-1",
        "name": "renamed in the ads manager",
        "end_time": "2026-04-26T23:59:00+0200",
        "targeting": {"locales": [10]},
    }
    line.platform_campaign_id = "x-1"
    line.save()

    changes = push.pull(_fresh(line), fake)

    assert "Cost: 10000.00 becomes 5000.00" in changes and "Cap for FR: 2000.00 becomes 2000.00" not in changes
    assert "Start: 12.10.2026 becomes 02.04.2026" in changes and "End: 08.11.2026 becomes 26.04.2026" in changes


@pytest.mark.django_db
def test_checking_asks_the_platform_without_creating(line):
    fake = FakeMeta()

    assert push.check(line, None, fake) == ""
    assert fake.calls[0][3] is True and len(fake.calls) == 1 and not fake.campaigns
    assert "Invalid parameter" in push.check(line, None, FakeMeta(fail_campaign=True))


def test_amounts_and_names_follow_the_platforms_conventions():
    assert push.to_minor(Decimal("2499.50"), "CHF") == 249950
    assert push.to_minor(Decimal("2500"), "JPY") == 2500
    assert push.adset_name("fb-ig_x_leadads_dfi", "fr") == "fb-ig_x_leadads_f"
    assert push.adset_name("fb-ig_x_leadads", "de") == "fb-ig_x_leadads_d"
    assert push.ad_name("fb-ig_x_leadads_dfi", "de", "Zu teuer!") == "fb-ig_x_leadads_d_zu-teuer"
    assert push.campaign_name("2026_test", "mytest_dfi") == "2026_test_mytest_dfi"
    assert push.campaign_name("2026_test_", "mytest_dfi") == "2026_test_mytest_dfi"
    assert push.campaign_name("", "mytest_dfi") == "mytest_dfi"


@pytest.mark.django_db
def test_a_political_plan_is_pushed_with_the_persons_own_connection_or_not_at_all(line, plan, user, organization):
    plan.special_ad_categories = ["ISSUES_ELECTIONS_POLITICS"]
    plan.save()
    line = _fresh(line)
    fake = FakeMeta()

    # Without a connection of their own the person is told to connect; the system user's token is not used.
    assert any("connect your own Meta account" in text for text in push.build(line, TODAY, user).blockers)
    with pytest.raises(push.PushError):
        push.execute(line, user, fake)
    assert fake.calls == []

    own = AdUserToken.objects.create(
        user=user,
        organization=organization,
        platform="meta",
        subject_id="p-1",
        subject_name="Sandro",
        access_token="personal-token",
        token_expires_at=timezone.now() - timedelta(days=1),
    )
    assert any("Reconnect" in text for text in push.build(line, TODAY, user).blockers)  # expired

    own.token_expires_at = timezone.now() + timedelta(days=30)
    own.save()
    built = push.build(line, TODAY, user)
    assert built.blockers == [] and any("Done as Sandro" in note for note in built.notes)
    push.execute(line, user, fake)
    assert set(fake.tokens) == {"personal-token"}

    # Someone else's connection is no help to a person without one.
    other = User.objects.create_user(email="o@example.com", password="x", name="O", tos_accepted_at=timezone.now())
    assert any("connect your own Meta account" in text for text in push.build(_fresh(line), TODAY, other).blockers)


@pytest.mark.django_db
def test_a_plan_that_is_not_political_keeps_using_the_agencys_connection(line, user):
    fake = FakeMeta()

    push.execute(line, user, fake)

    assert set(fake.tokens) == {"s3cret"}  # the stored system user token


@pytest.mark.django_db
def test_a_cap_below_what_the_platform_takes_for_the_flight_is_stopped_before_anything_is_created(line):
    plans.apply_row_changes(line, {"languages": "DE 1.23 / FR 30"})
    line.save()
    line = _fresh(line)

    # 0.84 a day, and the flight (12.10. to 08.11.) is 28 days: at least 23.52.
    blockers = push.build(line, TODAY, min_daily=84).blockers

    assert len(blockers) == 1 and "cap for DE (1.23) is below" in blockers[0]
    assert "at least CHF 23.52 (0.84 a day for 28 days)" in blockers[0]
    assert push.build(line, TODAY, min_daily=None).blockers == []  # unknown minimum: Meta decides
