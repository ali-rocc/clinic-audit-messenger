from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.database import Database


_INVISIBLE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def normalize_doctor_name(value: str) -> str:
    text = unicodedata.normalize("NFC", str(value or ""))
    text = _INVISIBLE.sub("", text).strip()
    text = re.sub(r"^د\s*\.\s*", "د. ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_phone(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    digits = re.sub(r"\D", "", text)
    if not text.startswith("+") or not 8 <= len(digits) <= 15:
        raise ValueError("Phone number must start with + and contain 8–15 digits.")
    return "+" + digits


@dataclass(frozen=True)
class Doctor:
    id: int
    canonical_ar: str
    first_name: str
    last_name: str
    salutation: str
    phone: str | None
    active: bool
    export_order: int


class DoctorDirectory:
    def __init__(self, database: Database):
        self.database = database

    def match(self, source_name: str) -> Doctor | None:
        row = self.database.one(
            """SELECT d.* FROM doctor_aliases a
            JOIN doctors d ON d.id=a.doctor_id
            WHERE a.normalized_alias=? AND d.active=1""",
            (normalize_doctor_name(source_name),),
        )
        return self._doctor(row) if row else None

    def get(self, doctor_id: int) -> Doctor | None:
        row = self.database.one("SELECT * FROM doctors WHERE id=?", (doctor_id,))
        return self._doctor(row) if row else None

    def list(self) -> list[dict]:
        rows = self.database.all("SELECT * FROM doctors ORDER BY export_order, canonical_ar")
        result = []
        for row in rows:
            item = dict(row)
            item["aliases"] = [
                a["alias"] for a in self.database.all(
                    "SELECT alias FROM doctor_aliases WHERE doctor_id=? ORDER BY id", (row["id"],)
                )
            ]
            result.append(item)
        return result

    @staticmethod
    def _doctor(row) -> Doctor:
        return Doctor(
            id=row["id"], canonical_ar=row["canonical_ar"], first_name=row["first_name"],
            last_name=row["last_name"], salutation=row["salutation"], phone=row["phone"],
            active=bool(row["active"]), export_order=row["export_order"],
        )
