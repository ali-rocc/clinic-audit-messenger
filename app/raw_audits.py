from __future__ import annotations

import json
import copy
import secrets
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.database import Database, utcnow
from app.criteria import AuditCriteria, legacy_criteria
from app.parsing import AuditRow, ParsedAudit, ValidationIssue
from app.raw_parsing import ParsedRawReport, RawCandidate


AuditValue = Literal["yes", "no", "na"]
VALID_AUDIT_VALUES = {"yes", "no", "na"}
VALID_SAMPLING_UNITS = {"doctor_day", "doctor_period"}


class RawAuditError(ValueError):
    pass


class DraftDecryptionError(RawAuditError):
    pass


class DraftConflictError(RawAuditError):
    pass


@dataclass(frozen=True)
class StoredDraft:
    id: str
    owner_user_id: int
    status: str
    selected_count: int
    completed_count: int
    period_start: str
    period_end: str
    created_at: str
    updated_at: str
    expires_at: str
    finalized_at: str | None
    correction_deadline: str | None
    revision: int
    payload: dict[str, Any]

    @property
    def percent_complete(self) -> int:
        if not self.selected_count:
            return 0
        return round(self.completed_count / self.selected_count * 100)

    @property
    def can_edit(self) -> bool:
        if self.status == "in_progress":
            return True
        if not self.correction_deadline:
            return False
        return datetime.fromisoformat(self.correction_deadline) > datetime.now(timezone.utc)

    @property
    def export_state(self) -> str:
        record = self.payload.get("last_export")
        if not record:
            return "pending"
        return "exported" if record["content_version"] == self.payload.get("content_version", 1) else "outdated"


def payload_can_edit(payload: dict[str, Any], now: datetime | None = None) -> bool:
    if payload.get("status") == "in_progress":
        return True
    deadline = payload.get("correction_deadline")
    if not deadline:
        return False
    return datetime.fromisoformat(deadline) > (now or datetime.now(timezone.utc))


def _group_key(candidate: RawCandidate, sampling_unit: str) -> str:
    doctor_key = f"{candidate.doctor_order}:{candidate.doctor}"
    if sampling_unit == "doctor_day":
        return f"{doctor_key}:{candidate.visit_date.isoformat()}"
    return doctor_key


def create_payload(
    parsed: ParsedRawReport,
    filename: str,
    sampling_unit: str,
    sample_size: int,
    criteria: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if sampling_unit not in VALID_SAMPLING_UNITS:
        raise RawAuditError("Sampling unit must be per doctor/day or per doctor/period.")
    if not 1 <= sample_size <= 10:
        raise RawAuditError("Sample size must be between 1 and 10.")
    criteria = criteria or legacy_criteria()
    if not criteria:
        raise RawAuditError("At least one active audit checklist item is required.")
    groups: OrderedDict[str, list[RawCandidate]] = OrderedDict()
    for candidate in parsed.candidates:
        groups.setdefault(_group_key(candidate, sampling_unit), []).append(candidate)

    randomizer = secrets.SystemRandom()
    samples: list[dict[str, Any]] = []
    reserves: dict[str, list[dict[str, Any]]] = {}
    warnings = list(parsed.warnings)
    for key, candidates in groups.items():
        queue = list(candidates)
        randomizer.shuffle(queue)
        chosen = queue[:sample_size]
        reserves[key] = [candidate.to_dict() for candidate in queue[sample_size:]]
        if len(chosen) < sample_size:
            label = f"{chosen[0].doctor} / {chosen[0].visit_date:%Y/%m/%d}" if chosen else key
            warnings.append(f"{label} has only {len(chosen)} eligible patient(s); all were selected.")
        for candidate in chosen:
            samples.append({
                "id": uuid.uuid4().hex,
                "group_key": key,
                "candidate": candidate.to_dict(),
                "answers": {criterion["id"]: None for criterion in criteria},
                # Compatibility mirrors for encrypted version-1 drafts and integrations.
                "progress": None, "consent": None, "plan": None,
                "replacements": [],
            })

    return {
        "version": 2,
        "first_check_version": 1,
        "auto_confirm_first_check": False,
        "draft_version": 1,
        "status": "in_progress",
        "source_filename": filename,
        "sheet": parsed.sheet,
        "source_row_count": parsed.source_row_count,
        "candidate_count": len(parsed.candidates),
        "period_start": parsed.start_date.isoformat(),
        "period_end": parsed.end_date.isoformat(),
        "sampling_unit": sampling_unit,
        "sample_size": sample_size,
        "warnings": warnings,
        "issues": [issue.__dict__ for issue in parsed.issues],
        "samples": samples,
        "criteria": criteria,
        "reserves": reserves,
        "message_run_id": None,
    }


def payload_criteria(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return payload.get("criteria") or legacy_criteria()


def sample_answer(sample: dict[str, Any], criterion_id: str) -> str | None:
    legacy = sample.get(criterion_id) if criterion_id in {"progress", "consent", "plan"} else None
    answer = sample.get("answers", {}).get(criterion_id)
    return legacy if legacy in VALID_AUDIT_VALUES and answer not in VALID_AUDIT_VALUES else answer


def sample_is_complete(sample: dict[str, Any], criteria: list[dict[str, Any]] | None = None) -> bool:
    criteria = criteria or legacy_criteria()
    return all(sample_answer(sample, item["id"]) in VALID_AUDIT_VALUES for item in criteria)


def completed_count(payload: dict[str, Any]) -> int:
    criteria = payload_criteria(payload)
    return sum(1 for sample in payload["samples"] if sample_is_complete(sample, criteria))


def update_sample(payload: dict[str, Any], sample_id: str, values: dict[str, str | None],
                  followups: dict | None = None, user_id: int | None = None, *, auto_confirm: bool = True) -> None:
    if not payload_can_edit(payload):
        raise RawAuditError("The correction window for this audit has closed.")
    sample = next((item for item in payload["samples"] if item["id"] == sample_id), None)
    if sample is None:
        raise RawAuditError("Sampled patient was not found.")
    valid_ids = {criterion["id"] for criterion in payload_criteria(payload)}
    unknown = set(values) - valid_ids
    if unknown:
        raise RawAuditError("The update contains an unknown checklist item.")
    if followups and set(followups) - set(values):
        raise RawAuditError("Follow-up evidence must accompany its checklist answer.")
    working = copy.deepcopy(sample)
    answers = working.setdefault("answers", {})
    for criterion_id, value in values.items():
        if (payload.get("status") == "finalized" or sample.get("first_check")) and value is None:
            raise RawAuditError("Finalized audit answers cannot be cleared; choose Yes, No, or N/A.")
        if value is not None and value not in VALID_AUDIT_VALUES:
            raise RawAuditError(f"Invalid {criterion_id} result.")
        answers[criterion_id] = value
        if criterion_id in {"progress", "consent", "plan"}:
            working[criterion_id] = value
    from app.first_checks import auto_confirm_sample, set_followup
    for criterion_id, value in values.items():
        set_followup(payload, working, criterion_id, (followups or {}).get(criterion_id), user_id)
        previous = sample_answer(sample, criterion_id)
        if working.get("first_check") and previous != value:
            working.setdefault("answer_history", []).append({"criterion_id": criterion_id,
                "previous": previous, "value": value, "at": utcnow(), "user_id": user_id})
    if auto_confirm:
        auto_confirm_sample(payload, working, user_id)
    sample.clear()
    sample.update(working)


def bulk_update_samples(payload: dict[str, Any], updates: list[dict[str, Any]], user_id: int | None = None) -> None:
    valid_ids = {criterion["id"] for criterion in payload_criteria(payload)}
    sample_ids = {sample["id"] for sample in payload.get("samples", [])}
    seen: set[tuple[str, str]] = set()
    for update in updates:
        sample_id = str(update.get("sample_id", ""))
        criterion_id = str(update.get("criterion_id", ""))
        value = update.get("value")
        key = (sample_id, criterion_id)
        if key in seen:
            raise RawAuditError("The update contains the same checklist cell more than once.")
        seen.add(key)
        if sample_id not in sample_ids:
            raise RawAuditError("Sampled patient was not found.")
        if criterion_id not in valid_ids:
            raise RawAuditError("The update contains an unknown checklist item.")
        if payload.get("status") == "finalized" and value is None:
            raise RawAuditError("Finalized audit answers cannot be cleared; choose Yes, No, or N/A.")
        if value is not None and value not in VALID_AUDIT_VALUES:
            raise RawAuditError("The update contains an invalid checklist result.")
    working = copy.deepcopy(payload)
    for update in updates:
        sample_id = str(update.get("sample_id", ""))
        criterion_id = str(update.get("criterion_id", ""))
        update_sample(working, sample_id, {criterion_id: update.get("value")},
                      {criterion_id: update["followup"]} if update.get("followup") else None, user_id,
                      auto_confirm=False)
    from app.first_checks import auto_confirm_sample
    changed_ids = {str(update["sample_id"]) for update in updates}
    for sample in working["samples"]:
        if sample["id"] in changed_ids:
            auto_confirm_sample(working, sample, user_id)
    for original, updated in zip(payload["samples"], working["samples"]):
        original.clear()
        original.update(updated)


def replace_sample(payload: dict[str, Any], sample_id: str, reason: str) -> dict[str, Any]:
    if payload["status"] != "in_progress":
        raise RawAuditError("This audit has already been finalized.")
    reason = reason.strip()
    if not 3 <= len(reason) <= 300:
        raise RawAuditError("Replacement reason must contain 3–300 characters.")
    sample = next((item for item in payload["samples"] if item["id"] == sample_id), None)
    if sample is None:
        raise RawAuditError("Sampled patient was not found.")
    queue = payload["reserves"].get(sample["group_key"], [])
    if not queue:
        raise RawAuditError("No unused patient remains in this sampling group.")
    sample["replacements"].append({
        "sample_id": sample["id"],
        "candidate": sample["candidate"],
        "answers": copy.deepcopy(sample.get("answers", {})),
        "first_check": copy.deepcopy(sample.get("first_check")),
        "followups": copy.deepcopy(sample.get("followups", {})),
        "followup_history": copy.deepcopy(sample.get("followup_history", [])),
        "answer_history": copy.deepcopy(sample.get("answer_history", [])),
        "reason": reason,
        "replaced_at": utcnow(),
    })
    sample["candidate"] = queue.pop(0)
    sample["id"] = uuid.uuid4().hex
    for key in ("first_check", "followups", "followup_history", "answer_history"):
        sample.pop(key, None)
    sample["answers"] = {criterion["id"]: None for criterion in payload_criteria(payload)}
    sample["progress"] = None
    sample["consent"] = None
    sample["plan"] = None
    return sample


def _audit_value(value: str) -> bool | None:
    if value == "yes":
        return True
    if value == "no":
        return False
    if value == "na":
        return None
    raise RawAuditError("Every audit result must be completed before finalization.")


def payload_to_parsed_audit(payload: dict[str, Any]) -> ParsedAudit:
    criteria = payload_criteria(payload)
    if not payload["samples"]:
        raise RawAuditError("At least one sampled patient is required before finalization.")
    if any(not sample_is_complete(sample, criteria) for sample in payload["samples"]):
        raise RawAuditError("Complete every sampled patient before finalizing the audit.")
    rows: list[AuditRow] = []
    for sample in payload["samples"]:
        candidate = RawCandidate.from_dict(sample["candidate"])
        answers = {criterion["id"]: _audit_value(sample_answer(sample, criterion["id"])) for criterion in criteria}
        rows.append(AuditRow(
            sheet=payload["sheet"],
            row_number=candidate.row_number,
            audit_date=candidate.visit_date,
            doctor=candidate.doctor,
            file_number=candidate.file_number,
            progress=answers.get("progress"), consent=answers.get("consent"),
            plan=answers.get("plan"), answers=answers,
        ))
    return ParsedAudit(
        sheet=payload["sheet"],
        rows=rows,
        start_date=datetime.fromisoformat(payload["period_start"]).date(),
        end_date=datetime.fromisoformat(payload["period_end"]).date(),
        warnings=list(payload.get("warnings", [])),
        criteria=criteria,
    )


def grouped_samples(payload: dict[str, Any]) -> list[dict[str, Any]]:
    groups: OrderedDict[tuple[int, str], dict[str, Any]] = OrderedDict()
    ordered = sorted(
        payload["samples"],
        key=lambda item: (
            item["candidate"]["doctor_order"], item["candidate"]["visit_date"],
            item["candidate"].get("sort_time", ""), item["candidate"]["row_number"],
        ),
    )
    for sample in ordered:
        candidate = sample["candidate"]
        key = (candidate["doctor_order"], candidate["doctor"])
        group = groups.setdefault(key, {"doctor": candidate["doctor"], "samples": [], "completed": 0})
        group["samples"].append(sample)
        if sample_is_complete(sample, payload_criteria(payload)):
            group["completed"] += 1
    return list(groups.values())


def progress_summary(payload: dict[str, Any]) -> dict[str, Any]:
    doctors = []
    for group in grouped_samples(payload):
        total = len(group["samples"])
        complete = group["completed"]
        doctors.append({"doctor": group["doctor"], "selected": total, "completed": complete,
                        "remaining": total - complete, "percent": round(complete / total * 100) if total else 0})
    selected = len(payload["samples"])
    complete = sum(group["completed"] for group in doctors)
    return {"selected": selected, "completed": complete, "remaining": selected - complete,
            "percent": round(complete / selected * 100) if selected else 0,
            "doctors": doctors, "completed_doctors": sum(d["remaining"] == 0 for d in doctors),
            "total_doctors": len(doctors)}


def _content_signature(payload: dict[str, Any]) -> str:
    criteria = payload_criteria(payload)
    return json.dumps({"criteria": criteria, "samples": [
        {"id": sample["id"], "candidate": sample["candidate"],
         "answers": {item["id"]: sample_answer(sample, item["id"]) for item in criteria}}
        for sample in payload["samples"]
    ]}, sort_keys=True, ensure_ascii=False)


class RawAuditRepository:
    def __init__(self, database: Database, key: bytes, ttl_seconds: int):
        self.database = database
        self.cipher = AESGCM(key)
        self.ttl_seconds = ttl_seconds

    def _encrypt(self, draft_id: str, payload: dict[str, Any]) -> bytes:
        nonce = secrets.token_bytes(12)
        plain = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return nonce + self.cipher.encrypt(nonce, plain, draft_id.encode("ascii"))

    def _decrypt(self, draft_id: str, encrypted: bytes) -> dict[str, Any]:
        try:
            plain = self.cipher.decrypt(encrypted[:12], encrypted[12:], draft_id.encode("ascii"))
            return json.loads(plain.decode("utf-8"))
        except (InvalidTag, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DraftDecryptionError("The saved audit cannot be decrypted with the configured key.") from exc

    def _upgrade_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("version", 1) >= 2 and payload.get("criteria"):
            return payload
        available = {item["id"]: item for item in AuditCriteria(self.database).snapshot()}
        criteria = [available.get(item["id"], item) for item in legacy_criteria()]
        payload["criteria"] = criteria
        payload["version"] = 2
        payload.setdefault("draft_version", 1)
        for sample in payload.get("samples", []):
            sample["answers"] = {
                criterion["id"]: sample.get(criterion["id"]) for criterion in criteria
            }
        return payload

    def cleanup(self) -> None:
        self.database.execute("DELETE FROM audit_drafts WHERE expires_at <= ?", (utcnow(),))

    def create(self, owner_user_id: int, payload: dict[str, Any]) -> StoredDraft:
        self.cleanup()
        draft_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        created = now.isoformat()
        expires = (now + timedelta(seconds=self.ttl_seconds)).isoformat()
        selected = len(payload["samples"])
        complete = completed_count(payload)
        self.database.execute(
            """INSERT INTO audit_drafts(
            id,owner_user_id,status,encrypted_payload,selected_count,completed_count,
            period_start,period_end,created_at,updated_at,expires_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                draft_id, owner_user_id, payload["status"], self._encrypt(draft_id, payload), selected,
                complete, payload["period_start"], payload["period_end"], created, created, expires,
            ),
        )
        return self.get(draft_id, owner_user_id, False)

    def _from_row(self, row) -> StoredDraft:
        payload = self._upgrade_payload(self._decrypt(row["id"], row["encrypted_payload"]))
        if row["finalized_at"]:
            payload.setdefault("finalized_at", row["finalized_at"])
        if row["correction_deadline"]:
            payload.setdefault("correction_deadline", row["correction_deadline"])
        return StoredDraft(
            id=row["id"], owner_user_id=row["owner_user_id"], status=row["status"],
            selected_count=row["selected_count"], completed_count=row["completed_count"],
            period_start=row["period_start"], period_end=row["period_end"],
            created_at=row["created_at"], updated_at=row["updated_at"], expires_at=row["expires_at"],
            finalized_at=row["finalized_at"], correction_deadline=row["correction_deadline"],
            revision=row["revision"], payload=payload,
        )

    def get(self, draft_id: str, user_id: int, is_admin: bool) -> StoredDraft | None:
        self.cleanup()
        if is_admin:
            row = self.database.one("SELECT * FROM audit_drafts WHERE id=?", (draft_id,))
        else:
            row = self.database.one("SELECT * FROM audit_drafts WHERE id=? AND owner_user_id=?", (draft_id, user_id))
        return self._from_row(row) if row else None

    def list(self, user_id: int, is_admin: bool) -> list[StoredDraft]:
        self.cleanup()
        if is_admin:
            rows = self.database.all("SELECT * FROM audit_drafts ORDER BY updated_at DESC")
        else:
            rows = self.database.all("SELECT * FROM audit_drafts WHERE owner_user_id=? ORDER BY updated_at DESC", (user_id,))
        return [self._from_row(row) for row in rows]

    def save(self, draft: StoredDraft, expected_revision: int | None = None, after_save=None) -> StoredDraft:
        payload = draft.payload
        for sample in payload.get("samples", []):
            for criterion in payload_criteria(payload):
                value = sample_answer(sample, criterion["id"])
                sample.setdefault("answers", {})[criterion["id"]] = value
        expected = draft.revision if expected_revision is None else expected_revision
        payload["draft_version"] = expected + 1
        with self.database.connect() as db:
            row = db.execute("SELECT encrypted_payload,revision FROM audit_drafts WHERE id=?", (draft.id,)).fetchone()
            if row is None or row["revision"] != expected:
                raise DraftConflictError("This audit was changed in another session. Reload and try again.")
            previous = self._upgrade_payload(self._decrypt(draft.id, row["encrypted_payload"]))
            payload["content_version"] = previous.get("content_version", 1) + (
                _content_signature(previous) != _content_signature(payload)
            )
            cursor = db.execute(
                """UPDATE audit_drafts SET status=?,encrypted_payload=?,selected_count=?,completed_count=?,
                updated_at=?,expires_at=?,finalized_at=?,correction_deadline=?,revision=revision+1
                WHERE id=? AND revision=?""",
                (
                    payload["status"], self._encrypt(draft.id, payload), len(payload["samples"]),
                    completed_count(payload), utcnow(), payload.get("correction_deadline", draft.expires_at),
                    payload.get("finalized_at"), payload.get("correction_deadline"), draft.id, expected,
                ),
            )
            if cursor.rowcount != 1:
                raise DraftConflictError("This audit was changed in another session. Reload and try again.")
            if after_save:
                after_save(db, payload)
        return self.get(draft.id, draft.owner_user_id, True)

    def delete(self, draft_id: str) -> None:
        self.database.execute("DELETE FROM audit_drafts WHERE id=?", (draft_id,))


def issues_from_payload(payload: dict[str, Any]) -> list[ValidationIssue]:
    return [ValidationIssue(**issue) for issue in payload.get("issues", [])]
