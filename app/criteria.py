from __future__ import annotations

import json
import re
import sqlite3
import uuid
from typing import Any

from app.database import Database, utcnow


DEFAULT_CRITERIA = (
    {
        "id": "progress",
        "label_en": "Progress Note",
        "label_ar": "كتابة الملاحظات",
        "aliases": ["كتابة الملاحظات", "progress note", "progress notes"],
    },
    {
        "id": "consent",
        "label_en": "Consent Signature",
        "label_ar": "توقيع الاقرار",
        "aliases": ["توقيع الاقرار", "توقيع الإقرار", "consent signature"],
    },
    {
        "id": "plan",
        "label_en": "Treatment Plan Signature",
        "label_ar": "توقيع الخطة العلاجية",
        "aliases": ["توقيع الخطة العلاجية", "treatment plan signature"],
    },
)


class CriterionError(ValueError):
    pass


def normalize_criterion_alias(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def legacy_criteria() -> list[dict[str, Any]]:
    return [dict(item, position=index, active=True) for index, item in enumerate(DEFAULT_CRITERIA, 1)]


class AuditCriteria:
    def __init__(self, database: Database):
        self.database = database

    def list(self, active_only: bool = False) -> list[dict[str, Any]]:
        where = "WHERE active=1" if active_only else ""
        rows = self.database.all(
            f"SELECT * FROM audit_criteria {where} ORDER BY position,id"
        )
        criteria: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["active"] = bool(item["active"])
            item["aliases"] = [
                alias["alias"] for alias in self.database.all(
                    "SELECT alias FROM audit_criterion_aliases WHERE criterion_id=? ORDER BY id",
                    (item["id"],),
                )
            ]
            criteria.append(item)
        return criteria

    def snapshot(self, active_only: bool = True) -> list[dict[str, Any]]:
        keys = (
            "id", "label_en", "label_ar", "aliases", "position",
            "message_complete", "message_missing", "message_na",
        )
        return [{key: item[key] for key in keys} for item in self.list(active_only)]

    def get(self, criterion_id: str) -> dict[str, Any] | None:
        return next((item for item in self.list() if item["id"] == criterion_id), None)

    @staticmethod
    def _validate(
        label_en: str, label_ar: str, aliases: list[str],
        message_complete: str, message_missing: str, message_na: str,
    ) -> tuple[str, str, list[str], str, str, str]:
        label_en, label_ar = label_en.strip(), label_ar.strip()
        messages = tuple(value.strip() for value in (message_complete, message_missing, message_na))
        if not label_en or not label_ar or any(not value for value in messages):
            raise CriterionError("Both labels and all three message sentences are required.")
        cleaned: list[str] = []
        seen: set[str] = set()
        for value in [label_en, label_ar, *aliases]:
            value = value.strip()
            normalized = normalize_criterion_alias(value)
            if value and normalized not in seen:
                cleaned.append(value)
                seen.add(normalized)
        return label_en, label_ar, cleaned, *messages

    def create(
        self, label_en: str, label_ar: str, aliases: list[str],
        message_complete: str, message_missing: str, message_na: str,
        active: bool = True,
    ) -> str:
        values = self._validate(
            label_en, label_ar, aliases, message_complete, message_missing, message_na,
        )
        label_en, label_ar, aliases, message_complete, message_missing, message_na = values
        criterion_id = uuid.uuid4().hex
        now = utcnow()
        with self.database.connect() as db:
            position = db.execute("SELECT COALESCE(MAX(position),0)+1 FROM audit_criteria").fetchone()[0]
            try:
                db.execute(
                    """INSERT INTO audit_criteria(
                    id,label_en,label_ar,position,active,message_complete,message_missing,message_na,
                    used_count,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,0,?,?)""",
                    (criterion_id, label_en, label_ar, position, int(active), message_complete,
                     message_missing, message_na, now, now),
                )
                for alias in aliases:
                    db.execute(
                        "INSERT INTO audit_criterion_aliases(criterion_id,alias,normalized_alias) VALUES(?,?,?)",
                        (criterion_id, alias, normalize_criterion_alias(alias)),
                    )
            except sqlite3.IntegrityError as exc:
                raise CriterionError("A checklist item already uses one of these labels or aliases.") from exc
        return criterion_id

    def update(
        self, criterion_id: str, label_en: str, label_ar: str, aliases: list[str],
        message_complete: str, message_missing: str, message_na: str,
        active: bool,
    ) -> None:
        values = self._validate(
            label_en, label_ar, aliases, message_complete, message_missing, message_na,
        )
        label_en, label_ar, aliases, message_complete, message_missing, message_na = values
        with self.database.connect() as db:
            if not db.execute("SELECT 1 FROM audit_criteria WHERE id=?", (criterion_id,)).fetchone():
                raise CriterionError("Checklist item was not found.")
            try:
                db.execute(
                    """UPDATE audit_criteria SET label_en=?,label_ar=?,active=?,message_complete=?,
                    message_missing=?,message_na=?,updated_at=? WHERE id=?""",
                    (label_en, label_ar, int(active), message_complete, message_missing,
                     message_na, utcnow(), criterion_id),
                )
                db.execute("DELETE FROM audit_criterion_aliases WHERE criterion_id=?", (criterion_id,))
                for alias in aliases:
                    db.execute(
                        "INSERT INTO audit_criterion_aliases(criterion_id,alias,normalized_alias) VALUES(?,?,?)",
                        (criterion_id, alias, normalize_criterion_alias(alias)),
                    )
            except sqlite3.IntegrityError as exc:
                raise CriterionError("A checklist item already uses one of these labels or aliases.") from exc

    def move(self, criterion_id: str, direction: str) -> None:
        if direction not in {"up", "down"}:
            raise CriterionError("Invalid checklist order change.")
        criteria = self.list()
        index = next((i for i, item in enumerate(criteria) if item["id"] == criterion_id), None)
        if index is None:
            raise CriterionError("Checklist item was not found.")
        other = index - 1 if direction == "up" else index + 1
        if not 0 <= other < len(criteria):
            return
        criteria[index], criteria[other] = criteria[other], criteria[index]
        with self.database.connect() as db:
            for position, item in enumerate(criteria, 1):
                db.execute(
                    "UPDATE audit_criteria SET position=?,updated_at=? WHERE id=?",
                    (position, utcnow(), item["id"]),
                )

    def delete(self, criterion_id: str) -> None:
        row = self.database.one("SELECT used_count FROM audit_criteria WHERE id=?", (criterion_id,))
        if not row:
            raise CriterionError("Checklist item was not found.")
        if row["used_count"]:
            raise CriterionError("This checklist item has been used and can only be deactivated.")
        self.database.execute("DELETE FROM audit_criteria WHERE id=?", (criterion_id,))

    def mark_used(self, criterion_ids: list[str]) -> None:
        if not criterion_ids:
            return
        with self.database.connect() as db:
            for criterion_id in set(criterion_ids):
                db.execute(
                    "UPDATE audit_criteria SET used_count=used_count+1,updated_at=? WHERE id=?",
                    (utcnow(), criterion_id),
                )


def metadata_json(criteria: list[dict[str, Any]]) -> str:
    allowed = (
        "id", "label_en", "label_ar", "aliases", "position",
        "message_complete", "message_missing", "message_na",
    )
    return json.dumps(
        [{key: item.get(key) for key in allowed} for item in criteria],
        ensure_ascii=False, separators=(",", ":"),
    )
