from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date

from app.messaging import GeneratedMessage
from app.agreements import AgreementGroup
from app.parsing import ValidationIssue


@dataclass
class PendingRun:
    id: str
    user_id: int
    created_at: float
    expires_at: float
    filename: str
    workbook: bytes
    sheets: list[str]


@dataclass
class PendingRawRun:
    id: str
    user_id: int
    created_at: float
    expires_at: float
    filename: str
    workbook: bytes
    sheets: list[str]
    sampling_unit: str
    sample_size: int


@dataclass
class PendingAgreementRun(PendingRun):
    report_date: date
    kind: str = "agreements"


@dataclass
class ActiveRun:
    id: str
    user_id: int
    created_at: float
    expires_at: float
    filename: str
    sheet: str
    start_date: date
    end_date: date
    row_count: int
    messages: list[GeneratedMessage]
    warnings: list[str] = field(default_factory=list)
    issues: list[ValidationIssue] = field(default_factory=list)
    raw_audit_id: str | None = None
    audit_content_version: int | None = None
    kind: str = "audit"
    excluded_count: int = 0
    agreement_groups: list[AgreementGroup] = field(default_factory=list)

    @property
    def reviewed_count(self) -> int:
        return sum(message.reviewed for message in self.ready)

    @property
    def can_export(self) -> bool:
        return bool(self.ready) and self.reviewed_count == len(self.ready)

    @property
    def ready(self) -> list[GeneratedMessage]:
        return [message for message in self.messages if message.status == "ready" or
                (self.kind == "agreements" and message.status == "clinic_exception")]

    @property
    def unresolved(self) -> list[GeneratedMessage]:
        return [message for message in self.messages if message not in self.ready]


class RunStore:
    def __init__(self, ttl_seconds: int = 1800):
        self.ttl_seconds = ttl_seconds
        self._runs: dict[str, PendingRun | PendingRawRun | ActiveRun] = {}
        self._lock = threading.RLock()

    def _id(self) -> str:
        return uuid.uuid4().hex

    def cleanup(self) -> None:
        now = time.time()
        with self._lock:
            for run_id in [key for key, run in self._runs.items() if run.expires_at <= now]:
                del self._runs[run_id]

    def add_pending(self, user_id: int, filename: str, content: bytes, sheets: list[str]) -> PendingRun:
        self.cleanup()
        now = time.time()
        run = PendingRun(self._id(), user_id, now, now + self.ttl_seconds, filename, content, sheets)
        with self._lock:
            self._runs[run.id] = run
        return run

    def add_active(
        self, user_id: int, filename: str, sheet: str, start_date: date, end_date: date,
        row_count: int, messages: list[GeneratedMessage], warnings: list[str], run_id: str | None = None,
        raw_audit_id: str | None = None,
        kind: str = "audit", excluded_count: int = 0,
        agreement_groups: list[AgreementGroup] | None = None,
    ) -> ActiveRun:
        self.cleanup()
        now = time.time()
        run = ActiveRun(
            run_id or self._id(), user_id, now, now + self.ttl_seconds, filename, sheet,
            start_date, end_date, row_count, messages, warnings, raw_audit_id=raw_audit_id,
            kind=kind, excluded_count=excluded_count,
            agreement_groups=agreement_groups or [],
        )
        with self._lock:
            self._runs[run.id] = run
        return run

    def add_pending_agreements(self, user_id: int, filename: str, content: bytes,
                               sheets: list[str], report_date: date) -> PendingAgreementRun:
        self.cleanup()
        now = time.time()
        run = PendingAgreementRun(self._id(), user_id, now, now + self.ttl_seconds,
                                  filename, content, sheets, report_date)
        with self._lock:
            self._runs[run.id] = run
        return run

    def add_pending_raw(
        self, user_id: int, filename: str, content: bytes, sheets: list[str],
        sampling_unit: str, sample_size: int,
    ) -> PendingRawRun:
        self.cleanup()
        now = time.time()
        run = PendingRawRun(
            self._id(), user_id, now, now + self.ttl_seconds, filename, content, sheets,
            sampling_unit, sample_size,
        )
        with self._lock:
            self._runs[run.id] = run
        return run

    def get(self, run_id: str, user_id: int) -> PendingRun | PendingRawRun | ActiveRun | None:
        self.cleanup()
        run = self._runs.get(run_id)
        if run and run.user_id == user_id:
            return run
        return None

    def delete(self, run_id: str, user_id: int) -> None:
        with self._lock:
            run = self._runs.get(run_id)
            if run and run.user_id == user_id:
                del self._runs[run_id]

    def delete_user_runs(self, user_id: int) -> None:
        with self._lock:
            for run_id in [key for key, run in self._runs.items() if run.user_id == user_id]:
                del self._runs[run_id]
