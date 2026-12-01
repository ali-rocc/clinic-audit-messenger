from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from app.security import hash_password


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'operator')),
    active INTEGER NOT NULL DEFAULT 1,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doctors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_ar TEXT NOT NULL UNIQUE,
    first_name TEXT NOT NULL,
    last_name TEXT NOT NULL,
    salutation TEXT NOT NULL,
    phone TEXT,
    phone_key TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    export_order INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doctor_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doctor_id INTEGER NOT NULL REFERENCES doctors(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS message_templates (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    clinic TEXT NOT NULL,
    title TEXT NOT NULL,
    intro TEXT NOT NULL,
    progress_complete TEXT NOT NULL,
    progress_missing TEXT NOT NULL,
    progress_na TEXT NOT NULL,
    consent_complete TEXT NOT NULL,
    consent_missing TEXT NOT NULL,
    consent_na TEXT NOT NULL,
    plan_complete TEXT NOT NULL,
    plan_missing TEXT NOT NULL,
    plan_na TEXT NOT NULL,
    clinical_enabled INTEGER NOT NULL DEFAULT 1,
    clinical_text TEXT NOT NULL,
    icd_enabled INTEGER NOT NULL DEFAULT 1,
    icd_text TEXT NOT NULL,
    closing TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_criteria (
    id TEXT PRIMARY KEY,
    label_en TEXT NOT NULL,
    label_ar TEXT NOT NULL,
    position INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    message_complete TEXT NOT NULL,
    message_missing TEXT NOT NULL,
    message_na TEXT NOT NULL,
    used_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_criterion_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    criterion_id TEXT NOT NULL REFERENCES audit_criteria(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    export_count INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_drafts (
    id TEXT PRIMARY KEY,
    owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('in_progress', 'finalized')),
    encrypted_payload BLOB NOT NULL,
    selected_count INTEGER NOT NULL,
    completed_count INTEGER NOT NULL DEFAULT 0,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    finalized_at TEXT,
    correction_deadline TEXT
);
CREATE INDEX IF NOT EXISTS audit_drafts_owner_idx ON audit_drafts(owner_user_id, expires_at);
CREATE TABLE IF NOT EXISTS performance_audits (
    audit_id TEXT PRIMARY KEY,
    owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    finalized_at TEXT NOT NULL,
    correction_deadline TEXT NOT NULL,
    selected_count INTEGER NOT NULL,
    unmatched_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS performance_audits_period_idx ON performance_audits(period_end);
CREATE TABLE IF NOT EXISTS performance_doctors (
    audit_id TEXT NOT NULL REFERENCES performance_audits(audit_id) ON DELETE CASCADE,
    doctor_id INTEGER NOT NULL REFERENCES doctors(id) ON DELETE RESTRICT,
    sampled_patients INTEGER NOT NULL,
    PRIMARY KEY (audit_id, doctor_id)
);
CREATE TABLE IF NOT EXISTS performance_metrics (
    audit_id TEXT NOT NULL REFERENCES performance_audits(audit_id) ON DELETE CASCADE,
    doctor_id INTEGER NOT NULL REFERENCES doctors(id) ON DELETE RESTRICT,
    criterion_id TEXT NOT NULL,
    label_en TEXT NOT NULL,
    label_ar TEXT NOT NULL,
    position INTEGER NOT NULL,
    baseline_yes INTEGER NOT NULL,
    baseline_no INTEGER NOT NULL,
    baseline_na INTEGER NOT NULL,
    current_yes INTEGER NOT NULL,
    current_no INTEGER NOT NULL,
    current_na INTEGER NOT NULL,
    PRIMARY KEY (audit_id, doctor_id, criterion_id)
);
CREATE INDEX IF NOT EXISTS performance_metrics_doctor_idx ON performance_metrics(doctor_id);
CREATE TABLE IF NOT EXISTS performance_reminders (
    audit_id TEXT NOT NULL REFERENCES performance_audits(audit_id) ON DELETE CASCADE,
    reminder_id TEXT NOT NULL,
    doctor_id INTEGER NOT NULL REFERENCES doctors(id) ON DELETE RESTRICT,
    criterion_id TEXT NOT NULL,
    PRIMARY KEY (audit_id,reminder_id,doctor_id,criterion_id)
);
CREATE TABLE IF NOT EXISTS audit_corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id TEXT NOT NULL REFERENCES performance_audits(audit_id) ON DELETE CASCADE,
    doctor_id INTEGER REFERENCES doctors(id) ON DELETE SET NULL,
    criterion_id TEXT NOT NULL,
    sample_id TEXT NOT NULL,
    previous_value TEXT,
    new_value TEXT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_corrections_audit_idx ON audit_corrections(audit_id, created_at);
"""


DEFAULT_TEMPLATE = {
    "clinic": "Example Clinic",
    "title": "*Weekly Random Sample Review*",
    "intro": "A random sample of your patient files for this period was reviewed. Below are the findings.",
    "progress_complete": "✅ *Progress Note:* Progress notes were documented in all sampled files.",
    "progress_missing": "❌ *Progress Note:* Progress notes are missing in the following files:",
    "progress_na": "➖ *Progress Note:* Not applicable for the sampled files this week.",
    "consent_complete": "✅ *Consent Signature:* Consent forms were signed in all sampled files.",
    "consent_missing": "❌ *Consent Signature:* Consent signature is missing in the following files:",
    "consent_na": "➖ *Consent Signature:* Not applicable for the sampled files this week.",
    "plan_complete": "✅ *Treatment Plan Signature:* Treatment plan forms were signed in all sampled files.",
    "plan_missing": "❌ *Treatment Plan Signature:* Treatment plan signature is missing in the following files:",
    "plan_na": "➖ *Treatment Plan Signature:* Not applicable for the sampled files this week.",
    "clinical_text": "❌ *Clinical Template:* Not used in any sampled file. Please apply to all files.",
    "icd_text": "❌ *ICD-10 / Diagnosis:* Missing in all sampled files. Please record for every diagnosis.",
    "closing": "Thank you for your cooperation and continuous commitment to documentation quality.",
}




def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def initialize(self, initial_admin_password: str) -> None:
        from app.directory import normalize_phone

        now = utcnow()
        with self.connect() as db:
            db.executescript(SCHEMA)
            doctor_columns = {row[1] for row in db.execute("PRAGMA table_info(doctors)").fetchall()}
            if "phone_key" not in doctor_columns:
                db.execute("ALTER TABLE doctors ADD COLUMN phone_key TEXT")
                for row in db.execute("SELECT id,phone FROM doctors WHERE phone IS NOT NULL AND phone <> ''").fetchall():
                    db.execute("UPDATE doctors SET phone_key=? WHERE id=?", (normalize_phone(row["phone"]), row["id"]))
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS doctors_phone_unique_key ON doctors(phone_key) WHERE phone_key IS NOT NULL AND phone_key <> ''")
            if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
                db.execute(
                    "INSERT INTO users(username,display_name,password_hash,role,active,must_change_password,created_at,updated_at) VALUES(?,?,?,?,1,1,?,?)",
                    ("admin", "Administrator", hash_password(initial_admin_password), "admin", now, now),
                )
            if db.execute("SELECT COUNT(*) FROM message_templates").fetchone()[0] == 0:
                db.execute(
                    """INSERT INTO message_templates(
                    id,clinic,title,intro,progress_complete,progress_missing,progress_na,
                    consent_complete,consent_missing,consent_na,plan_complete,plan_missing,plan_na,
                    clinical_enabled,clinical_text,icd_enabled,icd_text,closing,updated_at
                    ) VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?,0,?,0,?,?,?)""",
                    (
                        DEFAULT_TEMPLATE["clinic"], DEFAULT_TEMPLATE["title"], DEFAULT_TEMPLATE["intro"],
                        DEFAULT_TEMPLATE["progress_complete"], DEFAULT_TEMPLATE["progress_missing"], DEFAULT_TEMPLATE["progress_na"],
                        DEFAULT_TEMPLATE["consent_complete"], DEFAULT_TEMPLATE["consent_missing"], DEFAULT_TEMPLATE["consent_na"],
                        DEFAULT_TEMPLATE["plan_complete"], DEFAULT_TEMPLATE["plan_missing"], DEFAULT_TEMPLATE["plan_na"],
                        DEFAULT_TEMPLATE["clinical_text"], DEFAULT_TEMPLATE["icd_text"], DEFAULT_TEMPLATE["closing"], now,
                    ),
                )
            draft_columns = {row[1] for row in db.execute("PRAGMA table_info(audit_drafts)").fetchall()}
            from app.first_checks import METRIC_FIELDS
            performance_columns = {row[1] for row in db.execute("PRAGMA table_info(performance_metrics)")}
            for column in METRIC_FIELDS:
                if column not in performance_columns:
                    db.execute(f"ALTER TABLE performance_metrics ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            audit_columns = {row[1] for row in db.execute("PRAGMA table_info(performance_audits)")}
            if "first_check_version" not in audit_columns:
                db.execute("ALTER TABLE performance_audits ADD COLUMN first_check_version INTEGER NOT NULL DEFAULT 0")
            lifecycle_columns_added = False
            if "revision" not in draft_columns:
                db.execute("ALTER TABLE audit_drafts ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            if "finalized_at" not in draft_columns:
                db.execute("ALTER TABLE audit_drafts ADD COLUMN finalized_at TEXT")
                lifecycle_columns_added = True
            if "correction_deadline" not in draft_columns:
                db.execute("ALTER TABLE audit_drafts ADD COLUMN correction_deadline TEXT")
                lifecycle_columns_added = True
            if lifecycle_columns_added:
                for draft in db.execute("SELECT id,status,created_at,updated_at FROM audit_drafts").fetchall():
                    origin = datetime.fromisoformat(draft["updated_at"] if draft["status"] == "finalized" else draft["created_at"])
                    expiry = (origin + timedelta(days=14)).isoformat()
                    if draft["status"] == "finalized":
                        db.execute(
                            "UPDATE audit_drafts SET finalized_at=?,correction_deadline=?,expires_at=? WHERE id=?",
                            (draft["updated_at"], expiry, expiry, draft["id"]),
                        )
                    else:
                        db.execute("UPDATE audit_drafts SET expires_at=? WHERE id=?", (expiry, draft["id"]))
            if db.execute("SELECT COUNT(*) FROM audit_criteria").fetchone()[0] == 0:
                from app.criteria import DEFAULT_CRITERIA, normalize_criterion_alias

                template = db.execute("SELECT * FROM message_templates WHERE id=1").fetchone()
                for position, criterion in enumerate(DEFAULT_CRITERIA, 1):
                    key = criterion["id"]
                    db.execute(
                        """INSERT INTO audit_criteria(
                        id,label_en,label_ar,position,active,message_complete,message_missing,
                        message_na,used_count,created_at,updated_at) VALUES(?,?,?,?,1,?,?,?,1,?,?)""",
                        (key, criterion["label_en"], criterion["label_ar"], position,
                         template[f"{key}_complete"], template[f"{key}_missing"],
                         template[f"{key}_na"], now, now),
                    )
                    for alias in criterion["aliases"]:
                        db.execute(
                            "INSERT INTO audit_criterion_aliases(criterion_id,alias,normalized_alias) VALUES(?,?,?)",
                            (key, alias, normalize_criterion_alias(alias)),
                        )
            cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
            db.execute("DELETE FROM audit_log WHERE created_at < ?", (cutoff,))
            db.execute("DELETE FROM audit_drafts WHERE expires_at <= ?", (now,))

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self.connect() as db:
            return db.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.connect() as db:
            return db.execute(sql, params).fetchall()

    def execute(self, sql: str, params: tuple = ()) -> int:
        with self.connect() as db:
            cursor = db.execute(sql, params)
            return int(cursor.lastrowid or 0)

    def log_event(self, user_id: int, action: str, export_count: int | None = None) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        with self.connect() as db:
            db.execute("DELETE FROM audit_log WHERE created_at < ?", (cutoff,))
            db.execute(
                "INSERT INTO audit_log(user_id,action,export_count,created_at) VALUES(?,?,?,?)",
                (user_id, action, export_count, utcnow()),
            )
