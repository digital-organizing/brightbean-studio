"""Media plans: validation of grid edits, and planned versus actual."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Sum

from .models import AdAccount, AdCampaign, AdPlan, AdPlanPhase, AdPlanRow, AdPlanView, SpendSnapshot

# Suggestions offered by the grid; both columns accept any text.
PUBLISHER_SUGGESTIONS = ["Facebook/Instagram", "YouTube", "Google", "TikTok", "LinkedIn", "Goldbach", "Teads"]
KPI_SUGGESTIONS = ["CPM", "Reach", "CPC", "Clicks", "CPV", "Video Views", "CPE", "CPA"]

MAX_AMOUNT = Decimal("999999999999.99")
MAX_CPM = Decimal("99999999.99")
THOUSAND = Decimal(1000)


class RowError(ValueError):
    """A grid edit that cannot be applied. ``errors`` maps field name to message."""

    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))


# ---------------------------------------------------------------------------
# Field parsing
# ---------------------------------------------------------------------------


def _text(max_length: int | None = None):
    def parse(value, plan):
        text = "" if value is None else str(value).strip()
        if max_length and len(text) > max_length:
            raise ValueError(f"At most {max_length} characters.")
        return text

    return parse


_DMY = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")


def _date(value, plan):
    """ISO from the grid's date editor, or 11.08.2025 as pasted from a spreadsheet."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        dmy = _DMY.match(text)
        if dmy:
            return dt.date(int(dmy.group(3)), int(dmy.group(2)), int(dmy.group(1)))
        # A pasted datetime ("2025-08-11 00:00:00") counts as its date.
        return dt.date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError("Use a date such as 2025-08-11 or 11.08.2025.") from exc


def _amount(maximum: Decimal):
    def parse(value, plan):
        if value in (None, ""):
            return None
        # Tolerate what a spreadsheet paste brings along: 10'000.00, 10,000.00.
        text = re.sub(r"[\s'’,]", "", str(value))
        try:
            amount = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError("Enter an amount.") from exc
        if not amount.is_finite() or amount < 0 or amount > maximum:
            raise ValueError("Enter an amount of zero or more.")
        return amount.quantize(Decimal("0.01"))

    return parse


def _ad_account(value, plan):
    if value in (None, ""):
        return None
    try:
        # Only this workspace's accounts: the id comes from the browser.
        return AdAccount.objects.get(id=value, workspace_id=plan.workspace_id)
    except (AdAccount.DoesNotExist, ValidationError, ValueError, TypeError) as exc:
        raise ValueError("Unknown ad account.") from exc


def _phase(value, plan):
    if value in (None, ""):
        return None
    try:
        # Only this plan's phases: the id comes from the browser.
        return AdPlanPhase.objects.get(id=value, plan=plan)
    except (AdPlanPhase.DoesNotExist, ValidationError, ValueError, TypeError) as exc:
        raise ValueError("Unknown phase.") from exc


MODEL_FIELDS = {
    "phase": _phase,
    "section": _text(200),
    "name": _text(500),
    "publisher": _text(100),
    "start_date": _date,
    "end_date": _date,
    "planned_cpm": _amount(MAX_CPM),
    "budget": _amount(MAX_AMOUNT),
    "ad_account": _ad_account,
    "notes": _text(),
}
# The descriptive columns of the plan, stored in ``AdPlanRow.settings``.
SETTINGS_FIELDS = {
    "kpi": _text(100),
    "position": _text(200),
    "targeting": _text(2000),
    "format": _text(200),
    "creative": _text(500),
}


def split_link(link: str) -> tuple[str, str]:
    """``"campaign"`` or ``"campaign/adset"`` -> (campaign id, ad set id)."""
    campaign_id, _, adset_id = (link or "").partition("/")
    return campaign_id.strip(), adset_id.strip()


def _apply_link(row: AdPlanRow, value) -> None:
    """Point the line at an existing campaign or ad set and adopt what it says.

    Linking is how an already-running campaign enters a plan, so blank cells
    are filled from the platform: nobody should retype a name the studio
    already knows. Cells the planner has filled are left alone.
    """
    campaign_id, adset_id = split_link("" if value is None else str(value))
    if not campaign_id:
        row.platform_campaign_id = row.platform_adset_id = ""
        return
    if row.ad_account is None:
        raise ValueError("Choose an ad account for this line first.")

    campaign = AdCampaign.objects.filter(ad_account=row.ad_account, platform_campaign_id=campaign_id).first()
    spend = SpendSnapshot.objects.filter(ad_account=row.ad_account, platform_campaign_id=campaign_id)
    if adset_id:
        spend = spend.filter(platform_adset_id=adset_id)
    seen = spend.aggregate(campaign=Max("campaign_name"), adset=Max("adset_name"))
    if (campaign is None and seen["campaign"] is None) or (adset_id and seen["adset"] is None):
        raise ValueError("This campaign or ad set is not known for the line's ad account.")

    row.platform_campaign_id, row.platform_adset_id = campaign_id, adset_id
    if not row.name:
        row.name = (seen["adset"] if adset_id else "") or (campaign.name if campaign else "") or seen["campaign"] or ""
    if campaign:
        if row.start_date is None and campaign.start_time:
            row.start_date = campaign.start_time.date()
        if row.end_date is None and campaign.stop_time:
            row.end_date = campaign.stop_time.date()


def _apply_volume(row: AdPlanRow, value, plan: AdPlan) -> None:
    """Planned impressions are not stored; entering them sets the cost from the CPM."""
    volume = _amount(MAX_AMOUNT * THOUSAND)(value, plan)
    if volume is None:
        return
    if not row.planned_cpm:
        raise ValueError("Enter a CPM first: cost is volume × CPM ÷ 1000.")
    cost = (volume * row.planned_cpm / THOUSAND).quantize(Decimal("0.01"))
    if cost > MAX_AMOUNT:
        raise ValueError("This volume is too large.")
    row.budget = cost


def section_key(name: str) -> str:
    """What makes two section names the same heading: letters and digits, ignoring case.

    "Zielgruppen-Kampagne" and "Zielgruppen Kampagne" are one section to a
    planner; as two strings they became two headings.
    """
    return re.sub(r"[\W_]+", "", name.casefold())


def existing_section(row: AdPlanRow, *, own_phase_only: bool = False) -> str:
    """The spelling to store for the section just set on ``row``.

    A name that only differs from an existing section by case, spaces or
    punctuation joins that section instead of starting a second one: first one
    in the line's own phase, otherwise one elsewhere in the plan, so the same
    section is spelled the same in every phase. A spelling that exists exactly
    is kept as chosen.

    A line moved to another phase keeps its section; ``own_phase_only`` then
    only looks for that section under another spelling in the new phase.
    """
    name = row.section
    if not name:
        return name
    others = AdPlanRow.objects.filter(plan_id=row.plan_id).exclude(section="")
    if row.pk:
        others = others.exclude(pk=row.pk)
    in_phase = list(others.filter(phase_id=row.phase_id).order_by("position").values_list("section", flat=True))
    if name in in_phase:
        return name
    key = section_key(name)
    everywhere = [] if own_phase_only else others.order_by("position").values_list("section", flat=True)
    for candidates in (in_phase, everywhere):
        for candidate in candidates:
            if section_key(candidate) == key:
                return candidate
    return name


@transaction.atomic
def set_section(plan: AdPlan, row_ids: list, name) -> list[AdPlanRow]:
    """Give several lines one section, spelled exactly as given.

    This is how a section is renamed or two spellings of it are merged, so the
    name is not matched against existing ones: the planner is choosing it.
    """
    try:
        section = _text(200)(name, plan)
        ids = [uuid.UUID(str(row_id)) for row_id in row_ids]
    except (TypeError, ValueError) as exc:
        raise RowError({"section": "The section could not be changed; reload the page."}) from exc
    rows = list(plan.rows.filter(id__in=ids))
    if not rows or len(rows) != len(set(ids)):
        raise RowError({"section": "Some of these lines no longer exist; reload the page."})
    for row in rows:
        row.section = section
    AdPlanRow.objects.bulk_update(rows, ["section"])
    return rows


def planned_volume(row: AdPlanRow) -> Decimal | None:
    """Planned impressions: cost / CPM × 1000."""
    if row.budget is None or not row.planned_cpm:
        return None
    return row.budget / row.planned_cpm * THOUSAND


def apply_row_changes(row: AdPlanRow, data: dict) -> None:
    """Validate ``data`` (field -> raw value from the grid) and set it on ``row``.

    Raises ``RowError`` naming every bad field; the row must then not be saved.
    Unknown fields are an error rather than ignored, so a typo in the grid's
    column config cannot silently drop edits.
    """
    plan = row.plan
    errors: dict[str, str] = {}
    settings = dict(row.settings or {})

    for field, raw in data.items():
        try:
            if field in MODEL_FIELDS:
                setattr(row, field, MODEL_FIELDS[field](raw, plan))
            elif field in SETTINGS_FIELDS:
                settings[field] = SETTINGS_FIELDS[field](raw, plan)
            elif field not in ("link", "volume"):
                errors[field] = "This field cannot be edited."
        except ValueError as exc:
            errors[field] = str(exc)

    # After the plain fields, so a link or volume sent together with the ad
    # account or CPM it depends on sees the new value.
    if "ad_account" in data and "link" not in data and "ad_account" not in errors:
        # Another account's campaign ids mean nothing here.
        row.platform_campaign_id = row.platform_adset_id = ""
    for field, apply in (("link", lambda v: _apply_link(row, v)), ("volume", lambda v: _apply_volume(row, v, plan))):
        # A pasted line brings volume and cost together; the cost is the figure
        # the client signed off, so it is kept rather than recomputed.
        if field == "volume" and data.get("budget") not in (None, ""):
            continue
        if field in data:
            try:
                apply(data[field])
            except ValueError as exc:
                errors[field] = str(exc)

    if "section" in data and "section" not in errors:
        row.section = existing_section(row)
    elif "phase" in data and "phase" not in errors:
        row.section = existing_section(row, own_phase_only=True)

    if not errors and row.start_date and row.end_date and row.end_date < row.start_date:
        errors["start_date" if "start_date" in data and "end_date" not in data else "end_date"] = (
            "The end date is before the start date."
        )
    if errors:
        raise RowError(errors)
    row.settings = {key: value for key, value in settings.items() if value not in ("", None)}


def create_row(plan: AdPlan, data: dict | None = None) -> AdPlanRow:
    """Append a line to a phase.

    The phase is the one named in ``data``, else the plan's last. The line
    takes the phase's dates (the plan's, when the phase has none) and the
    section of the line above it in that phase, so adding the next line of a
    block needs no retyping.
    """
    data = dict(data or {})
    row = AdPlanRow(plan=plan)
    if "phase" in data:
        apply_row_changes(row, {"phase": data.pop("phase")})
    else:
        row.phase = plan.phases.last()

    last_overall = plan.rows.order_by("-position").first()
    above = plan.rows.filter(phase=row.phase).order_by("-position").first()
    row.position = last_overall.position + 1 if last_overall else 0
    row.section = above.section if above else ""
    row.start_date = (row.phase.start_date if row.phase else None) or plan.start_date
    row.end_date = (row.phase.end_date if row.phase else None) or plan.end_date
    apply_row_changes(row, data)
    row.save()
    return row


# ---------------------------------------------------------------------------
# Phases
# ---------------------------------------------------------------------------

PHASE_FIELDS = {"name": _text(200), "start_date": _date, "end_date": _date, "budget": _amount(MAX_AMOUNT)}


def apply_phase_changes(phase: AdPlanPhase, data: dict) -> None:
    """Validate and set ``data`` on a phase. Raises ``RowError``; then do not save."""
    errors: dict[str, str] = {}
    for field, raw in data.items():
        if field not in PHASE_FIELDS:
            errors[field] = "This field cannot be edited."
            continue
        try:
            setattr(phase, field, PHASE_FIELDS[field](raw, phase.plan))
        except ValueError as exc:
            errors[field] = str(exc)
    if "name" not in errors and not phase.name:
        errors["name"] = "A phase needs a name."
    if not errors and phase.start_date and phase.end_date and phase.end_date < phase.start_date:
        errors["end_date"] = "The end date is before the start date."
    if errors:
        raise RowError(errors)


def create_phase(plan: AdPlan, data: dict) -> AdPlanPhase:
    last = plan.phases.last()
    phase = AdPlanPhase(plan=plan, position=last.position + 1 if last else 0)
    apply_phase_changes(phase, data)
    phase.save()
    return phase


@transaction.atomic
def reorder_phases(plan: AdPlan, ordered_ids: list[str]) -> None:
    phases = {str(phase.id): phase for phase in plan.phases.all()}
    if sorted(phases) != sorted(str(i) for i in ordered_ids):
        raise RowError({"order": "The order does not match the plan's phases; reload the page."})
    for position, phase_id in enumerate(ordered_ids):
        phases[str(phase_id)].position = position
    AdPlanPhase.objects.bulk_update(phases.values(), ["position"])


def serialize_phase(phase: AdPlanPhase) -> dict:
    return {
        "id": str(phase.id),
        "name": phase.name,
        "start_date": phase.start_date.isoformat() if phase.start_date else "",
        "end_date": phase.end_date.isoformat() if phase.end_date else "",
        "budget": None if phase.budget is None else float(phase.budget),
    }


def serialize_phases(plan: AdPlan) -> list[dict]:
    return [serialize_phase(phase) for phase in plan.phases.all()]


MAX_ROWS_PER_REQUEST = 300


@transaction.atomic
def create_rows(plan: AdPlan, items: list) -> list[AdPlanRow]:
    """Append several lines at once, all or none.

    Used for a pasted block: half a block is worse than none, so one refused
    line refuses them all, and the message says which line it was.
    """
    if not items or len(items) > MAX_ROWS_PER_REQUEST:
        raise RowError({"rows": f"Between 1 and {MAX_ROWS_PER_REQUEST} lines can be added at once."})
    rows = []
    for number, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise RowError({"rows": f"Line {number} is not readable."})
        try:
            rows.append(create_row(plan, item))
        except RowError as exc:
            raise RowError({name: f"Line {number}: {message}" for name, message in exc.errors.items()}) from exc
    return rows


# Column names as the grid shows them, for messages about a pasted block.
FIELD_TITLES = {
    "phase": "Phase",
    "section": "Section",
    "name": "Name",
    "kpi": "KPI",
    "publisher": "Publisher",
    "position": "Position",
    "targeting": "Targeting",
    "format": "Format",
    "creative": "Creative",
    "start_date": "Start",
    "end_date": "End",
    "volume": "Volume",
    "planned_cpm": "CPM",
    "budget": "Cost",
    "ad_account": "Ad account",
    "link": "Linked to",
    "notes": "Notes",
}


@transaction.atomic
def apply_paste(plan: AdPlan, updates: list, creates: list) -> tuple[list[AdPlanRow], list[AdPlanRow]]:
    """Apply a pasted block as one action: every row is stored, or none is.

    ``updates`` are the existing lines the block lands on (``{"id", "change"}``),
    ``creates`` the lines it adds, both in clipboard order. A refusal names the
    clipboard row and the column, because that is where the planner will look
    for the mistake: in the sheet they copied from.
    """
    total = len(updates) + len(creates)
    if not total or total > MAX_ROWS_PER_REQUEST:
        raise RowError({"rows": f"Between 1 and {MAX_ROWS_PER_REQUEST} rows can be pasted at once."})

    def located(number: int, errors: dict[str, str]) -> RowError:
        return RowError(
            {name: f"Row {number}, {FIELD_TITLES.get(name, name)}: {message}" for name, message in errors.items()}
        )

    ids = []
    for number, item in enumerate(updates, start=1):
        try:
            ids.append(uuid.UUID(str(item["id"])))
        except (KeyError, TypeError, ValueError) as exc:
            raise RowError({"rows": f"Row {number} is not readable."}) from exc
        if not isinstance(item.get("change"), dict):
            raise RowError({"rows": f"Row {number} is not readable."})
    existing = {row.id: row for row in plan.rows.select_related("plan", "ad_account", "phase").filter(id__in=ids)}

    updated = []
    for number, (row_id, item) in enumerate(zip(ids, updates, strict=True), start=1):
        row = existing.get(row_id)
        if row is None:
            raise RowError({"rows": f"Row {number}: the line it would replace no longer exists. Reload the plan."})
        try:
            apply_row_changes(row, item["change"])
        except RowError as exc:
            raise located(number, exc.errors) from exc
        row.save()
        updated.append(row)

    created = []
    for number, item in enumerate(creates, start=len(updates) + 1):
        if not isinstance(item, dict):
            raise RowError({"rows": f"Row {number} is not readable."})
        try:
            created.append(create_row(plan, item))
        except RowError as exc:
            raise located(number, exc.errors) from exc
    return updated, created


@transaction.atomic
def reorder_rows(plan: AdPlan, ordered_ids: list[str]) -> None:
    """Set line positions from the grid's order. Ids not in the plan are an error."""
    rows = {str(row.id): row for row in plan.rows.all()}
    if sorted(rows) != sorted(str(i) for i in ordered_ids):
        raise RowError({"order": "The order does not match the plan's lines; reload the page."})
    for position, row_id in enumerate(ordered_ids):
        rows[str(row_id)].position = position
    AdPlanRow.objects.bulk_update(rows.values(), ["position"])


@transaction.atomic
def duplicate_plan(plan: AdPlan, user=None) -> AdPlan:
    """Copy a plan with its lines, for a budget variant or the next phase."""
    rows = list(plan.rows.all())
    phases = list(plan.phases.all())
    copy = AdPlan.objects.create(
        workspace=plan.workspace,
        name=f"{plan.name} (copy)"[:200],
        goal=plan.goal,
        currency=plan.currency,
        total_budget=plan.total_budget,
        vat_rate=plan.vat_rate,
        start_date=plan.start_date,
        end_date=plan.end_date,
        created_by=user,
    )
    new_phase_ids: dict[uuid.UUID | None, uuid.UUID] = {}
    for phase in phases:
        old_id = phase.pk
        phase.pk = new_phase_ids[old_id] = uuid.uuid4()
        phase._state.adding = True
        phase.plan = copy
    AdPlanPhase.objects.bulk_create(phases)
    for row in rows:
        row.pk = uuid.uuid4()
        row._state.adding = True
        row.plan = copy
        row.phase_id = new_phase_ids.get(row.phase_id)
    AdPlanRow.objects.bulk_create(rows)
    return copy


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass
class Actual:
    spend: Decimal = Decimal("0")
    impressions: int = 0
    link_clicks: int = 0

    def add(self, other: Actual) -> None:
        self.spend += other.spend
        self.impressions += other.impressions
        self.link_clicks += other.link_clicks


def actual_delivery(rows: list[AdPlanRow]) -> dict:
    """Actual delivery per linked row id. Unlinked rows are absent, not zero."""
    linked = [r for r in rows if r.ad_account_id and r.platform_campaign_id]
    if not linked:
        return {}
    delivery = (
        SpendSnapshot.objects.filter(
            ad_account_id__in={r.ad_account_id for r in linked},
            platform_campaign_id__in={r.platform_campaign_id for r in linked},
        )
        .values("ad_account_id", "platform_campaign_id", "platform_adset_id")
        .annotate(spend=Sum("spend"), impressions=Sum("impressions"), link_clicks=Sum("link_clicks"))
    )
    by_adset: dict = {}
    by_campaign: dict = {}
    for d in delivery:
        actual = Actual(d["spend"] or Decimal("0"), d["impressions"] or 0, d["link_clicks"] or 0)
        by_adset[(d["ad_account_id"], d["platform_campaign_id"], d["platform_adset_id"])] = actual
        by_campaign.setdefault((d["ad_account_id"], d["platform_campaign_id"]), Actual()).add(actual)

    result = {}
    for row in linked:
        if row.platform_adset_id:
            key = (row.ad_account_id, row.platform_campaign_id, row.platform_adset_id)
            result[row.id] = by_adset.get(key, Actual())
        else:
            result[row.id] = by_campaign.get((row.ad_account_id, row.platform_campaign_id), Actual())
    return result


def row_link(row: AdPlanRow) -> str:
    if not row.platform_campaign_id:
        return ""
    return f"{row.platform_campaign_id}/{row.platform_adset_id}" if row.platform_adset_id else row.platform_campaign_id


def _number(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def serialize_row(row: AdPlanRow, actual: Actual | None) -> dict:
    settings = row.settings or {}
    data = {
        "id": str(row.id),
        "phase": str(row.phase_id) if row.phase_id else "",
        "section": row.section,
        "name": row.name,
        "publisher": row.publisher,
        "start_date": row.start_date.isoformat() if row.start_date else "",
        "end_date": row.end_date.isoformat() if row.end_date else "",
        "volume": _number(planned_volume(row)),
        "planned_cpm": _number(row.planned_cpm),
        "budget": _number(row.budget),
        "actual": _number(actual.spend) if actual else None,
        "actual_impressions": actual.impressions if actual else None,
        "actual_link_clicks": actual.link_clicks if actual else None,
        "ad_account": str(row.ad_account_id) if row.ad_account_id else "",
        "link": row_link(row),
        "notes": row.notes,
    }
    data.update({field: settings.get(field, "") for field in SETTINGS_FIELDS})
    return data


def serialize_one(row: AdPlanRow) -> dict:
    return serialize_row(row, actual_delivery([row]).get(row.id))


def serialize_many(rows: list[AdPlanRow]) -> list[dict]:
    actuals = actual_delivery(rows)
    return [serialize_row(row, actuals.get(row.id)) for row in rows]


def ordered_rows(plan: AdPlan) -> list[AdPlanRow]:
    """The plan's lines in display order: by phase, lines without a phase last."""
    phase_order: dict[uuid.UUID | None, int] = {phase.id: index for index, phase in enumerate(plan.phases.all())}
    return sorted(plan.rows.all(), key=lambda row: (phase_order.get(row.phase_id, len(phase_order)), row.position))


def serialize_rows(plan: AdPlan) -> list[dict]:
    rows = ordered_rows(plan)
    actuals = actual_delivery(rows)
    return [serialize_row(row, actuals.get(row.id)) for row in rows]


def link_options(workspace_id) -> dict[str, list[dict]]:
    """Campaigns and ad sets a line can be linked to, per ad account id.

    Ad sets are only known through the delivery they produced, so an ad set
    that never delivered is not offered; its campaign is.
    """
    options: dict[str, list[dict]] = {}
    for account in AdAccount.objects.filter(workspace_id=workspace_id):
        campaigns: dict[str, str] = {
            c.platform_campaign_id: c.name or c.platform_campaign_id
            for c in AdCampaign.objects.filter(ad_account=account).order_by("-start_time")
        }
        adsets_by_campaign: dict[str, list[dict]] = {}
        for a in (
            SpendSnapshot.objects.filter(ad_account=account)
            .values("platform_campaign_id", "platform_adset_id")
            .annotate(campaign=Max("campaign_name"), adset=Max("adset_name"))
            .order_by("adset")
        ):
            campaign_label = campaigns.setdefault(a["platform_campaign_id"], a["campaign"] or a["platform_campaign_id"])
            adsets_by_campaign.setdefault(a["platform_campaign_id"], []).append(
                {
                    "value": f"{a['platform_campaign_id']}/{a['platform_adset_id']}",
                    "label": f"{campaign_label} › {a['adset'] or a['platform_adset_id']}",
                }
            )
        merged: list[dict] = []
        for campaign_id, label in campaigns.items():
            merged.append({"value": campaign_id, "label": f"{label} (whole campaign)"})
            merged.extend(adsets_by_campaign.get(campaign_id, []))
        options[str(account.id)] = merged
    return options


def plan_summaries(workspace_id, *, include_archived: bool = False) -> list[dict]:
    """Every plan of the workspace with its planned and actual totals."""
    plans = AdPlan.objects.for_workspace(workspace_id).prefetch_related("rows")
    if not include_archived:
        plans = plans.filter(is_archived=False)
    summaries = []
    for plan in plans:
        rows = list(plan.rows.all())
        actuals = actual_delivery(rows)
        summaries.append(
            {
                "plan": plan,
                "row_count": len(rows),
                "planned": sum((r.budget or Decimal("0") for r in rows), Decimal("0")),
                "actual": sum((a.spend for a in actuals.values()), Decimal("0")),
                "has_actual": bool(actuals),
            }
        )
    return summaries


# ---------------------------------------------------------------------------
# Spend over time
# ---------------------------------------------------------------------------

MAX_CHART_DAYS = 1100
UNPHASED = ""


def _span(start: dt.date | None, end: dt.date | None) -> tuple[dt.date, dt.date] | None:
    return (start, end) if start and end and end >= start else None


def _spread(series: dict, span: tuple[dt.date, dt.date], amount: Decimal) -> None:
    """Add ``amount`` to ``series`` as an even daily rate across ``span`` (inclusive)."""
    days = (span[1] - span[0]).days + 1
    per_day = amount / days
    for offset in range(days):
        day = span[0] + dt.timedelta(days=offset)
        series[day] = series.get(day, Decimal("0")) + per_day


def _actual_by_day(rows: list[AdPlanRow]) -> dict:
    """Actual spend per day across the plan's linked lines, each ad set counted once."""
    campaigns = {(r.ad_account_id, r.platform_campaign_id) for r in rows if r.ad_account_id and r.platform_campaign_id}
    if not campaigns:
        return {}
    whole = {
        (r.ad_account_id, r.platform_campaign_id)
        for r in rows
        if r.ad_account_id and r.platform_campaign_id and not r.platform_adset_id
    }
    adsets = {
        (r.ad_account_id, r.platform_campaign_id, r.platform_adset_id)
        for r in rows
        if r.ad_account_id and r.platform_adset_id
    }
    by_day: dict = {}
    for account, campaign, adset, day, spend in (
        SpendSnapshot.objects.filter(
            ad_account_id__in={account for account, _ in campaigns},
            platform_campaign_id__in={campaign for _, campaign in campaigns},
        )
        .values_list("ad_account_id", "platform_campaign_id", "platform_adset_id", "date")
        .annotate(total=Sum("spend"))
    ):
        # A line linked to the whole campaign already covers its ad sets, so a
        # second line linked to one of them must not add that ad set again.
        if (account, campaign) in whole or (account, campaign, adset) in adsets:
            by_day[day] = by_day.get(day, Decimal("0")) + spend
    return by_day


def spend_over_time(plan: AdPlan) -> dict:
    """Average planned spend per day, by phase, with actual spend alongside.

    A line's cost is spread evenly over its flight. For a phase with a budget,
    what its lines do not yet use is spread over the phase's own dates as "not
    yet allocated". What the plan's budget holds beyond all phases is spread
    over the plan's dates. A line falls back on its phase's dates, then the
    plan's; anything still undated cannot be drawn and is counted instead.
    """
    phases = list(plan.phases.all())
    rows = list(plan.rows.all())
    plan_span = _span(plan.start_date, plan.end_date)
    phase_span = {phase.id: _span(phase.start_date, phase.end_date) for phase in phases}

    allocated: dict = {phase.id: {} for phase in phases}
    allocated[UNPHASED] = {}
    planned: dict = {}
    line_spans: dict = {}
    undated = 0

    for row in rows:
        key = row.phase_id or UNPHASED
        amount = row.budget or Decimal("0")
        planned[key] = planned.get(key, Decimal("0")) + amount
        fallback = (phase_span.get(row.phase_id) if row.phase_id else None) or (None, None)
        span = (
            _span(row.start_date, row.end_date)
            or _span(row.start_date or fallback[0], row.end_date or fallback[1])
            or plan_span
        )
        if span is None:
            undated += 1 if amount else 0
            continue
        line_spans.setdefault(key, []).append(span)
        if amount:
            _spread(allocated[key], span, amount)

    unallocated: dict = {}
    committed = planned.get(UNPHASED, Decimal("0"))
    for phase in phases:
        used = planned.get(phase.id, Decimal("0"))
        committed += max(phase.budget, used) if phase.budget is not None else used
        rest = (phase.budget or Decimal("0")) - used
        if rest <= 0:
            continue
        spans = line_spans.get(phase.id, [])
        span = phase_span[phase.id] or ((min(s[0] for s in spans), max(s[1] for s in spans)) if spans else plan_span)
        if span is None:
            undated += 1
            continue
        unallocated[phase.id] = {}
        _spread(unallocated[phase.id], span, rest)

    plan_rest: dict = {}
    remainder = (plan.total_budget or Decimal("0")) - committed
    if remainder > 0 and plan_span:
        _spread(plan_rest, plan_span, remainder)

    actual = _actual_by_day(rows)
    # Actual days count towards the range too: spend outside the planned
    # flight is exactly what the comparison is there to show.
    every = [*allocated.values(), *unallocated.values(), plan_rest, actual]
    days = sorted({day for series in every for day in series})
    if not days:
        return {"labels": [], "phases": [], "plan_rest": None, "actual": None, "undated": undated, "truncated": False}
    first, last = days[0], days[-1]
    truncated = (last - first).days + 1 > MAX_CHART_DAYS
    if truncated:
        last = first + dt.timedelta(days=MAX_CHART_DAYS - 1)
    labels = [first + dt.timedelta(days=offset) for offset in range((last - first).days + 1)]

    def values(series: dict) -> list[float]:
        return [round(float(series.get(day, 0)), 2) for day in labels]

    out_phases = [
        {
            "id": str(phase.id),
            "name": phase.name,
            "allocated": values(allocated[phase.id]),
            "unallocated": values(unallocated[phase.id]) if phase.id in unallocated else None,
        }
        for phase in phases
        if allocated[phase.id] or phase.id in unallocated
    ]
    if allocated[UNPHASED]:
        out_phases.append({"id": "", "name": "No phase", "allocated": values(allocated[UNPHASED]), "unallocated": None})
    return {
        "labels": [day.isoformat() for day in labels],
        "phases": out_phases,
        "plan_rest": values(plan_rest) if plan_rest else None,
        "actual": values(actual) if actual else None,
        "undated": undated,
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# Views: which columns the grid shows
# ---------------------------------------------------------------------------

# Every column a view can show or hide, in grid order. The name is not listed:
# it is always shown, because a line without its name cannot be read.
VIEW_COLUMNS = [
    "kpi",
    "publisher",
    "position",
    "targeting",
    "format",
    "creative",
    "start_date",
    "end_date",
    "volume",
    "planned_cpm",
    "budget",
    "actual",
    "spent_share",
    "actual_impressions",
    "actual_cpm",
    "actual_link_clicks",
    "ad_account",
    "link",
    "section",
    "notes",
]

# Views every workspace has. Planning is the spreadsheet plan; Reporting puts
# planned cost next to what was delivered; Linking is for connecting lines to
# campaigns on the platform.
BUILTIN_VIEWS: list[dict[str, Any]] = [
    {
        "id": "planning",
        "name": "Planning",
        "columns": [
            "kpi", "publisher", "position", "targeting", "format", "creative",
            "start_date", "end_date", "volume", "planned_cpm", "budget", "section", "notes",
        ],
    },
    {
        "id": "reporting",
        "name": "Reporting",
        "columns": [
            "start_date", "end_date", "budget",
            "actual", "spent_share", "actual_impressions", "actual_cpm", "actual_link_clicks",
        ],
    },
    {
        "id": "linking",
        "name": "Linking",
        "columns": ["publisher", "start_date", "end_date", "budget", "ad_account", "link", "actual"],
    },
    {"id": "all", "name": "All columns", "columns": list(VIEW_COLUMNS)},
]  # fmt: skip

MAX_SAVED_VIEWS = 30


def serialize_view(view: AdPlanView) -> dict:
    # Columns the grid no longer has are dropped rather than breaking the view.
    return {"id": str(view.id), "name": view.name, "columns": [c for c in view.columns if c in VIEW_COLUMNS]}


def saved_views(workspace_id) -> list[dict]:
    return [serialize_view(view) for view in AdPlanView.objects.for_workspace(workspace_id)]


def save_view(workspace, data: dict, user=None) -> AdPlanView:
    """Create a saved view, or replace the columns of the one with the same name."""
    errors: dict[str, str] = {}
    name = str(data.get("name") or "").strip()
    columns = data.get("columns")
    if not name:
        errors["name"] = "Give the view a name."
    elif len(name) > 60:
        errors["name"] = "At most 60 characters."
    elif name.lower() in {view["name"].lower() for view in BUILTIN_VIEWS}:
        errors["name"] = "This name belongs to a built-in view."
    if not isinstance(columns, list) or any(column not in VIEW_COLUMNS for column in columns):
        errors["columns"] = "Unknown column."
    if errors:
        raise RowError(errors)

    existing = AdPlanView.objects.for_workspace(workspace.id).filter(name__iexact=name).first()
    if existing is None and AdPlanView.objects.for_workspace(workspace.id).count() >= MAX_SAVED_VIEWS:
        raise RowError({"name": f"A workspace can keep {MAX_SAVED_VIEWS} saved views; delete one first."})
    # Stored in grid order, whatever order the boxes were ticked in.
    ordered = [column for column in VIEW_COLUMNS if column in (columns or [])]
    if existing:
        existing.columns = ordered
        existing.save(update_fields=["columns"])
        return existing
    return AdPlanView.objects.create(workspace=workspace, name=name, columns=ordered, created_by=user)
