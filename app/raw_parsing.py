from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import xlrd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException

from app.parsing import ValidationIssue, WorkbookError
from app.provider_names import is_non_doctor_label


RAW_HEADER_ALIASES = {
    "treated": {"عولج", "treated"},
    "clinic": {"العيادة", "clinic"},
    "calling": {"النداء", "calling"},
    "entry": {"الدخول", "entry"},
    "exit": {"الخروج", "exit"},
    "reception": {"الاستقبال", "reception", "recepion"},
    "file_number": {"الملف", "file"},
    "patient": {"المريض", "patient"},
}
REQUIRED_RAW_HEADERS = {"treated", "calling", "entry", "exit", "file_number", "patient"}


def _normalized(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _header_field(value: Any) -> str | None:
    parts = [_normalized(part) for part in re.split(r"[\r\n]+", str(value or ""))]
    for field, aliases in RAW_HEADER_ALIASES.items():
        if any(part in aliases for part in parts):
            return field
    return None


@dataclass(frozen=True)
class RawCell:
    value: Any
    coordinate: str
    formula: bool = False


@dataclass
class RawSheet:
    title: str
    rows: list[list[RawCell]]
    date_mode: int | None = None
    epoch: datetime | None = None


@dataclass(frozen=True)
class RawCandidate:
    sheet: str
    row_number: int
    doctor: str
    doctor_order: int
    patient: str
    file_number: str
    visit_date: date
    calling: str
    entry: str
    exit: str
    reception: str
    treated: str
    sort_time: str

    def to_dict(self) -> dict[str, Any]:
        result = dict(self.__dict__)
        result["visit_date"] = self.visit_date.isoformat()
        return result

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "RawCandidate":
        return cls(**{**value, "visit_date": date.fromisoformat(value["visit_date"])})


@dataclass(frozen=True)
class ParsedRawReport:
    sheet: str
    candidates: list[RawCandidate]
    start_date: date
    end_date: date
    warnings: list[str]
    issues: list[ValidationIssue]
    source_row_count: int


class MultipleRawSheetsError(WorkbookError):
    def __init__(self, sheets: list[str]):
        super().__init__("Multiple raw patient-report sheets were found. Select one to continue.")
        self.sheets = sheets


def _load_xls(content: bytes) -> list[RawSheet]:
    try:
        book = xlrd.open_workbook(file_contents=content, on_demand=True)
    except (xlrd.XLRDError, OSError, ValueError, IndexError) as exc:
        raise WorkbookError("The file is not a readable legacy .xls workbook.") from exc
    sheets: list[RawSheet] = []
    try:
        for source in book.sheets():
            rows: list[list[RawCell]] = []
            for row_index in range(source.nrows):
                rows.append([
                    RawCell(source.cell_value(row_index, column_index), f"{get_column_letter(column_index + 1)}{row_index + 1}")
                    for column_index in range(source.ncols)
                ])
            sheets.append(RawSheet(source.name, rows, date_mode=book.datemode))
    finally:
        book.release_resources()
    return sheets


def _load_xlsx(content: bytes) -> list[RawSheet]:
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except (InvalidFileException, OSError, ValueError, KeyError) as exc:
        raise WorkbookError("The file is not a readable .xlsx workbook.") from exc
    sheets: list[RawSheet] = []
    try:
        for source in workbook.worksheets:
            rows = [
                [RawCell(cell.value, cell.coordinate, cell.data_type == "f") for cell in row]
                for row in source.iter_rows()
            ]
            sheets.append(RawSheet(source.title, rows, epoch=workbook.epoch))
    finally:
        workbook.close()
    return sheets


def _load_raw_sheets(content: bytes, filename: str) -> list[RawSheet]:
    suffix = Path(filename).suffix.casefold()
    if suffix == ".xls":
        return _load_xls(content)
    if suffix == ".xlsx":
        return _load_xlsx(content)
    raise WorkbookError("Raw patient reports must be .xls or .xlsx files.")


def _find_header(sheet: RawSheet) -> tuple[int, dict[str, int]] | None:
    for row_index, row in enumerate(sheet.rows[:30]):
        found: dict[str, int] = {}
        for column_index, cell in enumerate(row):
            field = _header_field(cell.value)
            if field and field not in found:
                found[field] = column_index
        if REQUIRED_RAW_HEADERS.issubset(found):
            return row_index, found
    return None


def discover_raw_sheets(content: bytes, filename: str) -> list[str]:
    return [sheet.title for sheet in _load_raw_sheets(content, filename) if _find_header(sheet)]


def _string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _file_number(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else _string(value)
    return _string(value)


def _parse_datetime(value: Any, sheet: RawSheet) -> tuple[datetime | None, str, bool]:
    """Return dated datetime, display time, and whether a nonblank value was malformed."""
    if value in (None, ""):
        return None, "", False
    if isinstance(value, datetime):
        return value, value.strftime("%I:%M %p"), False
    if isinstance(value, date):
        result = datetime.combine(value, time.min)
        return result, result.strftime("%I:%M %p"), False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if sheet.date_mode is not None:
                result = xlrd.xldate_as_datetime(value, sheet.date_mode)
            else:
                result = from_excel(value, sheet.epoch)
            return result, result.strftime("%I:%M %p"), False
        except (ValueError, OverflowError, TypeError):
            return None, "", True
    text = _string(value)
    for fmt in (
        "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M", "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M",
        "%m/%d/%Y %I:%M %p", "%d/%m/%Y %I:%M %p",
    ):
        try:
            result = datetime.strptime(text, fmt)
            return result, result.strftime("%I:%M %p"), False
        except ValueError:
            pass
    for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p"):
        try:
            parsed_time = datetime.strptime(text, fmt)
            return None, parsed_time.strftime("%I:%M %p"), False
        except ValueError:
            pass
    return None, "", True


def _doctor_header(row: list[RawCell], columns: dict[str, int]) -> str | None:
    marker = _normalized(row[columns["file_number"]].value)
    if "doctor name" not in marker and "اسم الطبيب" not in marker:
        return None
    preferred = _string(row[columns["treated"]].value)
    if preferred:
        return preferred
    for index, cell in enumerate(row):
        if index != columns["file_number"] and _string(cell.value):
            return _string(cell.value)
    return None


def _candidate_sort(candidate: RawCandidate) -> tuple[str, int]:
    return candidate.sort_time or "99:99", candidate.row_number


def parse_raw_workbook(content: bytes, filename: str, sheet_name: str | None = None) -> ParsedRawReport:
    sheets = _load_raw_sheets(content, filename)
    matches = [(sheet, _find_header(sheet)) for sheet in sheets]
    matches = [(sheet, header) for sheet, header in matches if header]
    if not matches:
        raise WorkbookError("No sheet contains the required raw patient-report columns.")
    if sheet_name:
        selected = next(((sheet, header) for sheet, header in matches if sheet.title == sheet_name), None)
        if selected is None:
            raise WorkbookError(f"Selected sheet '{sheet_name}' is not a valid raw patient-report sheet.")
    elif len(matches) > 1:
        raise MultipleRawSheetsError([sheet.title for sheet, _ in matches])
    else:
        selected = matches[0]

    sheet, match = selected
    header_row, columns = match
    issues: list[ValidationIssue] = []
    candidates: list[RawCandidate] = []
    doctor = ""
    doctor_order = -1
    source_rows = 0
    excluded_services: dict[str, int] = {}
    event_fields = ("calling", "entry", "exit", "reception")

    for row_index in range(header_row + 1, len(sheet.rows)):
        row = sheet.rows[row_index]
        if len(row) <= max(columns.values()):
            continue
        header_doctor = _doctor_header(row, columns)
        if header_doctor:
            doctor = header_doctor
            doctor_order += 1
            continue
        relevant = [row[columns[field]].value for field in ("patient", "file_number", *event_fields)]
        if all(value in (None, "") for value in relevant):
            continue
        source_rows += 1
        if is_non_doctor_label(doctor):
            excluded_services[doctor] = excluded_services.get(doctor, 0) + 1
            continue
        row_number = row_index + 1
        patient = _string(row[columns["patient"]].value)
        file_number = _file_number(row[columns["file_number"]].value)
        row_has_error = False
        if not doctor:
            issues.append(ValidationIssue(sheet.title, row_number, None, "Patient row has no preceding doctor-name section."))
            row_has_error = True
        if not patient:
            issues.append(ValidationIssue(sheet.title, row_number, row[columns["patient"]].coordinate, "Patient name is required."))
            row_has_error = True
        if not file_number:
            issues.append(ValidationIssue(sheet.title, row_number, row[columns["file_number"]].coordinate, "File number is required."))
            row_has_error = True

        events: dict[str, datetime | None] = {}
        display_times: dict[str, str] = {}
        for field in event_fields:
            column = columns.get(field)
            if column is None:
                events[field], display_times[field] = None, ""
                continue
            cell = row[column]
            if cell.formula:
                issues.append(ValidationIssue(sheet.title, row_number, cell.coordinate, "Formulas are not allowed in raw event fields."))
                events[field], display_times[field] = None, ""
                row_has_error = True
                continue
            parsed, displayed, malformed = _parse_datetime(cell.value, sheet)
            events[field], display_times[field] = parsed, displayed
            if malformed:
                issues.append(ValidationIssue(sheet.title, row_number, cell.coordinate, "Event time is not a valid Excel date/time."))
                row_has_error = True
        visit_event = next((events[field] for field in event_fields if events[field] is not None), None)
        if visit_event is None:
            fallback_column = columns.get("calling", columns["patient"])
            issues.append(ValidationIssue(sheet.title, row_number, row[fallback_column].coordinate, "At least one dated event timestamp is required."))
            row_has_error = True
        if row_has_error:
            continue

        treated = _string(row[columns["treated"]].value)
        calling_sort = events["calling"] or events["entry"] or events["exit"] or events["reception"]
        candidates.append(RawCandidate(
            sheet=sheet.title,
            row_number=row_number,
            doctor=doctor,
            doctor_order=doctor_order,
            patient=patient,
            file_number=file_number,
            visit_date=visit_event.date(),
            calling=display_times["calling"],
            entry=display_times["entry"],
            exit=display_times["exit"],
            reception=display_times["reception"],
            treated=treated,
            sort_time=calling_sort.strftime("%H:%M:%S") if calling_sort else "",
        ))

    if not candidates:
        raise WorkbookError("The selected raw report contains no valid patient rows.", issues)

    deduplicated: dict[tuple[str, date, str], RawCandidate] = {}
    duplicate_count = 0
    for candidate in candidates:
        key = (candidate.doctor, candidate.visit_date, candidate.file_number)
        previous = deduplicated.get(key)
        if previous is not None:
            duplicate_count += 1
            if _candidate_sort(candidate) < _candidate_sort(previous):
                deduplicated[key] = candidate
        else:
            deduplicated[key] = candidate
    unique = sorted(deduplicated.values(), key=lambda item: (item.doctor_order, item.visit_date, item.sort_time, item.row_number))
    warnings: list[str] = []
    if excluded_services:
        labels = ", ".join(f"{name} ({count})" for name, count in excluded_services.items())
        warnings.append(f"Excluded {sum(excluded_services.values())} row(s) from non-doctor service sections / تم استبعاد صفوف أقسام غير الأطباء: {labels}.")
    if duplicate_count:
        warnings.append(f"{duplicate_count} duplicate doctor/date/file appointment row(s) were reduced to one patient candidate.")
    if issues:
        warnings.append(f"{len(issues)} invalid raw value(s) were excluded; review the row-level details below.")
    return ParsedRawReport(
        sheet=sheet.title,
        candidates=unique,
        start_date=min(candidate.visit_date for candidate in unique),
        end_date=max(candidate.visit_date for candidate in unique),
        warnings=warnings,
        issues=issues,
        source_row_count=source_rows,
    )
