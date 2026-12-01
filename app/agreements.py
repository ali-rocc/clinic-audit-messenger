"""Agreement parsing and messages. Source data is never persisted."""
from __future__ import annotations

import io
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zipfile import BadZipFile

from openpyxl import load_workbook

from app.directory import Doctor, DoctorDirectory, normalize_doctor_name
from app.messaging import GeneratedMessage, GenerationResult, load_template
from app.parsing import ValidationIssue, WorkbookError


CLINIC_NAME = "Clinic Team"
HEADERS = ("File No.", "Patient Name", "Doctor", "Remained")


@dataclass(frozen=True)
class AgreementRow:
    row_number: int
    file_number: str
    patient_name: str
    doctor: str
    remained: Decimal


@dataclass(frozen=True)
class ParsedAgreements:
    sheet: str
    rows: list[AgreementRow]
    excluded_count: int
    warnings: list[str]


@dataclass(frozen=True)
class AgreementGroup:
    key: str
    source_name: str
    doctor: Doctor | None
    rows: list[AgreementRow]

    @property
    def display_name(self) -> str:
        return self.doctor.salutation if self.doctor else self.source_name


def default_report_date(filename: str = "") -> date:
    match = re.fullmatch(r"agreements_(\d{8})\.xlsx", filename, re.IGNORECASE)
    if match:
        try:
            return datetime.strptime(match[1], "%Y%m%d").date()
        except ValueError:
            pass
    return datetime.now(timezone(timedelta(hours=3))).date()


def _header(value) -> str:
    return re.sub(r"[\s.]+", "", str(value or "")).casefold()


def _columns(ws):
    expected = {_header(label): label for label in HEADERS}
    for cells in ws.iter_rows(max_row=min(ws.max_row or 0, 20)):
        found = defaultdict(list)
        for index, cell in enumerate(cells):
            if cell.data_type != "f" and _header(cell.value) in expected:
                found[expected[_header(cell.value)]].append(index)
        if all(label in found for label in HEADERS):
            if any(len(indices) != 1 for indices in found.values()):
                raise WorkbookError(f"Sheet '{ws.title}' contains duplicate agreement headers.")
            return cells[0].row, {label: indices[0] for label, indices in found.items()}
    return None


def _load(content):
    try:
        return load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except (BadZipFile, OSError, ValueError, KeyError) as exc:
        raise WorkbookError("The file is not a readable .xlsx workbook.") from exc


def discover_agreement_sheets(content: bytes) -> list[str]:
    workbook = _load(content)
    try:
        sheets = [ws.title for ws in workbook.worksheets if _columns(ws)]
        if not sheets:
            raise WorkbookError("No sheet contains the four required agreement columns: " + ", ".join(HEADERS))
        return sheets
    finally:
        workbook.close()


def _identity(cell, file_number=False) -> str:
    value = cell.value
    if value is None or isinstance(value, bool) or cell.data_type in {"f", "e"}:
        raise ValueError("A nonempty text value is required; formulas and errors are not allowed.")
    if file_number and isinstance(value, (int, float)):
        if not Decimal(str(value)).is_finite() or value != int(value):
            raise ValueError("File number must be text or a whole number.")
        text = str(int(value))
        if re.fullmatch(r"0+", cell.number_format):
            text = text.zfill(len(cell.number_format))
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValueError("A text value is required.")
    if not text or len(text) > 500:
        raise ValueError("Value must contain 1–500 characters.")
    return text


def _amount(cell) -> Decimal:
    if cell.value is None or isinstance(cell.value, bool) or cell.data_type in {"f", "e"}:
        raise ValueError("A numeric amount is required; formulas and errors are not allowed.")
    try:
        text = str(cell.value).strip()
        if not re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", text):
            raise ValueError("Enter a valid numeric amount.")
        value = Decimal(text.replace(",", ""))
        if not value.is_finite() or abs(value) > Decimal("999999999999999"):
            raise ValueError("Amount is outside the supported range.")
        return value
    except InvalidOperation as exc:
        raise ValueError("Enter a valid numeric amount.") from exc


def parse_agreements(content: bytes, sheet_name: str) -> ParsedAgreements:
    workbook = _load(content)
    try:
        if sheet_name not in workbook.sheetnames:
            raise WorkbookError("Selected agreement sheet was not found.")
        ws = workbook[sheet_name]
        mapping = _columns(ws)
        if not mapping:
            raise WorkbookError("Selected sheet must contain: " + ", ".join(HEADERS))
        header_row, columns = mapping
        rows, issues = [], []
        excluded = 0
        for number, cells in enumerate(ws.iter_rows(min_row=header_row + 1), header_row + 1):
            if all(cells[index].value is None or str(cells[index].value).strip() == "" for index in columns.values()):
                continue
            values = {}
            for label, index in columns.items():
                try:
                    values[label] = (_amount(cells[index]) if label == "Remained"
                                     else _identity(cells[index], label == "File No."))
                except ValueError as exc:
                    issues.append(ValidationIssue(ws.title, number, label, str(exc)))
            if len(values) != len(HEADERS):
                continue
            if values["Remained"] <= 0:
                excluded += 1
                continue
            rows.append(AgreementRow(number, *(values[label] for label in HEADERS)))
        if issues:
            raise WorkbookError(f"The workbook contains {len(issues)} validation error(s).", issues)
        warnings = []
        repeated = sum(count - 1 for count in Counter(
            (normalize_doctor_name(row.doctor), row.file_number) for row in rows
        ).values())
        if repeated:
            warnings.append(f"{repeated} repeated patient entry/entries retained separately with their individual balances.")
        return ParsedAgreements(ws.title, rows, excluded, warnings)
    finally:
        workbook.close()


def group_agreements(parsed: ParsedAgreements, database) -> list[AgreementGroup]:
    directory = DoctorDirectory(database)
    grouped = defaultdict(list)
    recipients = {}
    matches = {}
    for row in parsed.rows:
        normalized = normalize_doctor_name(row.doctor)
        special = normalized == normalize_doctor_name(CLINIC_NAME)
        if normalized not in matches:
            matches[normalized] = None if special else directory.match(row.doctor)
        doctor = matches[normalized]
        key = "clinic" if special else (f"doctor:{doctor.id}" if doctor else "unmatched:" + normalized)
        grouped[key].append(row)
        recipients[key] = doctor
    groups = [AgreementGroup(key, CLINIC_NAME if key == "clinic" else rows[0].doctor, recipients[key], rows)
              for key, rows in grouped.items()]
    groups.sort(key=lambda group: group.doctor.export_order if group.doctor else 10**9)
    return groups


def generate_agreement_messages(parsed: ParsedAgreements, database, report_date: date,
                                *, groups: list[AgreementGroup] | None = None) -> GenerationResult:
    clinic = load_template(database)["clinic"]
    if groups is None:
        groups = group_agreements(parsed, database)
    messages = []
    for group in groups:
        doctor, rows, source_name = group.doctor, group.rows, group.source_name
        special = group.key == "clinic"
        if not doctor and not special:
            messages.append(GeneratedMessage(None, source_name, "", len(rows), "unmatched", "No exact directory alias"))
            continue
        salutation = f"{clinic} Team" if special else doctor.salutation
        entries = "\n\n".join(
            f"{index}. File #{row.file_number} — {row.patient_name}\n"
            f"   Remaining balance: {row.remained:,.2f}"
            for index, row in enumerate(rows, 1)
        )
        message = (
            f"*Agreement Balance Follow-up*\nClinic: {clinic}\nReport date: {report_date:%Y-%m-%d}\n\n"
            f"Dear {salutation},\n\n"
            "The following patients have remaining balances on their agreements. "
            "Please confirm their treatment status so we can coordinate follow-up.\n\n"
            f"{entries}\n\n"
            "For each patient, please reply with the file number and confirm:\n"
            "• Treatment completed — no further visits required; or\n"
            "• Further visits required — please specify the remaining visits or treatment "
            "and the next appointment, if known.\n\nThank you for your cooperation."
        )
        if len(message) > 20_000:
            messages.append(GeneratedMessage(doctor, source_name, "", len(rows), "message_too_long",
                                             "Message exceeds 20,000 characters. Download the doctor Excel file, "
                                             "or upload a smaller report for this doctor's WhatsApp message."))
            continue
        status = "clinic_exception" if special else ("ready" if doctor.phone else "missing_phone")
        reason = "Doctor has no WhatsApp number" if status == "missing_phone" else None
        messages.append(GeneratedMessage(doctor, source_name, message, len(rows), status, reason))
    messages.sort(key=lambda item: item.doctor.export_order if item.doctor else 10**9)
    return GenerationResult(messages, parsed.warnings)
