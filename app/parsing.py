from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.criteria import legacy_criteria, normalize_criterion_alias
from app.provider_names import is_non_doctor_label


CORE_ALIASES = {
    "audit_date": {"التاريخ", "date", "audit date"},
    "doctor": {"الطبيب", "doctor", "doctor name"},
    "file_number": {"رقم الملف", "file number", "file #", "file no"},
}
CORE_LOOKUP = {
    normalize_criterion_alias(alias): field_name
    for field_name, aliases in CORE_ALIASES.items() for alias in aliases
}


def normalize_header(value: Any) -> str:
    return normalize_criterion_alias(value)


@dataclass(frozen=True)
class AuditRow:
    sheet: str
    row_number: int
    audit_date: date
    doctor: str
    file_number: str
    progress: bool | None
    consent: bool | None
    plan: bool | None
    answers: dict[str, bool | None] = field(default_factory=dict)

    def value(self, criterion_id: str) -> bool | None:
        if criterion_id in self.answers:
            return self.answers[criterion_id]
        if criterion_id in {"progress", "consent", "plan"}:
            return getattr(self, criterion_id)
        raise KeyError(criterion_id)


@dataclass(frozen=True)
class ValidationIssue:
    sheet: str
    row: int | None
    column: str | None
    message: str


@dataclass(frozen=True)
class ParsedAudit:
    sheet: str
    rows: list[AuditRow]
    start_date: date
    end_date: date
    warnings: list[str]
    criteria: list[dict[str, Any]] = field(default_factory=legacy_criteria)


class WorkbookError(ValueError):
    def __init__(self, message: str, issues: list[ValidationIssue] | None = None):
        super().__init__(message)
        self.issues = issues or []


class MultipleSheetsError(WorkbookError):
    def __init__(self, sheets: list[str]):
        super().__init__("Multiple audit sheets were found. Select one to continue.")
        self.sheets = sheets


def _criterion_lookup(criteria: list[dict[str, Any]]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for criterion in criteria:
        aliases = [criterion.get("label_en", ""), criterion.get("label_ar", ""), *criterion.get("aliases", [])]
        for alias in aliases:
            normalized = normalize_header(alias)
            if normalized:
                lookup[normalized] = criterion["id"]
    return lookup


def _metadata_columns(workbook, criteria: list[dict[str, Any]]) -> dict[int, str]:
    if "_audit_metadata" not in workbook.sheetnames:
        return {}
    sheet = workbook["_audit_metadata"]
    if sheet["A1"].value != "audit-messenger-metadata-v2":
        return {}
    active_ids = {item["id"] for item in criteria}
    mapping: dict[int, str] = {}
    for criterion_id, column_number in sheet.iter_rows(min_row=3, max_col=2, values_only=True):
        if criterion_id in active_ids and isinstance(column_number, int) and 1 <= column_number <= 500:
            mapping[column_number] = criterion_id
    return mapping


def _header_map(ws, criteria: list[dict[str, Any]], metadata_columns: dict[int, str] | None = None):
    criterion_lookup = _criterion_lookup(criteria)
    metadata_columns = metadata_columns or {}
    for row_number in range(1, min(ws.max_row, 20) + 1):
        core: dict[str, int] = {}
        criterion_columns: dict[str, int] = {}
        for column_number, cell in enumerate(ws[row_number], 1):
            normalized = normalize_header(cell.value)
            core_field = CORE_LOOKUP.get(normalized)
            if core_field and core_field not in core:
                core[core_field] = column_number
            criterion_id = metadata_columns.get(column_number) or criterion_lookup.get(normalized)
            if criterion_id and criterion_id not in criterion_columns:
                criterion_columns[criterion_id] = column_number
        if all(field_name in core for field_name in CORE_ALIASES) and criterion_columns:
            return row_number, core, criterion_columns
    return None


def _load(content: bytes):
    try:
        return load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except (InvalidFileException, OSError, ValueError, KeyError) as exc:
        raise WorkbookError("The file is not a readable .xlsx workbook.") from exc


def discover_audit_sheets(content: bytes, criteria: list[dict[str, Any]] | None = None) -> list[str]:
    criteria = criteria or legacy_criteria()
    workbook = _load(content)
    try:
        metadata = _metadata_columns(workbook, criteria)
        return [
            ws.title for ws in workbook.worksheets
            if ws.title != "_audit_metadata" and _header_map(ws, criteria, metadata)
        ]
    finally:
        workbook.close()


def _parse_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        value = value.strip()
        for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                pass
    raise ValueError("must be a valid date")


def _parse_status(value: Any) -> bool | None:
    if value is True or value is False:
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().casefold().replace(" ", "")
        if normalized in {"true", "yes", "1", "نعم"}:
            return True
        if normalized in {"false", "no", "0", "لا"}:
            return False
        if normalized in {"n/a", "na", "غيرمنطبق", "لاينطبق"}:
            return None
    raise ValueError("must be TRUE, FALSE, or N/A")


def _parse_file_number(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise ValueError("is required")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("must be a whole number or text identifier")
        return str(int(value))
    if isinstance(value, int):
        return str(value)
    text = str(value).strip()
    if not text:
        raise ValueError("is required")
    return text


def parse_workbook(content: bytes, sheet_name: str | None = None, criteria: list[dict[str, Any]] | None = None) -> ParsedAudit:
    criteria = criteria or legacy_criteria()
    criteria_by_id = {item["id"]: item for item in criteria}
    workbook = _load(content)
    try:
        metadata = _metadata_columns(workbook, criteria)
        candidates = {
            ws.title: _header_map(ws, criteria, metadata)
            for ws in workbook.worksheets if ws.title != "_audit_metadata"
        }
        candidates = {name: match for name, match in candidates.items() if match}
        if not candidates:
            raise WorkbookError("No sheet contains the required date, doctor, file number, and a recognized audit column.")
        if sheet_name:
            if sheet_name not in candidates:
                raise WorkbookError(f"Selected sheet '{sheet_name}' is not a valid audit sheet.")
        elif len(candidates) > 1:
            raise MultipleSheetsError(list(candidates))
        else:
            sheet_name = next(iter(candidates))

        ws = workbook[sheet_name]
        header_row, core_columns, criterion_columns = candidates[sheet_name]
        present_criteria = [item for item in criteria if item["id"] in criterion_columns]
        rows: list[AuditRow] = []
        issues: list[ValidationIssue] = []
        duplicate_keys: set[tuple[Any, ...]] = set()
        seen_keys: set[tuple[Any, ...]] = set()
        all_columns = {**core_columns, **criterion_columns}
        excluded_services: dict[str, int] = {}
        for row_number, worksheet_row in enumerate(ws.iter_rows(min_row=header_row + 1), start=header_row + 1):
            cells = {name: worksheet_row[column - 1] for name, column in all_columns.items()}
            values = {name: cell.value for name, cell in cells.items()}
            if all(value is None or value == "" for value in values.values()):
                continue
            doctor_label = str(values["doctor"] or "").strip()
            if is_non_doctor_label(doctor_label):
                excluded_services[doctor_label] = excluded_services.get(doctor_label, 0) + 1
                continue
            for cell in cells.values():
                if cell.data_type == "f":
                    issues.append(ValidationIssue(ws.title, row_number, cell.coordinate, "Formulas are not allowed in audit fields."))
            try:
                audit_date = _parse_date(values["audit_date"])
            except ValueError as exc:
                issues.append(ValidationIssue(ws.title, row_number, cells["audit_date"].coordinate, str(exc)))
                audit_date = None
            doctor = str(values["doctor"] or "").strip()
            if not doctor:
                issues.append(ValidationIssue(ws.title, row_number, cells["doctor"].coordinate, "Doctor name is required."))
            try:
                file_number = _parse_file_number(values["file_number"])
            except ValueError as exc:
                issues.append(ValidationIssue(ws.title, row_number, cells["file_number"].coordinate, str(exc)))
                file_number = ""
            statuses: dict[str, bool | None] = {}
            for criterion_id in criterion_columns:
                try:
                    statuses[criterion_id] = _parse_status(values[criterion_id])
                except ValueError as exc:
                    label = criteria_by_id[criterion_id].get("label_en", criterion_id)
                    issues.append(ValidationIssue(ws.title, row_number, cells[criterion_id].coordinate, f"{label} {exc}"))
            no_formula = not any(cell.data_type == "f" for cell in cells.values())
            if audit_date and doctor and file_number and len(statuses) == len(criterion_columns) and no_formula:
                row = AuditRow(
                    sheet=ws.title, row_number=row_number, audit_date=audit_date,
                    doctor=doctor, file_number=file_number,
                    progress=statuses.get("progress"), consent=statuses.get("consent"),
                    plan=statuses.get("plan"), answers=statuses,
                )
                rows.append(row)
                key = (audit_date, doctor, file_number, tuple(statuses.items()))
                if key in seen_keys:
                    duplicate_keys.add(key)
                seen_keys.add(key)
        if issues:
            raise WorkbookError(f"The workbook contains {len(issues)} validation error(s).", issues)
        if not rows:
            raise WorkbookError("The selected sheet contains no audit rows.")
        warnings: list[str] = []
        if excluded_services:
            labels = ", ".join(f"{name} ({count})" for name, count in excluded_services.items())
            warnings.append(f"Excluded {sum(excluded_services.values())} non-doctor service row(s) / تم استبعاد صفوف أقسام غير الأطباء: {labels}.")
        if duplicate_keys:
            warnings.append(f"{len(duplicate_keys)} exact duplicate audit row(s) were detected; repeated file/date bullets will be deduplicated.")
        return ParsedAudit(
            sheet=ws.title, rows=rows,
            start_date=min(row.audit_date for row in rows),
            end_date=max(row.audit_date for row in rows), warnings=warnings,
            criteria=present_criteria,
        )
    finally:
        workbook.close()
