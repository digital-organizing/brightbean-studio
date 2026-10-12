"""Ads pages."""

from __future__ import annotations

import json
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import ProtectedError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from apps.members.decorators import require_permission
from apps.members.models import WorkspaceMembership
from providers.exceptions import ProviderError

from . import connect, creatives, plan_import, plans, push, review
from .forms import AdPlanForm, AdPlanSettingsForm
from .models import (
    AdAccount,
    AdConnection,
    AdCreative,
    AdCreativeAsset,
    AdCreativeVersion,
    AdPlan,
    AdPlanPhase,
    AdPlanRow,
    AdPlanView,
)
from .reporting import build_overview

logger = logging.getLogger(__name__)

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
            "chart_labels_json": json.dumps([day.strftime("%d.%m.") for day, _ in report.daily_spend]),
            "chart_series_json": json.dumps([float(spend) for _, spend in report.daily_spend]),
        },
    )


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def _can_edit_plans(request: HttpRequest) -> bool:
    return bool(request.workspace_membership.effective_permissions.get("manage_ad_plans", False))  # type: ignore[attr-defined]


def _get_plan(request: HttpRequest, plan_id) -> AdPlan:
    # Scoped to the URL's workspace, which the middleware has already checked
    # the user belongs to; a plan id from another workspace is a 404.
    return get_object_or_404(AdPlan, id=plan_id, workspace=request.workspace)  # type: ignore[attr-defined]


def _json_body(request: HttpRequest) -> dict | None:
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _bad_request(errors: dict[str, str]) -> JsonResponse:
    return JsonResponse({"errors": errors}, status=400)


@login_required
@require_permission("view_ads")
@require_http_methods(["GET", "POST"])
def plan_list(request: HttpRequest, workspace_id) -> HttpResponse:
    """GET: the workspace's plans. POST: create one and open it."""
    workspace = request.workspace  # type: ignore[attr-defined]
    can_edit = _can_edit_plans(request)

    if request.method == "POST":
        if not can_edit:
            return HttpResponse(status=403)
        form = AdPlanForm(request.POST)
        if form.is_valid():
            plan = form.save(commit=False)
            plan.workspace = workspace
            plan.created_by = request.user
            plan.save()
            return redirect("ads:plan_detail", workspace_id=workspace.id, plan_id=plan.id)
    else:
        account = AdAccount.objects.filter(workspace=workspace).exclude(currency="").first()
        form = AdPlanForm(initial={"currency": account.currency if account else ""})

    show_archived = request.GET.get("archived") == "1"
    return render(
        request,
        "ads/plan_list.html",
        {
            "workspace": workspace,
            "summaries": plans.plan_summaries(workspace.id, include_archived=show_archived),
            "show_archived": show_archived,
            "form": form,
            "can_edit": can_edit,
        },
    )


@login_required
@require_permission("view_ads")
def plan_detail(request: HttpRequest, workspace_id, plan_id) -> HttpResponse:
    """The planning grid for one plan."""
    plan = _get_plan(request, plan_id)
    return render(request, "ads/plan_detail.html", _plan_detail_context(request, plan))


def _plan_detail_context(request: HttpRequest, plan: AdPlan) -> dict:
    workspace = request.workspace  # type: ignore[attr-defined]
    can_edit = _can_edit_plans(request) and not plan.is_archived
    accounts = AdAccount.objects.filter(workspace=workspace).select_related("connection").order_by("name")
    rows_url = reverse("ads:plan_rows", kwargs={"workspace_id": workspace.id, "plan_id": plan.id})
    return {
        "workspace": workspace,
        "plan": plan,
        "can_edit": can_edit,
        "can_manage": _can_edit_plans(request),
        "form": AdPlanSettingsForm(instance=plan),
        "settings_open": False,
        "grid_config": {
            "rowsUrl": rows_url,
            "reorderUrl": rows_url + "reorder/",
            "pasteUrl": rows_url + "paste/",
            "sectionUrl": rows_url + "section/",
            "phasesUrl": reverse("ads:plan_phases", kwargs={"workspace_id": workspace.id, "plan_id": plan.id}),
            "chartUrl": reverse("ads:plan_chart", kwargs={"workspace_id": workspace.id, "plan_id": plan.id}),
            "viewsUrl": reverse("ads:plan_views", kwargs={"workspace_id": workspace.id}),
            "workspaceId": str(workspace.id),
            "canSaveViews": _can_edit_plans(request),
            "builtinViews": plans.BUILTIN_VIEWS,
            "savedViews": plans.saved_views(workspace.id),
            "phases": plans.serialize_phases(plan),
            "canEdit": can_edit,
            "currency": plan.currency,
            "totalBudget": None if plan.total_budget is None else float(plan.total_budget),
            "vatRate": None if plan.vat_rate is None else float(plan.vat_rate),
            "publishers": plans.PUBLISHER_SUGGESTIONS,
            "kpis": plans.KPI_SUGGESTIONS,
            "accounts": {str(a.id): a.name or a.platform_account_id for a in accounts},
            "linkOptions": plans.link_options(workspace.id),
            "languages": plans.LANGUAGES,
            "objectives": plans.OBJECTIVES,
            "accountPlatforms": {str(a.id): a.connection.platform for a in accounts},
            "pagesUrl": reverse("ads:meta_pages", kwargs={"workspace_id": workspace.id}),
            "creativesUrl": reverse("ads:creative_list", kwargs={"workspace_id": workspace.id}),
        },
    }


@login_required
@require_permission("manage_ad_plans")
@require_POST
def plan_update(request: HttpRequest, workspace_id, plan_id) -> HttpResponse:
    """Edit the plan's own fields, or archive / restore it."""
    plan = _get_plan(request, plan_id)
    action = request.POST.get("action")
    if action == "duplicate":
        copy = plans.duplicate_plan(plan, request.user)
        return redirect("ads:plan_detail", workspace_id=copy.workspace_id, plan_id=copy.id)
    if action in ("archive", "restore"):
        plan.is_archived = action == "archive"
        plan.save(update_fields=["is_archived", "updated_at"])
        if plan.is_archived:
            return redirect("ads:plan_list", workspace_id=plan.workspace_id)
        return redirect("ads:plan_detail", workspace_id=plan.workspace_id, plan_id=plan.id)

    form = AdPlanSettingsForm(request.POST, instance=plan)
    if form.is_valid():
        form.save()
        return redirect("ads:plan_detail", workspace_id=plan.workspace_id, plan_id=plan.id)
    # Re-render the grid page with the settings dialog open on its errors. The
    # failed form has already written the bad values onto ``plan``; reload it so
    # the page around the dialog shows what is actually stored.
    context = _plan_detail_context(request, _get_plan(request, plan_id))
    return render(request, "ads/plan_detail.html", {**context, "form": form, "settings_open": True}, status=400)


@login_required
@require_permission("view_ads")
@require_http_methods(["GET", "POST"])
def plan_rows(request: HttpRequest, workspace_id, plan_id) -> JsonResponse:
    """GET: every row with its actual spend. POST: append a row."""
    plan = _get_plan(request, plan_id)
    if request.method == "GET":
        return JsonResponse({"rows": plans.serialize_rows(plan)})

    if not _can_edit_plans(request) or plan.is_archived:
        return JsonResponse({"errors": {"plan": "You cannot edit this plan."}}, status=403)
    data = _json_body(request)
    if data is None:
        return _bad_request({"body": "Expected a JSON object."})
    try:
        if "rows" in data:
            # A pasted block: several lines, all or none.
            if not isinstance(data["rows"], list):
                return _bad_request({"rows": "Expected a list of lines."})
            return JsonResponse({"rows": plans.serialize_many(plans.create_rows(plan, data["rows"]))}, status=201)
        row = plans.create_row(plan, data)
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    return JsonResponse({"row": plans.serialize_one(row)}, status=201)


@login_required
@require_permission("manage_ad_plans")
@require_http_methods(["PATCH", "DELETE"])
def plan_row(request: HttpRequest, workspace_id, plan_id, row_id) -> JsonResponse:
    """PATCH: apply edited cells to one row. DELETE: remove it."""
    plan = _get_plan(request, plan_id)
    if plan.is_archived:
        return JsonResponse({"errors": {"plan": "This plan is archived."}}, status=403)
    row = get_object_or_404(AdPlanRow.objects.select_related("plan", "ad_account"), id=row_id, plan=plan)

    if request.method == "DELETE":
        row.delete()
        return JsonResponse({}, status=200)

    data = _json_body(request)
    if data is None:
        return _bad_request({"body": "Expected a JSON object."})
    try:
        plans.apply_row_changes(row, data)
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    row.save()
    return JsonResponse({"row": plans.serialize_one(row)})


@login_required
@require_permission("manage_ad_plans")
@require_POST
def plan_rows_paste(request: HttpRequest, workspace_id, plan_id) -> JsonResponse:
    """Store a pasted block: updates to existing lines and new lines, all or none."""
    plan, refusal = _editable_plan(request, plan_id)
    if refusal:
        return refusal
    data = _json_body(request)
    updates = data.get("updates", []) if data else None
    creates = data.get("creates", []) if data else None
    if not isinstance(updates, list) or not isinstance(creates, list):
        return _bad_request({"rows": "Expected lists of updates and new lines."})
    try:
        updated, created = plans.apply_paste(plan, updates, creates)
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    return JsonResponse({"updated": plans.serialize_many(updated), "created": plans.serialize_many(created)})


@login_required
@require_permission("manage_ad_plans")
@require_POST
def plan_rows_section(request: HttpRequest, workspace_id, plan_id) -> JsonResponse:
    """Rename a section: give its lines a new section name, exactly as typed."""
    plan, refusal = _editable_plan(request, plan_id)
    if refusal:
        return refusal
    data = _json_body(request)
    if data is None or not isinstance(data.get("rows"), list):
        return _bad_request({"section": "Expected the lines of the section."})
    try:
        rows = plans.set_section(plan, data["rows"], data.get("section", ""))
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    return JsonResponse({"rows": plans.serialize_many(rows)})


@login_required
@require_permission("manage_ad_plans")
@require_POST
def plan_rows_reorder(request: HttpRequest, workspace_id, plan_id) -> JsonResponse:
    plan = _get_plan(request, plan_id)
    if plan.is_archived:
        return JsonResponse({"errors": {"plan": "This plan is archived."}}, status=403)
    data = _json_body(request)
    order = data.get("order") if data else None
    if not isinstance(order, list):
        return _bad_request({"order": "Expected a list of row ids."})
    try:
        plans.reorder_rows(plan, [str(i) for i in order])
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    return JsonResponse({})


def _editable_plan(request: HttpRequest, plan_id) -> tuple[AdPlan, JsonResponse | None]:
    plan = _get_plan(request, plan_id)
    if plan.is_archived:
        return plan, JsonResponse({"errors": {"plan": "This plan is archived."}}, status=403)
    return plan, None


@login_required
@require_permission("manage_ad_plans")
@require_POST
def plan_phases(request: HttpRequest, workspace_id, plan_id) -> JsonResponse:
    """Create a phase, or with ``{"order": [...]}`` put the phases in that order."""
    plan, refusal = _editable_plan(request, plan_id)
    if refusal:
        return refusal
    data = _json_body(request)
    if data is None:
        return _bad_request({"body": "Expected a JSON object."})
    try:
        if "order" in data:
            if not isinstance(data["order"], list):
                return _bad_request({"order": "Expected a list of phase ids."})
            plans.reorder_phases(plan, [str(i) for i in data["order"]])
            return JsonResponse({"phases": plans.serialize_phases(plan)})
        phase = plans.create_phase(plan, data)
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    return JsonResponse({"phase": plans.serialize_phase(phase)}, status=201)


@login_required
@require_permission("manage_ad_plans")
@require_http_methods(["PATCH", "DELETE"])
def plan_phase(request: HttpRequest, workspace_id, plan_id, phase_id) -> JsonResponse:
    """PATCH: rename or re-date a phase. DELETE: remove it; its lines stay, without a phase."""
    plan, refusal = _editable_plan(request, plan_id)
    if refusal:
        return refusal
    phase = get_object_or_404(AdPlanPhase.objects.select_related("plan"), id=phase_id, plan=plan)
    if request.method == "DELETE":
        phase.delete()
        return JsonResponse({})

    data = _json_body(request)
    if data is None:
        return _bad_request({"body": "Expected a JSON object."})
    try:
        plans.apply_phase_changes(phase, data)
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    phase.save()
    return JsonResponse({"phase": plans.serialize_phase(phase)})


@login_required
@require_permission("view_ads")
def plan_chart(request: HttpRequest, workspace_id, plan_id) -> JsonResponse:
    """Planned and actual spend per day for the plan's chart."""
    return JsonResponse(plans.spend_over_time(_get_plan(request, plan_id)))


# ---------------------------------------------------------------------------
# Import from a spreadsheet
# ---------------------------------------------------------------------------

IMPORT_SESSION_KEY = "ads_plan_import"


@login_required
@require_permission("manage_ad_plans")
@require_http_methods(["GET", "POST"])
def plan_import_view(request: HttpRequest, workspace_id) -> HttpResponse:
    """Upload a spreadsheet plan, review what was read, then create the plans.

    Two steps on purpose: the parsed sheets are shown with their totals next to
    the sheet's own before anything is stored. The parsed result waits in the
    session between the steps, so the file is read once and never kept.
    """
    workspace = request.workspace  # type: ignore[attr-defined]
    list_url = reverse("ads:plan_list", kwargs={"workspace_id": workspace.id})

    if request.method == "POST" and request.POST.get("action") == "confirm":
        pending = request.session.get(IMPORT_SESSION_KEY)
        if not pending or pending.get("workspace") != str(workspace.id):
            return redirect(list_url)
        currency = request.POST.get("currency", "").strip().upper()
        chosen = set(request.POST.getlist("sheet"))
        sheets = [
            plan_import.ParsedSheet.from_dict(data)
            for index, data in enumerate(pending["sheets"])
            if str(index) in chosen
        ]
        error = ""
        if not (len(currency) == 3 and currency.isalpha()):
            error = "Use a three-letter currency code, such as CHF."
        elif not sheets:
            error = "Choose at least one sheet to import."
        if error:
            return _render_import_preview(request, pending, error=error, currency=currency, chosen=chosen)

        created = [plan_import.create_plan(workspace, sheet, currency=currency, user=request.user) for sheet in sheets]
        del request.session[IMPORT_SESSION_KEY]
        if len(created) == 1:
            return redirect("ads:plan_detail", workspace_id=workspace.id, plan_id=created[0].id)
        return redirect(list_url)

    if request.method == "POST":
        upload = request.FILES.get("file")
        if upload is None:
            return _render_import_form(request, "Choose an Excel file (.xlsx).")
        try:
            sheets = plan_import.parse_workbook(upload)
        except plan_import.PlanImportError as exc:
            return _render_import_form(request, str(exc))
        pending = {
            "workspace": str(workspace.id),
            "filename": (upload.name or "")[:200],
            "sheets": [sheet.to_dict() for sheet in sheets],
        }
        request.session[IMPORT_SESSION_KEY] = pending
        account = AdAccount.objects.filter(workspace=workspace).exclude(currency="").first()
        return _render_import_preview(request, pending, currency=account.currency if account else "")

    pending = request.session.get(IMPORT_SESSION_KEY)
    if pending and pending.get("workspace") == str(workspace.id):
        return _render_import_preview(request, pending)
    return _render_import_form(request)


def _render_import_form(request: HttpRequest, error: str = "") -> HttpResponse:
    return render(
        request,
        "ads/plan_import.html",
        {"workspace": request.workspace, "error": error, "sheets": None},  # type: ignore[attr-defined]
        status=400 if error else 200,
    )


def _render_import_preview(
    request: HttpRequest, pending: dict, *, error: str = "", currency: str = "", chosen: set[str] | None = None
) -> HttpResponse:
    sheets = [plan_import.ParsedSheet.from_dict(data) for data in pending["sheets"]]
    return render(
        request,
        "ads/plan_import.html",
        {
            "workspace": request.workspace,  # type: ignore[attr-defined]
            "error": error,
            "filename": pending.get("filename", ""),
            "currency": currency,
            # On first view everything is ticked except sheets whose lines do not
            # add up to the sheet's own total: importing those should be a choice.
            # After an error, what the user had ticked.
            "sheets": [
                {
                    "index": str(index),
                    "sheet": sheet,
                    "checked": sheet.totals_match is not False if chosen is None else str(index) in chosen,
                }
                for index, sheet in enumerate(sheets)
            ],
        },
        status=400 if error else 200,
    )


@login_required
@require_permission("manage_ad_plans")
@require_POST
def plan_views(request: HttpRequest, workspace_id) -> JsonResponse:
    """Save a choice of grid columns under a name, for everyone in the workspace."""
    data = _json_body(request)
    if data is None:
        return _bad_request({"body": "Expected a JSON object."})
    try:
        view = plans.save_view(request.workspace, data, request.user)  # type: ignore[attr-defined]
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    return JsonResponse({"view": plans.serialize_view(view)}, status=201)


@login_required
@require_permission("manage_ad_plans")
@require_http_methods(["DELETE"])
def plan_view(request: HttpRequest, workspace_id, view_id) -> JsonResponse:
    get_object_or_404(AdPlanView, id=view_id, workspace=request.workspace).delete()  # type: ignore[attr-defined]
    return JsonResponse({})


@login_required
@require_permission("view_ads")
@require_http_methods(["GET", "PUT"])
def plan_row_creatives(request: HttpRequest, workspace_id, plan_id, row_id) -> JsonResponse:
    """GET: the workspace's creatives, for picking. PUT: the creatives of this line."""
    if request.method == "GET":
        plan = _get_plan(request, plan_id)
        row = get_object_or_404(AdPlanRow, id=row_id, plan=plan)
        library = creatives.summaries(plan.workspace_id)
        # What the plan's own cell says ("Keyvisual, Snippets"), matched to the
        # library by name so an imported line is linked with a tick.
        text = (row.settings or {}).get("creative", "")
        named = {plans.section_key(name): name for name in plans.names_in_text(text)}
        known = {plans.section_key(item["creative"].name) for item in library}
        return JsonResponse(
            {
                "text": text,
                "unmatched": [name for key, name in named.items() if key not in known],
                "creatives": [
                    {
                        "id": str(item["creative"].id),
                        "name": item["creative"].name,
                        "url": reverse(
                            "ads:creative_detail",
                            kwargs={"workspace_id": plan.workspace_id, "creative_id": item["creative"].id},
                        ),
                        "cover": creatives.thumbnail_url(item["cover"]),
                        "versions": [{"label": v["label"], "state": v["code"]} for v in item["versions"]],
                        "formats": item["formats"],
                        "suggested": plans.section_key(item["creative"].name) in named,
                    }
                    for item in library
                ],
            }
        )
    # Reading the list needs ``view_ads`` (the decorator); changing it is an edit.
    if not _can_edit_plans(request):
        return JsonResponse({"errors": {"creatives": "You cannot change this plan."}}, status=403)
    plan, refusal = _editable_plan(request, plan_id)
    if refusal:
        return refusal
    row = get_object_or_404(AdPlanRow, id=row_id, plan=plan)
    data = _json_body(request)
    if data is None or not isinstance(data.get("creatives"), list):
        return _bad_request({"creatives": "Expected a list of creatives."})
    ids = list(data["creatives"])
    # Names from the plan's cell that the library does not have yet are made
    # there, empty, and put on the line in the same step.
    for name in data.get("create") or []:
        name = str(name).strip()[:200]
        if name:
            made = AdCreative.objects.create(workspace=plan.workspace, name=name, created_by_id=request.user.pk)
            ids.append(str(made.id))
    try:
        plans.set_row_creatives(row, ids)
    except plans.RowError as exc:
        return _bad_request(exc.errors)
    return JsonResponse({"row": plans.serialize_one(row)})


def _can_push(request: HttpRequest) -> bool:
    return bool(request.workspace_membership.effective_permissions.get("push_ads", False))  # type: ignore[attr-defined]


@login_required
@require_permission("manage_ad_plans")
@require_http_methods(["GET", "POST"])
def plan_row_push(request: HttpRequest, workspace_id, plan_id, row_id) -> JsonResponse:
    """GET: what pushing this line would create. POST: have Meta check it, or create it, paused."""
    plan = _get_plan(request, plan_id)
    row = get_object_or_404(AdPlanRow.objects.select_related("plan", "ad_account__connection"), id=row_id, plan=plan)
    can_push = _can_push(request) and not plan.is_archived
    if request.method == "GET":
        try:
            built = push.prepare(row, request.user)
        except push.PushError as exc:
            return _bad_request({"push": str(exc)})
        preview = push.describe(built, request.user)
        here = reverse("ads:plan_detail", kwargs={"workspace_id": plan.workspace_id, "plan_id": plan.id})
        return JsonResponse(
            {
                "preview": preview,
                "canPush": can_push,
                "connectUrl": reverse("ads:meta_connect", kwargs={"workspace_id": plan.workspace_id}) + f"?next={here}",
                "disconnectUrl": reverse("ads:meta_disconnect", kwargs={"workspace_id": plan.workspace_id}),
            }
        )
    if not can_push:
        return JsonResponse(
            {"errors": {"push": "You may not create campaigns in this workspace's ad accounts."}}, status=403
        )
    data = _json_body(request) or {}
    if data.get("action") == "check":
        try:
            return JsonResponse({"problem": push.check(row, request.user)})
        except push.PushError as exc:
            return _bad_request({"push": str(exc)})
    if data.get("action") != "push":
        return _bad_request({"push": "Unknown action."})

    problem = ""
    before = row.push_logs.count()
    try:
        push.execute(row, request.user)
    except push.PushError as exc:
        problem = str(exc)
    row.refresh_from_db()
    log = row.push_logs.first() if row.push_logs.count() > before else None
    if problem and (log is None or not row.platform_campaign_id):
        return _bad_request({"push": problem})
    account = row.ad_account
    sent = log.request if log else {}
    return JsonResponse(
        {
            "row": plans.serialize_one(row),
            # What exists is reported as such, with what went wrong after it.
            "problem": problem,
            "account": (account.name or account.platform_account_id) if account else "",
            "campaign_id": row.platform_campaign_id,
            "campaign_action": (sent.get("campaign") or {}).get("action", ""),
            "adsets": (log.result if log else {}).get("adsets", {}),
            "ads": (log.result if log else {}).get("ads", {}),
            "all_adsets": row.pushed_adsets,
            "platform": "google" if push.on_google(row) else "meta",
            # The campaigns just made, so the Linked to cell can name them without a reload.
            "linkOptions": plans.link_options(plan.workspace_id).get(str(account.id), []) if account else [],
            "campaigns": (log.result if log else {}).get("campaigns", {}),
            "noAdsets": push.build(row, user=request.user).no_adsets,
            "manager_url": "https://ads.google.com/aw/campaigns"
            if push.on_google(row)
            else "https://adsmanager.facebook.com/adsmanager/manage/campaigns"
            + (f"?act={account.platform_account_id}" if account else ""),
        }
    )


@login_required
@require_permission("manage_ad_plans")
@require_POST
def plan_row_pull(request: HttpRequest, workspace_id, plan_id, row_id) -> JsonResponse:
    """Take over, for a linked line, what the campaign on Meta now says: budget, flight, language caps."""
    plan, refusal = _editable_plan(request, plan_id)
    if refusal:
        return refusal
    row = get_object_or_404(AdPlanRow.objects.select_related("plan", "ad_account__connection"), id=row_id, plan=plan)
    try:
        changes = push.pull(row)
    except push.PushError as exc:
        return _bad_request({"pull": str(exc)})
    if changes:
        row.save()
    return JsonResponse({"row": plans.serialize_one(row), "changes": changes})


@login_required
@require_permission("manage_ad_plans")
def meta_pages(request: HttpRequest, workspace_id) -> JsonResponse:
    """The Facebook pages that can be advertised for: the agency's, and the signed-in person's own."""
    workspace = request.workspace  # type: ignore[attr-defined]
    return JsonResponse({"pages": connect.reachable_pages(workspace, request.user)})


@login_required
@require_permission("push_ads")
def meta_connect(request: HttpRequest, workspace_id) -> HttpResponse:
    """Send the signed-in person to Meta to connect their own account."""
    workspace = request.workspace  # type: ignore[attr-defined]
    fallback = reverse("ads:plan_list", kwargs={"workspace_id": workspace.id})
    wanted = request.GET.get("next", "")
    # Only back into this workspace's ads pages, never to an address from outside.
    next_url = wanted if wanted.startswith(f"/workspace/{workspace.id}/ads/") else fallback
    return redirect(connect.begin(request, workspace, next_url))


@login_required
def meta_callback(request: HttpRequest) -> HttpResponse:
    """Where Meta sends the person back. Not under a workspace: the address is registered with Meta."""
    try:
        state = connect.read_state(request, request.GET.get("state", ""))
    except connect.ConnectError as exc:
        messages.error(request, str(exc))
        return redirect("/")
    back = state["next"]
    if request.GET.get("error") or not request.GET.get("code"):
        messages.error(request, "Meta was not connected: the login was cancelled or refused.")
        return redirect(back)
    membership = (
        WorkspaceMembership.objects.filter(user_id=str(request.user.pk), workspace_id=state["workspace"])
        .select_related("workspace__organization", "custom_role")
        .first()
    )
    if membership is None or not membership.effective_permissions.get("push_ads", False):
        return HttpResponse(status=403)
    try:
        stored = connect.finish(
            request.user, membership.workspace.organization, request.GET["code"], connect.callback_url(request)
        )
    except (connect.ConnectError, ProviderError) as exc:
        messages.error(request, f"Meta was not connected. {exc}")
        return redirect(back)
    until = f" until {stored.token_expires_at:%d.%m.%Y}" if stored.token_expires_at else ""
    messages.success(
        request,
        f"Your Meta account{' (' + stored.subject_name + ')' if stored.subject_name else ''} is connected{until}.",
    )
    return redirect(back)


@login_required
@require_permission("push_ads")
@require_POST
def meta_disconnect(request: HttpRequest, workspace_id) -> JsonResponse:
    """Forget the signed-in person's own Meta token."""
    own = connect.personal_token(request.user, request.workspace.organization_id)  # type: ignore[attr-defined]
    if own:
        own.delete()
    return JsonResponse({"ok": True})


# ---------------------------------------------------------------------------
# Creatives
# ---------------------------------------------------------------------------


def _get_creative(request: HttpRequest, creative_id) -> AdCreative:
    return get_object_or_404(AdCreative, id=creative_id, workspace=request.workspace)  # type: ignore[attr-defined]


def _get_version(request: HttpRequest, creative_id, version_id) -> AdCreativeVersion:
    return get_object_or_404(AdCreativeVersion, id=version_id, creative=_get_creative(request, creative_id))


@login_required
@require_permission("view_ads")
@require_http_methods(["GET", "POST"])
def creative_list(request: HttpRequest, workspace_id) -> HttpResponse:
    """GET: the workspace's creatives. POST: create one and open it."""
    workspace = request.workspace  # type: ignore[attr-defined]
    can_edit = _can_edit_plans(request)
    form = creatives.AdCreativeForm(request.POST or None)
    if request.method == "POST":
        if not can_edit:
            return HttpResponse(status=403)
        if form.is_valid():
            creative = form.save(commit=False)
            creative.workspace = workspace
            creative.created_by = request.user
            creative.save()
            return redirect("ads:creative_detail", workspace_id=workspace.id, creative_id=creative.id)
    return render(
        request,
        "ads/creative_list.html",
        {"workspace": workspace, "summaries": creatives.summaries(workspace.id), "form": form, "can_edit": can_edit},
    )


def _creative_context(request: HttpRequest, creative: AdCreative, form=None, version_forms=None) -> dict:
    version_forms = version_forms if version_forms is not None else creatives.version_forms(creative)
    for version_form in version_forms:
        version = version_form.instance
        # Where the version stands with the client, for its column's heading.
        version_form.approvals = list(version.approvals.select_related("user"))
        version_form.not_sendable = review.not_sendable(version)
    return {
        "workspace": request.workspace,  # type: ignore[attr-defined]
        "creative": creative,
        "form": form or creatives.AdCreativeForm(instance=creative),
        "version_forms": version_forms,
        "client_contacts": review.client_contacts(request.workspace),  # type: ignore[attr-defined]
        "can_send": any(not version_form.not_sendable for version_form in version_forms),
        "timeline": review.timeline(creative),
        "free_languages": creatives.free_languages(creative),
        "uses": creatives.uses(creative),
        "can_edit": _can_edit_plans(request),
    }


@login_required
@require_permission("view_ads")
@require_http_methods(["GET", "POST"])
def creative_detail(request: HttpRequest, workspace_id, creative_id) -> HttpResponse:
    """One creative: its name and, side by side, its language versions.

    POST saves all of it. The page's other actions (add a language, remove
    one, delete the creative) are buttons of the same form, sent as ``then``:
    what was typed is saved first, so no action throws text away.
    """
    creative = _get_creative(request, creative_id)
    if request.method == "GET":
        return render(request, "ads/creative_detail.html", _creative_context(request, creative))
    if not _can_edit_plans(request):
        return HttpResponse(status=403)

    form = creatives.AdCreativeForm(request.POST, instance=creative)
    version_forms = creatives.version_forms(creative, request.POST, editor=request.user)
    if not (form.is_valid() and all(version_form.is_valid() for version_form in version_forms)):
        context = _creative_context(request, creative, form, version_forms)
        return render(request, "ads/creative_detail.html", context, status=400)
    form.save()
    was_out = {vf.instance.id for vf in version_forms if vf.instance.status in ("in_review", "approved")}
    for version_form in version_forms:
        version_form.save()
    # Saying it plainly: a change has just ended an approval or a round with the client.
    reverted = [
        creatives.language_label(vf.instance.language)
        for vf in version_forms
        if vf.instance.id in was_out and vf.instance.status == "draft"
    ]
    if reverted:
        messages.warning(
            request,
            f"{', '.join(reverted)} changed, so {'it is a draft' if len(reverted) == 1 else 'they are drafts'} again "
            "and must be sent to the client anew.",
        )

    action, _, argument = request.POST.get("then", "").partition(":")
    here = redirect("ads:creative_detail", workspace_id=workspace_id, creative_id=creative.id)
    versions = {str(version.id): version for version in creative.versions.all()}
    if action == "add":
        source = versions.get(request.POST.get("copy_from", ""))
        try:
            added = creatives.add_version(creative, argument, source)
            messages.success(request, f"The {creatives.language_label(added.language)} version was added.")
        except (ValueError, ValidationError) as exc:
            messages.error(request, str(exc))
    elif action == "remove":
        version = versions.get(argument)
        if version:
            label = creatives.language_label(version.language)
            version.delete()
            messages.success(request, f"The {label} version was removed.")
    elif action == "send":
        chosen = [versions[key] for key in request.POST.getlist("send_versions") if key in versions]
        wanted = set(request.POST.getlist("approvers"))
        approvers = [user for user in review.client_contacts(creative.workspace) if str(user.id) in wanted]
        try:
            review.send_to_client(chosen, approvers, request.user, request.POST.get("send_note", ""))
        except review.ReviewError as exc:
            messages.error(request, str(exc))
        else:
            names = ", ".join(user.display_name for user in approvers)
            messages.success(request, f"Sent to {names} for approval. They get an email with a link.")
    elif action == "withdraw":
        version = versions.get(argument)
        try:
            if version:
                review.withdraw(version, request.user)
                messages.success(
                    request, f"The {creatives.language_label(version.language)} version is back with you as a draft."
                )
        except review.ReviewError as exc:
            messages.error(request, str(exc))
    elif action == "comment":
        try:
            review.add_comment(
                creative,
                request.user,
                request.POST.get("comment_body", ""),
                external=request.POST.get("comment_visibility") == "external",
            )
        except review.ReviewError as exc:
            messages.error(request, str(exc))
    elif action == "delete":
        try:
            creative.delete()
        except ProtectedError:
            messages.error(
                request, "This creative is used on plan lines. Take it off those lines first; they are listed below."
            )
            return here
        messages.success(request, f"“{creative.name}” was deleted.")
        return redirect("ads:creative_list", workspace_id=workspace_id)
    else:
        messages.success(request, "Creative saved.")
    return here


def _render_assets(request: HttpRequest, version: AdCreativeVersion, errors: list[str] | None = None) -> HttpResponse:
    return render(
        request,
        "ads/_creative_assets.html",
        {"workspace": request.workspace, "version": version, "can_edit": True, "errors": errors or []},  # type: ignore[attr-defined]
    )


@login_required
@require_permission("manage_ad_plans")
@require_POST
def creative_assets(request: HttpRequest, workspace_id, creative_id, version_id) -> HttpResponse:
    """Add files to a version: uploads, or files already in the media library."""
    workspace = request.workspace  # type: ignore[attr-defined]
    version = _get_version(request, creative_id, version_id)
    errors: list[str] = []
    for uploaded in request.FILES.getlist("files")[:20]:
        try:
            creatives.attach_upload(version, uploaded, request.user)
        except ValidationError as exc:
            errors.append(f"{uploaded.name}: {' '.join(exc.messages)}")
        except OSError:
            # The storage itself refused (a full or unwritable disk): say so
            # at the files instead of failing the page.
            logger.exception("Could not store an uploaded creative file")
            errors.append(f"{uploaded.name}: the file could not be stored on the server.")
    media_ids = request.POST.getlist("media")
    if media_ids:
        try:
            chosen = list(creatives.library_media_by_ids(workspace, media_ids))
        except (ValidationError, ValueError):
            chosen = []
        for media in chosen:
            creatives.attach_media(version, media, request.user)
    return _render_assets(request, version, errors)


@login_required
@require_permission("manage_ad_plans")
@require_POST
def creative_asset_delete(request: HttpRequest, workspace_id, creative_id, version_id, asset_id) -> HttpResponse:
    version = _get_version(request, creative_id, version_id)
    creatives.remove_asset(get_object_or_404(AdCreativeAsset, id=asset_id, version=version), request.user)
    return _render_assets(request, version)


@login_required
@require_permission("manage_ad_plans")
def creative_library(request: HttpRequest, workspace_id, creative_id, version_id) -> HttpResponse:
    """The media library's pictures and videos, to pick from for a version."""
    version = _get_version(request, creative_id, version_id)
    query = request.GET.get("q", "").strip()
    return render(
        request,
        "ads/_creative_library.html",
        {
            "workspace": request.workspace,  # type: ignore[attr-defined]
            "version": version,
            "query": query,
            "media": creatives.library_media(request.workspace, query),  # type: ignore[attr-defined]
        },
    )
