import pytest

from apps.ads.models import AdAccount, AdConnection
from apps.workspaces.models import Workspace


@pytest.fixture
def workspace(organization):
    return Workspace.objects.create(organization=organization, name="Client A")


@pytest.fixture
def connection(organization):
    return AdConnection.objects.create(
        organization=organization, platform="meta", subject_id="su-9", access_token="s3cret"
    )


@pytest.fixture
def account(connection, workspace):
    return AdAccount.objects.create(
        connection=connection,
        workspace=workspace,
        platform_account_id="111",
        name="A",
        currency="CHF",
        timezone_name="Europe/Zurich",
    )
