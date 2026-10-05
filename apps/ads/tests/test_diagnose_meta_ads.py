"""The credential check command: what fails it, what it stores."""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.ads.models import AdAccount, AdConnection
from apps.workspaces.models import Workspace
from providers.ads.meta import MetaAdsProvider
from providers.ads.types import AdAccountInfo, AdAccountProbe, AdsTokenInfo
from providers.exceptions import APIError

COMMAND = "apps.ads.management.commands.diagnose_meta_ads"


class FakeMeta(MetaAdsProvider):
    """A Meta client that answers from canned data instead of the network."""

    def __init__(self, *, token_info=None, accounts=None, probe_error=None, credentials=None):
        super().__init__({"app_id": "app-1", "app_secret": "shh"} if credentials is None else credentials)
        self._token_info = token_info or AdsTokenInfo(
            is_valid=True,
            token_type="SYSTEM_USER",
            app_id="app-1",
            subject_id="su-9",
            scopes={"ads_read", "ads_management", "business_management"},
        )
        self._accounts = (
            [AdAccountInfo(platform_id="111", name="Client A", currency="CHF", status="active", spend_cap="5000")]
            if accounts is None
            else accounts
        )
        self._probe_error = probe_error

    def inspect_token(self, access_token):
        return self._token_info

    def list_ad_accounts(self, access_token):
        return self._accounts

    def probe_ad_account(self, access_token, account_id):
        if self._probe_error:
            raise self._probe_error
        return AdAccountProbe(access_tier="development_access", usage_pct=1.0)


def _run(monkeypatch, provider, *args, token="tok"):
    if token is None:
        monkeypatch.delenv("META_ADS_TOKEN", raising=False)
    else:
        monkeypatch.setenv("META_ADS_TOKEN", token)
    out = StringIO()
    with patch(f"{COMMAND}.get_ads_provider_for_org", return_value=provider):
        call_command("diagnose_meta_ads", "--json", *args, stdout=out)
    return json.loads(out.getvalue())


def _failed(provider, monkeypatch, *args) -> list[str]:
    """Run a check expected to fail; return the names of the failed checks."""
    out = StringIO()
    monkeypatch.setenv("META_ADS_TOKEN", "tok")
    with patch(f"{COMMAND}.get_ads_provider_for_org", return_value=provider), pytest.raises(CommandError):
        call_command("diagnose_meta_ads", "--json", *args, stdout=out)
    return [c["name"] for c in json.loads(out.getvalue())[0]["checks"] if c["ok"] is False]


@pytest.mark.django_db
def test_a_good_token_passes_and_is_not_stored_without_save(monkeypatch, organization):
    (report,) = _run(monkeypatch, FakeMeta())

    assert not [c for c in report["checks"] if c["ok"] is False]
    account_check = next(c for c in report["checks"] if c["name"] == "ad account 111")
    assert "development_access" in account_check["detail"] and "5000" in account_check["detail"]
    assert not AdConnection.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("provider_kwargs", "failed_check"),
    [
        ({"credentials": {}}, "app credentials"),
        ({"token_info": AdsTokenInfo(is_valid=False)}, "token"),
        (
            {"token_info": AdsTokenInfo(is_valid=True, app_id="other", scopes={"ads_read", "ads_management"})},
            "token app",
        ),
        ({"token_info": AdsTokenInfo(is_valid=True, app_id="app-1", scopes={"ads_management"})}, "permission ads_read"),
        (
            {
                "token_info": AdsTokenInfo(
                    is_valid=True,
                    app_id="app-1",
                    scopes={"ads_read", "ads_management"},
                    expires_at=timezone.now() + timedelta(days=2),
                )
            },
            "token expiry",
        ),
        ({"accounts": []}, "ad accounts"),
        ({"probe_error": APIError("nope")}, "usable ad accounts"),
        ({"accounts": [AdAccountInfo(platform_id="111", status="closed")]}, "usable ad accounts"),
    ],
)
def test_each_broken_precondition_fails_its_own_check_and_blocks_save(
    monkeypatch, organization, provider_kwargs, failed_check
):
    assert _failed(FakeMeta(**provider_kwargs), monkeypatch, "--save") == [failed_check]
    assert not AdConnection.objects.exists()


@pytest.mark.django_db
def test_one_unusable_account_among_usable_ones_does_not_fail_the_token(monkeypatch, organization):
    accounts = [AdAccountInfo(platform_id="111", status="active"), AdAccountInfo(platform_id="222", status="closed")]

    (report,) = _run(monkeypatch, FakeMeta(accounts=accounts))

    assert not [c for c in report["checks"] if c["ok"] is False]
    assert next(c for c in report["checks"] if c["name"] == "ad account 222")["ok"] is None


@pytest.mark.django_db
def test_save_stores_an_encrypted_connection_and_assigns_accounts(monkeypatch, organization):
    workspace = Workspace.objects.create(organization=organization, name="Client A")

    (report,) = _run(
        monkeypatch, FakeMeta(), "--save", "--label", "Agency", "--assign", f"act_111={workspace.id}", token="s3cret"
    )

    connection = AdConnection.objects.get(id=report["saved_connection"])
    assert (connection.organization, connection.label, connection.subject_id) == (organization, "Agency", "su-9")
    assert connection.access_token == "s3cret"
    assert connection.token_type == "SYSTEM_USER" and connection.token_expires_at is None
    assert connection.scopes == ["ads_management", "ads_read", "business_management"]
    account = connection.ad_accounts.get()
    assert (account.platform_account_id, account.workspace, account.access_tier) == (
        "111",
        workspace,
        "development_access",
    )
    # The token must not sit in the database in the clear.
    raw = AdConnection.objects.filter(id=connection.id).extra(select={"raw": "access_token"}).values("raw")[0]["raw"]
    assert raw != "s3cret"
    assert "s3cret" not in json.dumps(report)


@pytest.mark.django_db
def test_a_read_only_token_is_a_valid_connection(monkeypatch, organization):
    """Least privilege: the sync only reads, so a token without ads_management must save."""
    info = AdsTokenInfo(is_valid=True, app_id="app-1", subject_id="su-9", scopes={"ads_read"})

    (report,) = _run(monkeypatch, FakeMeta(token_info=info), "--save")

    write_check = next(c for c in report["checks"] if c["name"] == "permission ads_management")
    assert write_check["ok"] is None and "read-only" in write_check["detail"]
    assert AdConnection.objects.get().scopes == ["ads_read"]


@pytest.mark.django_db
def test_saving_again_replaces_the_token_and_keeps_assignments(monkeypatch, organization):
    workspace = Workspace.objects.create(organization=organization, name="Client A")
    _run(monkeypatch, FakeMeta(), "--save", "--label", "Agency", "--assign", f"111={workspace.id}")

    _run(monkeypatch, FakeMeta(), "--save", token="rotated")

    connection = AdConnection.objects.get()
    assert (connection.access_token, connection.label) == ("rotated", "Agency")
    assert AdAccount.objects.get().workspace == workspace


@pytest.mark.django_db
def test_assign_rejects_an_account_the_token_does_not_reach(monkeypatch, organization):
    workspace = Workspace.objects.create(organization=organization, name="Client A")
    monkeypatch.setenv("META_ADS_TOKEN", "tok")

    with (
        patch(f"{COMMAND}.get_ads_provider_for_org", return_value=FakeMeta()),
        pytest.raises(CommandError, match="does not reach ad account 999"),
    ):
        call_command("diagnose_meta_ads", "--save", "--assign", f"999={workspace.id}", stdout=StringIO())


@pytest.mark.django_db
def test_without_a_token_stored_connections_are_rechecked(monkeypatch, organization):
    _run(monkeypatch, FakeMeta(), "--save")

    broken = FakeMeta(token_info=AdsTokenInfo(is_valid=False))
    with patch(f"{COMMAND}.get_ads_provider_for_org", return_value=broken), pytest.raises(CommandError):
        monkeypatch.delenv("META_ADS_TOKEN")
        call_command("diagnose_meta_ads", stdout=StringIO())

    connection = AdConnection.objects.get()
    assert connection.status == AdConnection.Status.ERROR
    assert "token" in connection.last_error

    _run(monkeypatch, FakeMeta(), token=None)
    connection.refresh_from_db()
    assert (connection.status, connection.last_error) == (AdConnection.Status.CONNECTED, "")


@pytest.mark.django_db
def test_save_and_assign_need_a_token(monkeypatch, organization):
    monkeypatch.delenv("META_ADS_TOKEN", raising=False)
    with pytest.raises(CommandError, match="need a token"):
        call_command("diagnose_meta_ads", "--save", stdout=StringIO())
