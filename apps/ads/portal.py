"""The client portal's ads queue: creatives waiting for a client contact's approval.

Mounted in ``apps.client_portal.urls`` beside the posts queue. A contact sees
the language versions they were asked to approve, nothing else of the library.
"""

from __future__ import annotations

from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from apps.client_portal.decorators import portal_auth_required
from apps.common.htmx import toast_response

from . import creatives, review
from .models import AdCreativeVersion, AdReviewApproval

Decision = AdReviewApproval.Decision
Status = AdCreativeVersion.Status


def _done(request: HttpRequest, *, tone: str, title: str, body: str = "") -> HttpResponse:
    if request.htmx:  # type: ignore[attr-defined]
        return toast_response(tone=tone, title=title, body=body, events={"portalAction": {"action": "ads"}})
    return redirect("client_portal:ads_queue")


def _refused(request: HttpRequest, message: str, *, refresh: bool = True) -> HttpResponse:
    if request.htmx:  # type: ignore[attr-defined]
        # The list is refreshed too: what was refused is usually out of date.
        # Not for a missing comment, which would throw away the open form.
        events = {"portalAction": {"action": "ads"}} if refresh else None
        return toast_response(tone="error", title="Couldn't do that", body=message, events=events)
    return HttpResponse(message, status=400)


GONE = (
    "This is no longer waiting for your approval. The team took it back or changed it; "
    "the page now shows where it stands."
)


@portal_auth_required
@require_GET
def ads_queue(request: HttpRequest) -> HttpResponse:
    """The creatives this contact was asked to approve: those waiting first, then the decided ones."""
    workspace = request.portal_workspace  # type: ignore[attr-defined]
    own = (
        AdReviewApproval.objects.filter(user_id=str(request.user.pk), version__creative__workspace=workspace)
        .select_related("version__creative")
        .prefetch_related("version__assets__media", "version__approvals__user")
    )
    cards: dict = {}
    for approval in own:
        version = approval.version
        card = cards.setdefault(
            version.creative_id, {"creative": version.creative, "versions": [], "waiting": 0, "latest": version.sent_at}
        )
        mine = approval.decision == Decision.PENDING and version.status == Status.IN_REVIEW
        others = [a for a in version.approvals.all() if a.user_id != request.user.id]
        card.setdefault("asked", []).append(version)
        card["versions"].append(
            {
                "version": version,
                "label": creatives.language_label(version.language),
                "assets": list(version.assets.all()),
                "mine": mine,
                "my_decision": approval.decision,
                "others_waiting": [a.user.display_name for a in others if a.decision == Decision.PENDING],
                "others_approved": [a.user.display_name for a in others if a.decision == Decision.APPROVED],
            }
        )
        card["waiting"] += mine
        if version.sent_at and (card["latest"] is None or version.sent_at > card["latest"]):
            card["latest"] = version.sent_at
    for card in cards.values():
        card["versions"].sort(key=lambda item: creatives.language_order(item["version"].language))
        card["timeline"] = review.timeline(card["creative"], for_client=True, versions=card["asked"])
    ordered = sorted(cards.values(), key=lambda card: str(card["latest"] or ""), reverse=True)
    return render(
        request,
        "client_portal/ads_queue.html",
        {
            "workspace": workspace,
            "pending": [card for card in ordered if card["waiting"]],
            "decided": [card for card in ordered if not card["waiting"]][:30],
        },
    )


def _own_version(request: HttpRequest, version_id) -> AdCreativeVersion | None:
    """A version this contact was asked to approve; None when they are not (any more).

    Not being asked is the ordinary case of a page left open while the team
    took the version back, so it gets an explanation rather than a 404. A
    version of another workspace is a 404.
    """
    version = get_object_or_404(
        AdCreativeVersion.objects.select_related("creative__workspace", "creative__created_by"),
        id=version_id,
        creative__workspace=request.portal_workspace,  # type: ignore[attr-defined]
    )
    return version if version.approvals.filter(user_id=str(request.user.pk)).exists() else None


@portal_auth_required
@require_POST
def ads_approve(request: HttpRequest, version_id) -> HttpResponse:
    version = _own_version(request, version_id)
    if version is None:
        return _refused(request, GONE)
    try:
        complete = review.approve(version, request.user)
    except review.ReviewError as exc:
        return _refused(request, str(exc))
    body = "Everyone has approved it now." if complete else "Thanks. It still waits for the others who have to approve."
    return _done(request, tone="success", title="Approved", body=body)


@portal_auth_required
@require_POST
def ads_approve_all(request: HttpRequest, creative_id) -> HttpResponse:
    """Approve every language of one creative that waits for this contact."""
    workspace = request.portal_workspace  # type: ignore[attr-defined]
    waiting = AdCreativeVersion.objects.filter(
        creative_id=creative_id,
        creative__workspace=workspace,
        status=Status.IN_REVIEW,
        approvals__user_id=str(request.user.pk),
        approvals__decision=Decision.PENDING,
    ).select_related("creative__workspace", "creative__created_by")
    approved = 0
    for version in waiting:
        try:
            review.approve(version, request.user)
            approved += 1
        except review.ReviewError:
            continue
    if not approved:
        return _refused(request, "Nothing here is waiting for your approval any more.")
    return _done(
        request, tone="success", title="Approved", body=f"{approved} language{'s' if approved != 1 else ''} approved."
    )


@portal_auth_required
@require_POST
def ads_request_changes(request: HttpRequest, version_id) -> HttpResponse:
    version = _own_version(request, version_id)
    if version is None:
        return _refused(request, GONE)
    comment = request.POST.get("comment", "")
    try:
        review.request_changes(version, request.user, comment)
    except review.ReviewError as exc:
        return _refused(request, str(exc), refresh=bool(comment.strip()))
    return _done(
        request,
        tone="success",
        title="Feedback sent",
        body="The team has your comment and will come back with a new version.",
    )
