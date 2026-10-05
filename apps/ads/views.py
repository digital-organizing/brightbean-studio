"""Ads pages."""

from __future__ import annotations

import json

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.utils import timezone

from apps.members.decorators import require_permission

from .models import AdAccount, AdConnection
from .reporting import build_overview

RANGE_CHOICES = (7, 30, 90, 365)
DEFAULT_RANGE = 30


def _parse_range(value: str | None) -> int:
    try:
        days = int(value or DEFAULT_RANGE)
    except (TypeError, ValueError):
        return DEFAULT_RANGE
    return days if days in RANGE_CHOICES else DEFAULT_RANGE


@login_required
@require_permission("view_ads")
def overview(request: HttpRequest, workspace_id) -> HttpResponse:
    """Spend by day and by campaign for one of the workspace's ad accounts."""
    workspace = request.workspace  # type: ignore[attr-defined]  # set by RBACMiddleware
    accounts = list(AdAccount.objects.filter(workspace=workspace).select_related("connection").order_by("name"))
    if not accounts:
        return render(request, "ads/no_accounts.html", {"workspace": workspace})

    selected = request.GET.get("account")
    account = next((a for a in accounts if str(a.id) == selected), accounts[0])
    days = _parse_range(request.GET.get("range"))
    report = build_overview(account, days, timezone.now())

    return render(
        request,
        "ads/overview.html",
        {
            "workspace": workspace,
            "accounts": accounts,
            "account": account,
            "connection_broken": account.connection.status == AdConnection.Status.ERROR,
            "days": days,
            "range_choices": RANGE_CHOICES,
            "report": report,
            "chart_labels_json": json.dumps([day.strftime("%b %-d") for day, _ in report.daily_spend]),
            "chart_series_json": json.dumps([float(spend) for _, spend in report.daily_spend]),
        },
    )
