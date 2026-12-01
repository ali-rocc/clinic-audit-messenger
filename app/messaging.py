from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Iterable

from app.database import Database
from app.criteria import AuditCriteria
from app.directory import Doctor, DoctorDirectory
from app.parsing import AuditRow, ParsedAudit


@dataclass
class GeneratedMessage:
    doctor: Doctor | None
    source_name: str
    message: str
    row_count: int
    status: str
    reason: str | None = None
    version: int = 1
    reviewed: bool = False

    @property
    def recipient_key(self) -> str:
        return str(self.doctor.id) if self.doctor else ("clinic" if self.status == "clinic_exception" else "")


@dataclass
class GenerationResult:
    messages: list[GeneratedMessage]
    warnings: list[str]


class SafeFormat(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def render_text(value: str, context: dict[str, str]) -> str:
    try:
        return value.format_map(SafeFormat(context))
    except (ValueError, AttributeError):
        return value


def _natural_file_key(file_number: str) -> tuple:
    parts = re.split(r"(\d+)", file_number)
    return tuple(int(part) if part.isdigit() else part.casefold() for part in parts)


def _bullets(rows: Iterable[AuditRow], criterion_id: str) -> list[str]:
    unique = {(row.file_number, row.audit_date) for row in rows if row.value(criterion_id) is False}
    ordered = sorted(unique, key=lambda item: (_natural_file_key(item[0]), item[1]))
    return [f"● File #{file_number} ({audit_date:%Y/%m/%d})" for file_number, audit_date in ordered]


def _section(rows: list[AuditRow], criterion: dict, context: dict[str, str]) -> str:
    criterion_id = criterion["id"]
    values = [row.value(criterion_id) for row in rows]
    missing = _bullets(rows, criterion_id)
    if missing:
        source = criterion["message_missing"]
        heading = render_text(source, {**context, "files": "\n".join(missing), "criterion": criterion["label_en"]})
        return heading if "{files}" in source else "\n".join([heading, *missing])
    if any(value is True for value in values):
        return render_text(criterion["message_complete"], {**context, "criterion": criterion["label_en"]})
    return render_text(criterion["message_na"], {**context, "criterion": criterion["label_en"]})


def load_template(database: Database) -> dict:
    row = database.one("SELECT * FROM message_templates WHERE id=1")
    if not row:
        raise RuntimeError("Message template is not configured")
    return dict(row)


def generate_messages(parsed: ParsedAudit, database: Database) -> GenerationResult:
    directory = DoctorDirectory(database)
    template = load_template(database)
    configured = {item["id"]: item for item in AuditCriteria(database).snapshot(active_only=False)}
    criteria = []
    for item in parsed.criteria:
        criterion = {**configured.get(item["id"], {}), **item}
        if not all(criterion.get(key) for key in ("message_complete", "message_missing", "message_na")):
            raise RuntimeError(f"Message text is not configured for {item['id']}")
        criteria.append(criterion)
    grouped: dict[str, list[AuditRow]] = defaultdict(list)
    for row in parsed.rows:
        grouped[row.doctor].append(row)
    messages: list[GeneratedMessage] = []
    for source_name, rows in grouped.items():
        doctor = directory.match(source_name)
        if doctor is None:
            messages.append(GeneratedMessage(None, source_name, "", len(rows), "unmatched", "No exact directory alias"))
            continue
        context = {
            "doctor": doctor.salutation,
            "clinic": template["clinic"],
            "date_start": parsed.start_date.strftime("%Y/%m/%d"),
            "date_end": parsed.end_date.strftime("%Y/%m/%d"),
        }
        body = [
            render_text(template["title"], context),
            f"Date: {context['date_start']} - {context['date_end']}",
            f"Clinic: {context['clinic']}",
            f"Dear {context['doctor']},",
            "",
            render_text(template["intro"], context),
            "",
            *[_section(rows, criterion, context) for criterion in criteria],
        ]
        if template["clinical_enabled"]:
            body.append(render_text(template["clinical_text"], context))
        if template["icd_enabled"]:
            body.append(render_text(template["icd_text"], context))
        body.extend(["", render_text(template["closing"], context)])
        status = "ready" if doctor.phone else "missing_phone"
        reason = None if doctor.phone else "Doctor has no WhatsApp number"
        messages.append(GeneratedMessage(doctor, source_name, "\n".join(body), len(rows), status, reason))
    messages.sort(key=lambda item: item.doctor.export_order if item.doctor else 10**9)
    return GenerationResult(messages=messages, warnings=list(parsed.warnings))


def period_label(start: date, end: date) -> str:
    if start.year == end.year and start.month == end.month:
        return f"{start.day:02d}-{end.day:02d}"
    return f"{start.day:02d}{start:%b}-{end.day:02d}{end:%b}"
