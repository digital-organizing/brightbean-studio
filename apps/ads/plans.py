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

from .models import (
    AdAccount,
    AdCampaign,
    AdCreative,
    AdPlan,
    AdPlanPhase,
    AdPlanRow,
    AdPlanRowCreative,
    AdPlanView,
    SpendSnapshot,
)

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


# The languages a line runs in. On the platform each becomes an ad set of the
# line's campaign. The campaign carries the line's cost as its budget; a
# language's amount is the most its ad set may spend of it, and optional.
LANGUAGES = {"de": "DE", "fr": "FR", "it": "IT", "en": "EN", "rm": "RM"}
_LANGUAGE_LETTERS = {"d": "de", "f": "fr", "i": "it", "e": "en"}
_LANGUAGE_PART = re.compile(r"^([A-Za-z]{1,2})\s*:?\s*(?:([\d'’., ]*\d)\s*(%)?)?$")
_LANGUAGES_HINT = "Write them as DE / FR 2000 / IT (an amount caps that language), or as DE 70% / FR 30%."
CENT = Decimal("0.01")


def _languages(value, plan):
    """ "DE 7000 / FR 2000 / IT 1000" as a list of ``{"code", "amount"}``; "" for none.

    An amount is the most that language may spend of the line's cost; a
    language without one is not capped. A split written in percent ("DE: 70% / FR: 20 / IT: 10", as the spreadsheet plans
    do) comes back as ``{"code", "share"}`` and is turned into amounts by
    ``apply_row_changes``, which knows the line's cost.
    """
    text = "" if value is None else str(value).strip()
    split: list[dict] = []
    percent = False
    # A comma separates languages, except inside a number (10,000).
    for part in filter(None, (piece.strip() for piece in re.split(r"[/;|\n]+|,(?!\d)", text))):
        match = _LANGUAGE_PART.match(part)
        letters = match.group(1).lower() if match else ""
        code = letters if letters in LANGUAGES else _LANGUAGE_LETTERS.get(letters)
        if not match or not code:
            raise ValueError(f"“{part}” is not a language. {_LANGUAGES_HINT}")
        if any(item["code"] == code for item in split):
            raise ValueError(f"{LANGUAGES[code]} is listed twice.")
        number = _amount(MAX_AMOUNT)(match.group(2), plan) if match.group(2) else None
        percent = percent or bool(match.group(3))
        split.append({"code": code, "number": number})
    numbers = [item["number"] for item in split if item["number"] is not None]
    # Numbers that add up to 100 are a split in percent, with or without the sign.
    if numbers and (percent or (sum(numbers) == 100 and len(numbers) == len(split))):
        if len(numbers) != len(split):
            raise ValueError("Give every language a share, or write amounts.")
        if sum(numbers) != 100:
            raise ValueError(f"The shares add up to {sum(numbers).normalize():f}%, not 100%.")
        return [{"code": item["code"], "share": item["number"]} for item in split]
    return [
        {"code": item["code"], "amount": None if item["number"] is None else str(item["number"])} for item in split
    ] or ""


def _plain(number) -> str:
    """7000.00 as "7000", 2499.5 as "2499.50": what the grid's language text holds."""
    amount = Decimal(str(number)).quantize(CENT)
    return str(amount.to_integral_value()) if amount == amount.to_integral_value() else str(amount)


def format_languages(split) -> str:
    """The grid's text for a language split: "DE 7000 / FR 2000 / IT 1000"."""
    parts = []
    for item in split or []:
        label = LANGUAGES[item["code"]]
        if item.get("amount") is not None:
            label += f" {_plain(item['amount'])}"
        elif item.get("share") is not None:
            label += f" {_plain(item['share'])}%"
        parts.append(label)
    return " / ".join(parts)


def split_by_cost(split: list[dict], cost: Decimal | None) -> list[dict]:
    """Turn a split in percent into amounts of ``cost``; without a cost, into languages alone."""
    if not any("share" in item for item in split):
        return split
    return [
        {"code": item["code"], "amount": str((cost * item["share"] / 100).quantize(CENT)) if cost else None}
        for item in split
    ]


_SHARE_IN_TEXT = re.compile(r"\b(DE|FR|IT|EN|RM)\s*:\s*(\d{1,3})\s*%?")
_LETTERS_IN_NAME = re.compile(r"_([dfie]{1,4})$")


def guess_languages(targeting: str, name: str, stated: str = "") -> str:
    """The language split of an imported line, as the grid's text; "" when unclear.

    The spreadsheet plans have no column for it. A plan states the languages
    in a "Sprache" column, writes the split into the targeting
    ("DE: 70% / FR: 20 / IT: 10"), or only ends the line's name in the
    languages' letters ("..._feedads_dfi").
    """
    in_text = " / ".join(f"{code} {share}%" for code, share in _SHARE_IN_TEXT.findall(targeting or ""))
    in_name = _LETTERS_IN_NAME.search(name or "")
    for candidate in (stated, in_text, " / ".join(in_name.group(1)) if in_name else ""):
        try:
            split = _languages(candidate, None)
        except ValueError:
            continue
        if split:
            return format_languages(split)
    return ""


# What a campaign is for, in the platform's own terms: an attribute of the
# line. Meta calls it the objective; on Google Ads the closest thing a campaign
# has is its type.
OBJECTIVES = {
    "OUTCOME_AWARENESS": "Awareness",
    "OUTCOME_TRAFFIC": "Traffic",
    "OUTCOME_ENGAGEMENT": "Engagement",
    "OUTCOME_LEADS": "Leads",
    "OUTCOME_APP_PROMOTION": "App promotion",
    "OUTCOME_SALES": "Sales",
    "SEARCH": "Search (Google)",
    "DISPLAY": "Display (Google)",
    "VIDEO": "Video (YouTube)",
}
GOOGLE_OBJECTIVES = ("SEARCH", "DISPLAY", "VIDEO")
_GOOGLE_WORDS = (
    ("VIDEO", ("youtube", "yt", "video", "instream", "bumper")),
    ("DISPLAY", ("display", "gdn", "banner")),
    ("SEARCH", ("search", "sea", "suche")),
)
# Words in the agency's line names that say what the campaign is for.
_OBJECTIVE_WORDS = (
    ("OUTCOME_LEADS", ("leadads", "leads", "lead")),
    ("OUTCOME_SALES", ("conversions", "conversion", "sales", "spenden")),
    ("OUTCOME_TRAFFIC", ("traffic", "clicks", "linkclicks")),
    ("OUTCOME_ENGAGEMENT", ("engagement", "videoviews", "views")),
    ("OUTCOME_AWARENESS", ("awareness", "reach", "reichweite")),
)


def _objective(value, plan):
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    for code, label in OBJECTIVES.items():
        if text.upper() == code or text.casefold() in (label.casefold(), label.split(" (")[0].casefold()):
            return code
    # The start of a name is enough when it can only mean one ("lea" is Leads).
    starts = [code for code, label in OBJECTIVES.items() if label.casefold().startswith(text.casefold())]
    if len(starts) == 1:
        return starts[0]
    raise ValueError(f"Choose one of {', '.join(OBJECTIVES.values())}.")


def runs_on_meta(publisher: str) -> bool:
    """Whether a line's publisher, as planners write it, is Facebook or Instagram."""
    return bool(re.search(r"facebook|instagram|\bmeta\b|\bfb\b|\big\b", (publisher or "").casefold()))


def runs_on_google(publisher: str) -> bool:
    """Whether a line's publisher, as planners write it, is Google's: Search, Display or YouTube."""
    return bool(re.search(r"google|youtube|\byt\b|\bgdn\b|\bsea\b", (publisher or "").casefold()))


def guess_objective(name: str, publisher: str = "") -> str:
    """The objective a line's name points to ("..._action-conversions_..._leadads_dfi" is Leads); "" when none.

    For a line on Google it is the campaign type, read from the publisher
    first ("YouTube", "Google Display") and then from the name.
    """
    words = set(re.split(r"[^a-z]+", (name or "").casefold()))
    if runs_on_google(publisher):
        named = set(re.split(r"[^a-z]+", publisher.casefold()))
        for said in (named, words):
            guess = next((code for code, hints in _GOOGLE_WORDS if said & set(hints)), "")
            if guess:
                return guess
        return ""
    return next((code for code, hints in _OBJECTIVE_WORDS if words & set(hints)), "")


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
    "languages": _languages,
    "objective": _objective,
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

    if settings.get("languages"):
        # After the cost, so "DE 70% / FR 30%" is split over the cost sent with it.
        settings["languages"] = split_by_cost(settings["languages"], row.budget)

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
    "languages": "Languages",
    "objective": "Objective",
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
    """Copy a plan with its lines, for a budget variant or the next phase.

    The copy's lines use the same creatives as the original's: a creative
    approved once is not approved again for a variant.
    """
    rows = list(plan.rows.all())
    links = list(AdPlanRowCreative.objects.filter(row__plan=plan))
    new_row_ids: dict[uuid.UUID, uuid.UUID] = {}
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
        old_id = row.pk
        row.pk = new_row_ids[old_id] = uuid.uuid4()
        row._state.adding = True
        row.plan = copy
        row.phase_id = new_phase_ids.get(row.phase_id)
    AdPlanRow.objects.bulk_create(rows)
    for link in links:
        link.pk = uuid.uuid4()
        link._state.adding = True
        link.row_id = new_row_ids[link.row_id]
    AdPlanRowCreative.objects.bulk_create(links)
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


def campaign_ids(row: AdPlanRow) -> list[str]:
    """The campaigns a line stands for: the one it is linked to, and one per language where a push made those.

    The pushed ones only count while the line is linked to one of them: a line
    that was pointed at another campaign by hand stands for that one alone.
    """
    if not row.platform_campaign_id:
        return []
    pushed = [campaign_id for campaign_id in (row.pushed_campaigns or {}).values() if campaign_id]
    if row.platform_campaign_id not in pushed:
        return [row.platform_campaign_id]
    return [row.platform_campaign_id] + [
        campaign_id for campaign_id in pushed if campaign_id != row.platform_campaign_id
    ]


def actual_delivery(rows: list[AdPlanRow]) -> dict:
    """Actual delivery per linked row id. Unlinked rows are absent, not zero."""
    linked = [r for r in rows if r.ad_account_id and r.platform_campaign_id]
    if not linked:
        return {}
    delivery = (
        SpendSnapshot.objects.filter(
            ad_account_id__in={r.ad_account_id for r in linked},
            platform_campaign_id__in={cid for r in linked for cid in campaign_ids(r)},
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
            total = Actual()
            for campaign_id in campaign_ids(row):
                total.add(by_campaign.get((row.ad_account_id, campaign_id), Actual()))
            result[row.id] = total
    return result


def row_link(row: AdPlanRow) -> str:
    if not row.platform_campaign_id:
        return ""
    return f"{row.platform_campaign_id}/{row.platform_adset_id}" if row.platform_adset_id else row.platform_campaign_id


def _number(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def names_in_text(text: str) -> list[str]:
    """The creatives a plan's "Sujets" cell names: "Keyvisual, Snippets" is two."""
    parts = re.split(r"[,;/+&\n]|\bund\b|\band\b|\bet\b", text or "")
    names: list[str] = []
    for part in (piece.strip() for piece in parts):
        if part and section_key(part) not in {section_key(name) for name in names}:
            names.append(part[:200])
    return names


_REVIEW_ORDER = ["draft", "changes_requested", "in_review", "approved"]


def linked_creatives(rows: list[AdPlanRow]) -> dict[uuid.UUID, list[dict]]:
    """Per line, the creatives it uses and the languages each one lacks for it.

    A line that runs in DE, FR and IT needs every creative in those three
    languages, unless the creative has a version for all languages.
    """
    links = (
        AdPlanRowCreative.objects.filter(row__in=rows).select_related("creative").prefetch_related("creative__versions")
    )
    wanted = {row.id: [item["code"] for item in (row.settings or {}).get("languages") or []] for row in rows}
    result: dict[uuid.UUID, list[dict]] = {}
    for link in links:
        versions = {version.language: version.status for version in link.creative.versions.all()}
        codes = [code for code in wanted.get(link.row_id, []) if not link.languages or code in link.languages]
        missing = (
            [] if "" in versions else [LANGUAGES.get(code, code.upper()) for code in codes if code not in versions]
        )
        # Where the versions this line runs stand with the client: the least
        # far along decides, since the line needs all of them.
        used = (
            [versions[""]]
            if "" in versions
            else [versions[c] for c in codes if c in versions] or list(versions.values())
        )
        state = min(used, key=_REVIEW_ORDER.index) if used else "draft"
        result.setdefault(link.row_id, []).append(
            {
                "id": str(link.creative_id),
                "name": link.creative.name,
                "missing": missing,
                "empty": not versions,
                "state": state,
            }
        )
    return result


@transaction.atomic
def set_row_creatives(row: AdPlanRow, creative_ids: list) -> None:
    """Make ``creative_ids`` the creatives of the line, in that order."""
    try:
        ids = [uuid.UUID(str(creative_id)) for creative_id in creative_ids]
    except (TypeError, ValueError) as exc:
        raise RowError({"creatives": "Unknown creative."}) from exc
    known = set(AdCreative.objects.filter(workspace_id=row.plan.workspace_id, id__in=ids).values_list("id", flat=True))
    if len(set(ids)) != len(ids) or set(ids) != known:
        raise RowError({"creatives": "One of these creatives no longer exists; reload the page."})
    existing = {link.creative_id: link for link in row.creative_links.all()}
    AdPlanRowCreative.objects.filter(row=row).exclude(creative_id__in=ids).delete()
    for position, creative_id in enumerate(ids):
        link = existing.get(creative_id)
        if link is None:
            AdPlanRowCreative.objects.create(row=row, creative_id=creative_id, position=position)
        elif link.position != position:
            link.position = position
            link.save(update_fields=["position"])


def serialize_row(row: AdPlanRow, actual: Actual | None, creatives: list[dict] | None = None) -> dict:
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
        # How many campaigns the line stands for, where a push made one per language.
        "linked_campaigns": len(campaign_ids(row)),
        "notes": row.notes,
        "creatives": creatives or [],
    }
    data.update({field: settings.get(field, "") for field in SETTINGS_FIELDS})
    data["languages"] = format_languages(settings.get("languages"))
    # The same, for the panel that edits it: one entry per ad set.
    data["language_split"] = [
        {"code": item["code"], "amount": None if item.get("amount") is None else float(item["amount"])}
        for item in settings.get("languages") or []
    ]
    return data


def serialize_one(row: AdPlanRow) -> dict:
    return serialize_many([row])[0]


def serialize_many(rows: list[AdPlanRow]) -> list[dict]:
    actuals = actual_delivery(rows)
    creatives = linked_creatives(rows)
    return [serialize_row(row, actuals.get(row.id), creatives.get(row.id)) for row in rows]


def ordered_rows(plan: AdPlan) -> list[AdPlanRow]:
    """The plan's lines in display order: by phase, lines without a phase last."""
    phase_order: dict[uuid.UUID | None, int] = {phase.id: index for index, phase in enumerate(plan.phases.all())}
    return sorted(plan.rows.all(), key=lambda row: (phase_order.get(row.phase_id, len(phase_order)), row.position))


def serialize_rows(plan: AdPlan) -> list[dict]:
    return serialize_many(ordered_rows(plan))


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
    campaigns = {(r.ad_account_id, cid) for r in rows if r.ad_account_id for cid in campaign_ids(r)}
    if not campaigns:
        return {}
    whole = {
        (r.ad_account_id, cid) for r in rows if r.ad_account_id and not r.platform_adset_id for cid in campaign_ids(r)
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
    "objective",
    "languages",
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
            "start_date", "end_date", "volume", "planned_cpm", "budget", "languages", "section", "notes",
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
        "columns": ["publisher", "start_date", "end_date", "budget", "creative", "objective", "languages", "ad_account", "link", "actual"],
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
