"""A person's own connection to Meta, for pushes only a person may make.

The agency's system user cannot place ads about social issues, elections or
politics; a person who has confirmed their identity with Meta can. Each such
planner logs in once, the app keeps their long-lived token (about 60 days),
and pushes of plans declared political are made with it.
"""

from __future__ import annotations

import datetime as dt
import secrets

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.notifications.engine import notify
from apps.notifications.models import EventType
from providers.exceptions import ProviderError

from .models import AdConnection, AdPlatform, AdUserToken
from .services import get_ads_provider_for_org

STATE_SALT = "ads-meta-connect"
STATE_MAX_AGE = 15 * 60
SESSION_KEY = "ads_meta_connect_nonce"
# The owner is told this long before the token ends.
WARN_BEFORE = dt.timedelta(days=7)


class ConnectError(ValueError):
    """The login did not produce a usable connection; the message is for the person."""


def personal_token(user, organization_id) -> AdUserToken | None:
    """The person's own Meta connection in this organization, expired or not."""
    if user is None or not getattr(user, "pk", None):
        return None
    return AdUserToken.objects.filter(
        user_id=user.pk, organization_id=organization_id, platform=AdPlatform.META
    ).first()


def is_usable(token: AdUserToken | None, now: dt.datetime | None = None) -> bool:
    return token is not None and (token.token_expires_at is None or token.token_expires_at > (now or timezone.now()))


def begin(request, workspace, next_url: str) -> str:
    """The Meta login URL for the signed-in person. Remembers a nonce in the session."""
    nonce = secrets.token_urlsafe(16)
    request.session[SESSION_KEY] = nonce
    state = signing.dumps(
        {"user": str(request.user.pk), "workspace": str(workspace.id), "next": next_url, "nonce": nonce},
        salt=STATE_SALT,
    )
    provider = get_ads_provider_for_org(AdPlatform.META, workspace.organization_id)
    return provider.login_url(callback_url(request), state, getattr(settings, "PLATFORM_FACEBOOK_ADS_CONFIG_ID", ""))


def callback_url(request) -> str:
    return request.build_absolute_uri(reverse("ads_meta_callback"))


def read_state(request, state: str) -> dict:
    """The state the login came back with, checked against this session and person."""
    try:
        data = signing.loads(state, salt=STATE_SALT, max_age=STATE_MAX_AGE)
    except signing.BadSignature as exc:
        raise ConnectError("The login took too long or did not start here. Try again.") from exc
    if data.get("nonce") != request.session.pop(SESSION_KEY, None) or data.get("user") != str(request.user.pk):
        raise ConnectError("The login did not start in this browser session. Try again.")
    return data


def finish(user, organization, code: str, redirect_uri: str) -> AdUserToken:
    """Exchange the login's code for a long-lived token and keep it for this person."""
    provider = get_ads_provider_for_org(AdPlatform.META, organization.id)
    token = provider.exchange_code(code, redirect_uri)
    info = provider.inspect_token(token)
    if not info.is_valid:
        raise ConnectError("Meta did not return a valid login.")
    if "ads_management" not in info.scopes:
        raise ConnectError(
            "The permission to manage ads was not granted, so nothing could be pushed. Connect again and allow it."
        )
    stored, _ = AdUserToken.objects.update_or_create(
        user=user,
        organization=organization,
        platform=AdPlatform.META,
        defaults={
            "subject_id": info.subject_id,
            "subject_name": provider.user_name(token),
            "access_token": token,
            "token_expires_at": info.expires_at,
            "scopes": sorted(info.scopes),
            "expiry_notified_at": None,
        },
    )
    return stored


def remind_expiring(now: dt.datetime | None = None) -> int:
    """Tell people, once, that their connection ends within a week. Returns how many were told."""
    now = now or timezone.now()
    due = AdUserToken.objects.filter(
        token_expires_at__gt=now, token_expires_at__lte=now + WARN_BEFORE, expiry_notified_at__isnull=True
    ).select_related("user")
    told = 0
    for token in due:
        notify(
            user=token.user,
            event_type=EventType.AD_CONNECTION_EXPIRING,
            title="Your Meta connection expires soon",
            body=(
                f"Your own Meta connection for pushing political campaigns ends on "
                f"{token.token_expires_at:%d.%m.%Y}. Reconnect from a plan's “Push to Meta” to keep pushing."
            ),
            data={"organization_id": str(token.organization_id)},
        )
        token.expiry_notified_at = now
        token.save(update_fields=["expiry_notified_at"])
        told += 1
    return told


def reachable_pages(workspace, user) -> list[dict]:
    """Pages that can be advertised for from this workspace, as ``{"id", "name"}``, without doubles.

    Those of the organization's own Meta connections, and those of the
    person's own connection: a client's pages are often only shared with
    people, not with the agency's system user. Remembered for ten minutes.
    """
    key = f"ads:pages:{workspace.organization_id}:{getattr(user, 'pk', '')}"
    known = cache.get(key)
    if known is not None:
        return known
    provider = get_ads_provider_for_org(AdPlatform.META, workspace.organization_id)
    tokens = [
        c.access_token
        for c in AdConnection.objects.filter(organization_id=workspace.organization_id, platform=AdPlatform.META)
    ]
    own = personal_token(user, workspace.organization_id)
    if is_usable(own):
        tokens.append(own.access_token)  # type: ignore[union-attr]
    pages: dict[str, dict] = {}
    for token in tokens:
        try:
            for page in provider.list_pages(token):
                pages.setdefault(page["id"], page)
        except ProviderError:
            continue
    known = sorted(pages.values(), key=lambda page: page["name"].casefold())
    cache.set(key, known, 600)
    return known
