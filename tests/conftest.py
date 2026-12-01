from pathlib import Path

import pytest

from app.config import Settings
from app.database import Database


@pytest.fixture(autouse=True)
def synthetic_directory(monkeypatch, request):
    if request.node.get_closest_marker("empty_directory"):
        return
    from tests.synthetic import seed_doctors
    original = Database.initialize

    def initialize(database, password):
        original(database, password)
        seed_doctors(database)

    monkeypatch.setattr(Database, "initialize", initialize)


@pytest.fixture()
def database(tmp_path: Path) -> Database:
    db = Database(tmp_path / "app.db")
    db.initialize("Temporary123!")
    return db


@pytest.fixture()
def app_settings(tmp_path: Path) -> Settings:
    return Settings(
        database_path=tmp_path / "web.db",
        secret_key="test-secret-key-that-is-long-enough",
        initial_admin_password="Temporary123!",
        cookie_secure=False,
        run_ttl_seconds=1800,
        max_upload_bytes=20 * 1024 * 1024,
        draft_encryption_key="test-only-draft-key",
        raw_draft_ttl_seconds=14 * 24 * 60 * 60,
    )
