"""Clear audit activity while preserving accounts, doctor contacts and configuration.

Run with the application stopped so in-memory review runs cannot survive the reset.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path


AUDIT_TABLES = (
    "audit_corrections", "performance_reminders", "performance_metrics", "performance_doctors",
    "performance_audits", "audit_drafts", "audit_log",
)
CONFIG_TABLES = ("users", "doctors", "doctor_aliases", "audit_criteria", "audit_criterion_aliases", "message_templates")


def clear_audit_data(path: Path) -> dict:
    path = path.resolve(strict=True)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not set(CONFIG_TABLES).issubset(tables):
            raise ValueError("This is not an initialized Audit Messenger database.")
        protected = {name: db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall() for name in CONFIG_TABLES}
        removed = {}
        for name in AUDIT_TABLES:
            if name in tables:
                removed[name] = db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                db.execute(f'DELETE FROM "{name}"')
        for name, before in protected.items():
            if db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall() != before:
                raise RuntimeError("Reset altered configuration; transaction rolled back.")
        remaining = {name: db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in removed}
        if any(remaining.values()) or db.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("Database reset verification failed; transaction rolled back.")
    return {"removed": removed, "remaining": remaining, "accounts_and_settings_preserved": True}


if __name__ == "__main__":
    from app.config import get_settings
    print(json.dumps(clear_audit_data(get_settings().database_path)))
