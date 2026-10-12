"""Import the agency's spreadsheet media plans (.xlsx).

A plan sheet has no fixed cell positions, only a shape:

    Kunde: / Kampagne: / Laufzeit: / Budget: / Ziel:      label in A, value in B
    Phase 2                                               heading, alone in its row
    Keyvisual                                             heading directly above a table
    Name | KPI | Publisher | ... | CPM | Kosten           table header
    <lines>
    Total: / MwSt: / inkl. MwSt:                          totals

A heading directly above a table header is a section; any other heading is a
phase. Columns are found by their header text, so a sheet with an extra
"Sprache" column or a missing one still reads. Each sheet is one plan: the
agency keeps budget variants as sheets of the same file.

Parsing and creating are separate steps so the result can be shown, and
checked against the sheet's own total, before anything is stored.
"""

from __future__ import annotations

import datetime as dt
import re
import zipfile
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation

from django.db import transaction

from . import plans
from .models import AdPlan, AdPlanPhase

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_SHEETS = 30
MAX_ROWS = 3000
MAX_COLUMNS = 60

# Header text (lowercased) -> what the column holds.
HEADER_FIELDS = {
    "name": "name",
    "kpi": "kpi",
    "publisher": "publisher",
    "position": "position",
    "targeting": "targeting",
    "sprache": "language",
    "sprachen": "language",
    "language": "language",
    "languages": "language",
    "format": "format",
    "sujets": "creative",
    "sujet": "creative",
    "creative": "creative",
    "startdatum": "start_date",
    "start": "start_date",
    "enddatum": "end_date",
    "ende": "end_date",
    "end": "end_date",
    "volumen": "volume",
    "volume": "volume",
    "cpm": "planned_cpm",
    "tkp": "planned_cpm",
    "kosten": "budget",
    "cost": "budget",
}
# Unit prices that are not per thousand impressions. The grid's volume is
# cost / CPM × 1000, so these must not land in the CPM column.
OTHER_PRICE_HEADERS = ("cpc", "cpv", "cpe", "cpa", "cpl")

META_LABELS = {"kunde": "client", "kampagne": "campaign", "laufzeit": "period", "budget": "budget", "ziel": "goal"}

_PERIOD = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})?\s*[-–]\s*(\d{1,2})\.(\d{1,2})\.(\d{4})")


class PlanImportError(ValueError):
    """The file cannot be read as a media plan. The message is shown to the user."""


@dataclass
class ParsedLine:
    phase: str = ""
    section: str = ""
    # Field -> value, already in the form ``plans.apply_row_changes`` takes.
    fields: dict = field(default_factory=dict)


@dataclass
class ParsedSheet:
    title: str
    name: str = ""
    client: str = ""
    goal: str = ""
    budget: str = ""
    vat_rate: str = ""
    start_date: str = ""
    end_date: str = ""
    # Remarks in the sheet's header block that have no field of their own
    # ("inkl. MwSt" beside the budget, a list of cantons), one per line.
    notes: str = ""
    phases: list[str] = field(default_factory=list)
    lines: list[ParsedLine] = field(default_factory=list)
    # The sheet's own "Total:" and the sum of the lines read, for comparison.
    sheet_total: str = ""
    lines_total: str = "0.00"

    @property
    def totals_match(self) -> bool | None:
        """None when the sheet states no total to compare with."""
        if not self.sheet_total:
            return None
        return abs(Decimal(self.sheet_total) - Decimal(self.lines_total)) < Decimal("0.5")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> ParsedSheet:
        lines = [ParsedLine(**line) for line in data.get("lines", [])]
        return cls(**{**data, "lines": lines})


# ---------------------------------------------------------------------------
# Cell helpers
# ---------------------------------------------------------------------------


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _decimal(value) -> Decimal | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = Decimal(re.sub(r"[\s'’,]", "", str(value)))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _money(value) -> str:
    number = _decimal(value)
    return "" if number is None or number < 0 else str(number.quantize(Decimal("0.01")))


def _date(value) -> str:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = _text(value)
    if not text:
        return ""
    try:
        return plans._date(text, None).isoformat()
    except ValueError:
        return ""


def _is_header(cells: dict[int, object]) -> bool:
    labels = {_text(v).lower() for v in cells.values()}
    return "name" in labels and bool(labels & {"publisher", "kosten", "kpi", "cost"})


def _is_totals(cells: dict[int, object]) -> bool:
    return any(isinstance(v, str) and v.strip().lower().startswith(("total", "mwst", "inkl")) for v in cells.values())


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_workbook(file) -> list[ParsedSheet]:
    """Read every visible sheet that holds a plan. Raises ``PlanImportError``."""
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    size = getattr(file, "size", None)
    if size is not None and size > MAX_FILE_BYTES:
        raise PlanImportError("The file is larger than 5 MB.")
    try:
        # data_only: the plans are full of formulas (volume, totals); read the
        # values Excel last calculated, not the formula text.
        workbook = load_workbook(file, data_only=True, read_only=True)
    except (InvalidFileException, zipfile.BadZipFile, KeyError, OSError, ValueError) as exc:
        raise PlanImportError("This is not an Excel file (.xlsx) the importer can read.") from exc

    sheets = []
    try:
        for worksheet in workbook.worksheets[:MAX_SHEETS]:
            if worksheet.sheet_state != "visible":
                continue
            sheet = _parse_sheet(worksheet)
            if sheet.lines:
                sheets.append(sheet)
    finally:
        workbook.close()
    if not sheets:
        raise PlanImportError(
            'No media plan found: no sheet has a table with a "Name" and a "Publisher" or "Kosten" column.'
        )

    # One sheet is the plan; several are variants and need telling apart.
    for sheet in sheets:
        campaign = sheet.name
        sheet.name = (
            (f"{campaign} – {sheet.title}" if campaign else sheet.title) if len(sheets) > 1 else campaign or sheet.title
        )
    return sheets


def _rows(worksheet) -> list[dict[int, object]]:
    """The sheet as a list of {column index: value}, empty cells left out."""
    rows = []
    for row in worksheet.iter_rows(max_row=MAX_ROWS, max_col=MAX_COLUMNS, values_only=True):
        rows.append({index: value for index, value in enumerate(row) if value is not None and _text(value) != ""})
    return rows


def _parse_sheet(worksheet) -> ParsedSheet:
    sheet = ParsedSheet(title=worksheet.title)
    rows = _rows(worksheet)

    columns: dict[int, str] = {}  # column index -> field, for the current table
    note_columns: set[int] = set()
    other_price: dict[int, str] = {}
    phase = section = ""
    in_table = False
    seen_table = False
    lines_total = Decimal("0")

    for index, cells in enumerate(rows):
        if not cells:
            continue

        if _is_header(cells):
            columns, other_price = {}, {}
            for column in sorted(cells):
                label = _text(cells[column]).lower()
                if HEADER_FIELDS.get(label) in columns.values():
                    # A second "Kosten" starts the reporting block beside the
                    # plan. Actual delivery is read from the platform instead.
                    break
                if label in HEADER_FIELDS:
                    columns[column] = HEADER_FIELDS[label]
                elif label in OTHER_PRICE_HEADERS:
                    other_price[column] = label.upper()
            # Unlabelled cells next to the table are the planner's remarks.
            note_columns = set(range(max(columns) + 1, MAX_COLUMNS)) - set(cells)
            in_table = seen_table = True
            continue

        # Only below a table: "inkl. MwSt" beside the budget in the header
        # block is a remark, not the totals.
        if seen_table and _is_totals(cells):
            _read_totals(sheet, cells)
            in_table = False
            continue

        if list(cells) == [0] and isinstance(cells[0], str):
            # A heading. Directly above a table it names a section of the
            # current phase; anywhere else it opens a new phase.
            following = next((r for r in rows[index + 1 :] if r), {})
            if _is_header(following):
                section = cells[0].strip()
            else:
                phase, section = cells[0].strip(), ""
                if phase not in sheet.phases:
                    sheet.phases.append(phase)
            in_table = False
            continue

        if not seen_table:
            _read_meta(sheet, cells)
            continue
        if not in_table or not any(column in columns for column in cells):
            continue

        line = _read_line(cells, columns, note_columns, other_price)
        line.phase, line.section = phase, section
        sheet.lines.append(line)
        lines_total += _decimal(line.fields.get("budget")) or Decimal("0")

    sheet.lines_total = str(lines_total.quantize(Decimal("0.01")))
    if not sheet.phases:
        # No heading stands above the tables' own headings ("Testphase",
        # "Welle 2" each directly over a table): then those are the plan's
        # phases, which is what a plan is budgeted and reported by.
        for line in sheet.lines:
            line.phase, line.section = line.section, ""
            if line.phase and line.phase not in sheet.phases:
                sheet.phases.append(line.phase)
    if not (sheet.start_date and sheet.end_date):
        starts = sorted(line.fields["start_date"] for line in sheet.lines if line.fields.get("start_date"))
        ends = sorted(line.fields["end_date"] for line in sheet.lines if line.fields.get("end_date"))
        sheet.start_date = sheet.start_date or (starts[0] if starts else "")
        sheet.end_date = sheet.end_date or (ends[-1] if ends else "")
    return sheet


def _read_meta(sheet: ParsedSheet, cells: dict[int, object]) -> None:
    """A ``Label: | value`` row of the sheet's header block."""
    label = _text(cells.get(0)).rstrip(":").lower()
    kind = META_LABELS.get(label)
    value = cells.get(1)
    # What stands beside the value, or in a row that is no known field, is
    # kept as a remark on the plan rather than dropped.
    known = kind is not None and value is not None
    remark = "; ".join(_text(cells[column]) for column in sorted(cells) if column > 1 or not known)
    if remark:
        remark = f"{_text(cells[0]).rstrip(':')}: {remark}" if known else remark
        # "Kantonstargeting:" and its list on the next row are one remark.
        joiner = " " if sheet.notes.endswith(":") else "\n"
        sheet.notes = joiner.join(filter(None, [sheet.notes, remark]))
    if not known:
        return
    if kind == "client":
        sheet.client = _text(value)
    elif kind == "campaign":
        sheet.name = _text(value)[:200]
    elif kind == "goal":
        sheet.goal = _text(value)[:500]
    elif kind == "budget":
        sheet.budget = _money(value)
    elif kind == "period":
        match = _PERIOD.search(_text(value))
        if match:
            d1, m1, y1, d2, m2, y2 = match.groups()
            try:
                end = dt.date(int(y2), int(m2), int(d2))
                # "11.08. - 28.09.2025": the first date borrows the year.
                start = dt.date(int(y1 or y2), int(m1), int(d1))
                if start > end and not y1:
                    start = start.replace(year=start.year - 1)
            except ValueError:
                return
            sheet.start_date, sheet.end_date = start.isoformat(), end.isoformat()


def _read_totals(sheet: ParsedSheet, cells: dict[int, object]) -> None:
    for column, value in cells.items():
        if not isinstance(value, str):
            continue
        label = value.strip().lower()
        number = _decimal(cells.get(column + 1))
        if number is None:
            continue
        if label.startswith("total"):
            sheet.sheet_total = str(number.quantize(Decimal("0.01")))
        elif label.startswith("mwst"):
            # Stored as a fraction in the sheets (0.081), as a percentage here.
            sheet.vat_rate = str((number * 100 if number < 1 else number).quantize(Decimal("0.01")))


def _read_line(cells, columns, note_columns, other_price) -> ParsedLine:
    fields: dict = {}
    notes: list[str] = []
    volume = None
    language = ""

    for column, value in cells.items():
        kind = columns.get(column)
        if kind in ("start_date", "end_date"):
            fields[kind] = _date(value)
        elif kind in ("planned_cpm", "budget"):
            fields[kind] = _money(value)
        elif kind == "volume":
            volume = _decimal(value)
        elif kind == "language":
            language = _text(value)
        elif kind:
            fields[kind] = _text(value)
        elif column in other_price:
            notes.append(f"{other_price[column]}: {_text(value)}")
        elif column in note_columns:
            notes.append(_text(value))

    # An objective is the platform's term; a line booked with a display network has none.
    if plans.runs_on_meta(fields.get("publisher", "")) or plans.runs_on_google(fields.get("publisher", "")):
        fields["objective"] = plans.guess_objective(fields.get("name", ""), fields.get("publisher", ""))
    fields["languages"] = plans.guess_languages(fields.get("targeting", ""), fields.get("name", ""), language)
    if language and not fields["languages"]:
        # Not a split the grid's language column can hold: kept as the planner wrote it.
        fields["targeting"] = "\n".join(filter(None, [fields.get("targeting", ""), f"Sprache: {language}"]))
    cpm = _decimal(fields.get("planned_cpm"))
    if not fields.get("budget") and volume and cpm:
        fields["budget"] = str((volume * cpm / 1000).quantize(Decimal("0.01")))
    if notes:
        fields["notes"] = "\n".join(notes)
    return ParsedLine(fields={key: value for key, value in fields.items() if value != ""})


# ---------------------------------------------------------------------------
# Creating
# ---------------------------------------------------------------------------


@transaction.atomic
def create_plan(workspace, sheet: ParsedSheet, *, currency: str, user=None) -> AdPlan:
    """Store one parsed sheet as a plan with its phases and lines."""
    plan = AdPlan.objects.create(
        workspace=workspace,
        name=(sheet.name or sheet.title or "Imported plan")[:200],
        goal=sheet.goal,
        notes=sheet.notes,
        currency=currency,
        total_budget=_decimal(sheet.budget),
        vat_rate=_decimal(sheet.vat_rate),
        start_date=dt.date.fromisoformat(sheet.start_date) if sheet.start_date else None,
        end_date=dt.date.fromisoformat(sheet.end_date) if sheet.end_date else None,
        created_by=user,
    )

    phases: dict[str, AdPlanPhase] = {}
    for position, name in enumerate(sheet.phases):
        own = [line.fields for line in sheet.lines if line.phase == name]
        # Plans carry leftover template rows without a cost and with old dates;
        # only lines that are actually planned say when the phase runs.
        own = [f for f in own if f.get("budget")] or own
        starts = sorted(f["start_date"] for f in own if f.get("start_date"))
        ends = sorted(f["end_date"] for f in own if f.get("end_date"))
        start = dt.date.fromisoformat(starts[0]) if starts else None
        end = dt.date.fromisoformat(ends[-1]) if ends else None
        if start and end and end < start:
            end = None
        phases[name] = AdPlanPhase.objects.create(
            plan=plan, name=name[:200], position=position, start_date=start, end_date=end
        )

    for line in sheet.lines:
        # Every cell is named, empty or not, so nothing is inherited from the
        # plan or the line above: the import is the sheet, not a guess at it.
        data = {name: "" for name in ("start_date", "end_date")}
        data.update(line.fields)
        data["phase"] = str(phases[line.phase].id) if line.phase in phases else ""
        data["section"] = line.section
        _create_line(plan, data)
    return plan


def _create_line(plan: AdPlan, data: dict) -> None:
    """Create a line, giving up cells the grid would refuse rather than the whole line."""
    while True:
        try:
            plans.create_row(plan, data)
            return
        except plans.RowError as exc:
            refused = [name for name in exc.errors if data.get(name) not in (None, "")]
            if not refused:
                raise
            # Keep what was refused readable in the notes instead of dropping it,
            # and send the cell as empty so nothing is inherited in its place.
            kept = "; ".join(f"{name}: {data[name]}" for name in refused)
            data.update({name: "" for name in refused})
            data["notes"] = "\n".join(filter(None, [data.get("notes", ""), f"Not imported ({kept})"]))
