from __future__ import annotations

import os
import hashlib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_path: Path
    secret_key: str
    initial_admin_password: str
    cookie_secure: bool
    run_ttl_seconds: int = 1800
    max_upload_bytes: int = 20 * 1024 * 1024
    draft_encryption_key: str = ""
    raw_draft_ttl_seconds: int = 14 * 24 * 60 * 60

    def encryption_key_bytes(self) -> bytes:
        """Return a stable 256-bit key without storing the source secret in SQLite."""
        source = self.draft_encryption_key.strip()
        if not source:
            raise RuntimeError("APP_DRAFT_ENCRYPTION_KEY must be configured.")
        return hashlib.sha256(source.encode("utf-8")).digest()


def get_settings() -> Settings:
    from app.security import validate_password

    secret = os.getenv("APP_SECRET_KEY", "").strip()
    encryption_key = os.getenv("APP_DRAFT_ENCRYPTION_KEY", "").strip()
    password = os.getenv("APP_INITIAL_ADMIN_PASSWORD", "")
    for name, value in (("APP_SECRET_KEY", secret), ("APP_DRAFT_ENCRYPTION_KEY", encryption_key)):
        if len(value) < 32 or value.startswith("replace-"):
            raise RuntimeError(f"{name} must be a unique random secret of at least 32 characters. Run scripts/configure.py.")
    if secret == encryption_key:
        raise RuntimeError("APP_SECRET_KEY and APP_DRAFT_ENCRYPTION_KEY must be different.")
    if validate_password(password) or password.startswith("replace-"):
        raise RuntimeError("APP_INITIAL_ADMIN_PASSWORD must contain letters and numbers and be at least 10 characters.")
    data_dir = Path(os.getenv("APP_DATA_DIR", "data"))
    return Settings(
        database_path=data_dir / "app.db",
        secret_key=secret,
        initial_admin_password=password,
        cookie_secure=os.getenv("APP_COOKIE_SECURE", "false").lower() in {"1", "true", "yes"},
        run_ttl_seconds=int(os.getenv("APP_RUN_TTL_SECONDS", "1800")),
        max_upload_bytes=int(os.getenv("APP_MAX_UPLOAD_BYTES", str(20 * 1024 * 1024))),
        draft_encryption_key=encryption_key,
        raw_draft_ttl_seconds=int(os.getenv("APP_RAW_DRAFT_TTL_SECONDS", str(14 * 24 * 60 * 60))),
    )
