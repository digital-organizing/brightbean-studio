"""Client approval of creatives.

A language version is sent to named client contacts. It is approved once every
one of them has approved; a single request for changes sends it back. There is
no internal stage: the planner sends straight to the client.
"""

from __future__ import annotations

import datetime as dt

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.members.models import WorkspaceMembership
from apps.notifications.engine import notify
from apps.notifications.models import EventType

from .models import AdComment, AdCreative, AdCreativeVersion, AdReviewAction, AdReviewApproval
from .plans import LANGUAGES

Status = AdCreativeVersion.Status
Decision = AdReviewApproval.Decision
Action = AdReviewAction.ActionType

# A waiting approver is reminded after this long, at most this many times.
REMINDER_AFTER = dt.timedelta(hours=48)
MAX_REMINDERS = 2


class ReviewError(ValueError):
    """A review step that cannot be taken; the message is for the person who tried."""


def _label(version: AdCreativeVersion) -> str:
    return LANGUAGES.get(version.language, version.language.upper()) if version.language else "All languages"


def client_contacts(workspace) -> list:
    """The people who can be asked to approve: the workspace's client members."""
    memberships = (
        WorkspaceMembership.objects.filter(
            workspace=workspace, workspace_role=WorkspaceMembership.WorkspaceRole.CLIENT, user__is_active=True
        )
        .select_related("user")
        .order_by("user__email")
    )
    return [membership.user for membership in memberships]


def not_sendable(version: AdCreativeVersion) -> str:
    """Why this version cannot go to the client now; "" when it can."""
    if version.status == Status.IN_REVIEW:
        return "is already with the client"
    if version.status == Status.APPROVED:
        return "is already approved"
    if not (version.primary_text or version.headline or version.assets.exists()):
        return "has no text and no files yet"
    return ""


def _lock(version: AdCreativeVersion) -> None:
    """Hold the version for the rest of the transaction and read where it stands now.

    Two contacts approving in the same instant each saw the other as still
    waiting, and the version stayed with the client for good. With the version
    itself locked, the second one waits and then sees the first one's approval.
    """
    AdCreativeVersion.objects.select_for_update().filter(pk=version.pk).first()
    version.refresh_from_db()


# How a step reads in the history, after the person's name.
STEP_WORDS: dict[str, str] = {
    Action.SENT: "sent it to the client",
    Action.APPROVED: "approved",
    Action.CHANGES_REQUESTED: "asked for changes",
    Action.WITHDRAWN: "took it back to rework it",
    Action.EDITED: "changed it, so it is a draft again",
}


def _log(version: AdCreativeVersion, user, action: str, comment: str = "") -> None:
    AdReviewAction.objects.create(
        creative=version.creative, version=version, language=version.language, user=user, action=action, comment=comment
    )


def _portal_url() -> str:
    return settings.APP_URL.rstrip("/") + reverse("client_portal:ads_queue")


def _creative_url(creative: AdCreative) -> str:
    path = reverse("ads:creative_detail", kwargs={"workspace_id": creative.workspace_id, "creative_id": creative.id})
    return settings.APP_URL.rstrip("/") + path


def _team(creative: AdCreative, actor) -> list:
    """Who at the agency hears about a decision: whoever made and whoever sent the creative."""
    senders = AdReviewAction.objects.filter(creative=creative, action=Action.SENT).select_related("user")
    people = {action.user for action in senders if action.user} | ({creative.created_by} - {None})
    return [user for user in people if user != actor]


@transaction.atomic
def send_to_client(versions: list[AdCreativeVersion], approvers: list, sender, note: str = "") -> None:
    """Send language versions of one creative to the client contacts who must approve them."""
    if not versions:
        raise ReviewError("Choose at least one language to send.")
    creative = versions[0].creative
    allowed = {user.id: user for user in client_contacts(creative.workspace)}
    chosen = [allowed[user.id] for user in approvers if user.id in allowed]
    if not chosen:
        raise ReviewError("Choose at least one client contact who has to approve.")
    refused = [f"{_label(version)} {reason}" for version in versions if (reason := not_sendable(version))]
    if refused:
        raise ReviewError("Not sent: " + "; ".join(refused) + ".")

    now = timezone.now()
    for version in versions:
        _lock(version)
        if reason := not_sendable(version):
            raise ReviewError(f"Not sent: {_label(version)} {reason}.")
        version.status, version.sent_at, version.approved_at = Status.IN_REVIEW, now, None
        version.save(update_fields=["status", "sent_at", "approved_at", "updated_at"])
        version.approvals.all().delete()
        AdReviewApproval.objects.bulk_create(AdReviewApproval(version=version, user=user) for user in chosen)
        _log(version, sender, Action.SENT)
    if note.strip():
        AdComment.objects.create(
            creative=creative, author=sender, body=note.strip(), visibility=AdComment.Visibility.EXTERNAL
        )

    languages = ", ".join(_label(version) for version in versions)
    for user in chosen:
        notify(
            user=user,
            event_type=EventType.AD_CREATIVE_APPROVAL_REQUESTED,
            title="An ad is waiting for your approval",
            body=f"“{creative.name}” ({languages}) in {creative.workspace.name} is ready for you to look at.",
            data={
                "creative_id": str(creative.id),
                "workspace_id": str(creative.workspace_id),
                "action_url": _portal_url(),
            },
        )


def _own_pending(version: AdCreativeVersion, user) -> AdReviewApproval:
    _lock(version)
    approval = version.approvals.filter(user=user).first()
    if approval is None or version.status != Status.IN_REVIEW:
        raise ReviewError("This is no longer waiting for your approval. Reload the page to see where it stands.")
    return approval


@transaction.atomic
def approve(version: AdCreativeVersion, user, comment: str = "") -> bool:
    """Record ``user``'s approval. True when that made the version approved by everyone."""
    approval = _own_pending(version, user)
    if approval.decision != Decision.APPROVED:
        approval.decision, approval.decided_at = Decision.APPROVED, timezone.now()
        approval.save(update_fields=["decision", "decided_at"])
        _log(version, user, Action.APPROVED, comment.strip())
    if version.approvals.exclude(decision=Decision.APPROVED).exists():
        return False
    version.status, version.approved_at = Status.APPROVED, timezone.now()
    version.save(update_fields=["status", "approved_at", "updated_at"])
    creative = version.creative
    for member in _team(creative, user):
        notify(
            user=member,
            event_type=EventType.AD_CREATIVE_APPROVED,
            title="Ad approved",
            body=f"“{creative.name}” ({_label(version)}) is approved by everyone who had to.",
            data={
                "creative_id": str(creative.id),
                "workspace_id": str(creative.workspace_id),
                "action_url": _creative_url(creative),
            },
        )
    return True


@transaction.atomic
def request_changes(version: AdCreativeVersion, user, comment: str) -> None:
    """One approver wants changes: the version goes back to the agency."""
    comment = (comment or "").strip()
    if not comment:
        raise ReviewError("Say what should change, so the team knows what to do.")
    approval = _own_pending(version, user)
    approval.decision, approval.decided_at = Decision.CHANGES_REQUESTED, timezone.now()
    approval.save(update_fields=["decision", "decided_at"])
    version.status = Status.CHANGES_REQUESTED
    version.save(update_fields=["status", "updated_at"])
    _log(version, user, Action.CHANGES_REQUESTED, comment)
    creative = version.creative
    for member in _team(creative, user):
        notify(
            user=member,
            event_type=EventType.AD_CREATIVE_CHANGES_REQUESTED,
            title="Changes requested on an ad",
            body=f"{user.display_name} on “{creative.name}” ({_label(version)}): {comment[:300]}",
            data={
                "creative_id": str(creative.id),
                "workspace_id": str(creative.workspace_id),
                "action_url": _creative_url(creative),
            },
        )


@transaction.atomic
def withdraw(version: AdCreativeVersion, user) -> None:
    """Take a version back from the client, to work on it."""
    _lock(version)
    if version.status != Status.IN_REVIEW:
        raise ReviewError("Only a version that is with the client can be taken back.")
    version.approvals.all().delete()
    version.status = Status.DRAFT
    version.save(update_fields=["status", "updated_at"])
    _log(version, user, Action.WITHDRAWN)


def back_to_draft(version: AdCreativeVersion, user=None) -> None:
    """A changed text or file is a different ad: what was sent or approved no longer stands."""
    with transaction.atomic():
        _reset(version, user)


def _reset(version: AdCreativeVersion, user) -> None:
    current = (
        AdCreativeVersion.objects.select_for_update().filter(pk=version.pk).values_list("status", flat=True).first()
    )
    if current in (None, Status.DRAFT):
        return
    version.approvals.all().delete()
    version.status, version.approved_at = Status.DRAFT, None
    version.save(update_fields=["status", "approved_at", "updated_at"])
    _log(version, user, Action.EDITED)


def add_comment(creative: AdCreative, author, body: str, *, external: bool) -> AdComment:
    body = (body or "").strip()
    if not body:
        raise ReviewError("Write the comment first.")
    visibility = AdComment.Visibility.EXTERNAL if external else AdComment.Visibility.INTERNAL
    return AdComment.objects.create(creative=creative, author=author, body=body, visibility=visibility)


def timeline(creative: AdCreative, *, for_client: bool = False, versions: list | None = None) -> list[dict]:
    """Comments and review steps of a creative in the order they happened.

    A client contact sees the comments meant for the client and the steps of
    the languages they were asked about (``versions``), not the team's notes
    and not what happened to languages that are none of their business.
    """
    comments = creative.comments.select_related("author")
    actions = creative.review_actions.select_related("user")
    if for_client:
        comments = comments.filter(visibility=AdComment.Visibility.EXTERNAL)
        actions = actions.filter(version__in=versions or [])
    entries = [
        {
            "at": comment.created_at,
            "who": comment.author,
            "what": "wrote",
            "text": comment.body,
            "internal": comment.visibility == AdComment.Visibility.INTERNAL,
        }
        for comment in comments
    ] + [
        {
            "at": action.created_at,
            "who": action.user,
            "what": STEP_WORDS.get(action.action, action.get_action_display().lower()),
            "language": LANGUAGES.get(action.language, action.language.upper()) if action.language else "All languages",
            "text": action.comment,
            "internal": False,
        }
        for action in actions
    ]
    return sorted(entries, key=lambda entry: entry["at"])


def remind_waiting_approvers(now: dt.datetime | None = None) -> int:
    """Remind people who have not decided for two days. Returns how many were reminded."""
    now = now or timezone.now()
    waiting = AdReviewApproval.objects.filter(
        decision=Decision.PENDING, version__status=Status.IN_REVIEW, reminder_count__lt=MAX_REMINDERS
    ).select_related("user", "version__creative__workspace")
    due: dict[tuple, list[AdReviewApproval]] = {}
    for approval in waiting:
        since = approval.last_reminder_at or approval.version.sent_at or approval.created_at
        if now - since >= REMINDER_AFTER:
            due.setdefault((approval.user, approval.version.creative), []).append(approval)
    for (user, creative), approvals in due.items():
        languages = ", ".join(_label(approval.version) for approval in approvals)
        notify(
            user=user,
            event_type=EventType.AD_CREATIVE_APPROVAL_REQUESTED,
            title="Reminder: an ad is waiting for your approval",
            body=f"“{creative.name}” ({languages}) in {creative.workspace.name} is still waiting for you.",
            data={
                "creative_id": str(creative.id),
                "workspace_id": str(creative.workspace_id),
                "action_url": _portal_url(),
            },
        )
        for approval in approvals:
            approval.reminder_count += 1
            approval.last_reminder_at = now
            approval.save(update_fields=["reminder_count", "last_reminder_at"])
    return len(due)
