"""Ads pages."""

from __future__ import annotations

import json

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from apps.members.decorators import require_permission

from . import plan_import, plans
from .forms import AdPlanForm
from .models import AdAccount, AdConnection, AdPlan, AdPlanPhase, AdPlanRow, AdPlanView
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
    accounts = AdAccount.objects.filter(workspace=workspace).order_by("name")
    rows_url = reverse("ads:plan_rows", kwargs={"workspace_id": workspace.id, "plan_id": plan.id})
    return {
        "workspace": workspace,
        "plan": plan,
        "can_edit": can_edit,
        "can_manage": _can_edit_plans(request),
        "form": AdPlanForm(instance=plan),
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

    form = AdPlanForm(request.POST, instance=plan)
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
