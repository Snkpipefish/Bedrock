"""Databasen åpnes én gang for hele serveren, og ingenting blir stående åpent."""

from __future__ import annotations

import gc
import os
import sqlite3
from pathlib import Path

import pytest

from bedrock.data.store import DataStore
from bedrock.signal_server import create_app
from bedrock.signal_server.config import ServerConfig
from bedrock.signal_server.database import open_store


def test_a_database_that_would_not_open_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Feiler den første åpningen, skal ikke feilen bli stående."""
    init_schema = DataStore._init_schema
    errors = [sqlite3.OperationalError("unable to open database file")]

    def works_the_second_time(self: DataStore) -> None:
        if errors:
            raise errors.pop()
        init_schema(self)

    monkeypatch.setattr(DataStore, "_init_schema", works_the_second_time)
    db = tmp_path / "bedrock.db"
    with pytest.raises(sqlite3.OperationalError):
        open_store(db)
    assert open_store(db) is open_store(db)


def test_the_health_panel_leaves_no_files_open(tmp_path: Path) -> None:
    """Hvert oppslag lot 30 filer stå åpne til Python ryddet. Med mange sider
    samtidig gikk serveren tom for filnumre, og da stopper den."""
    db = tmp_path / "bedrock.db"
    page = create_app(ServerConfig(db_path=db)).test_client()
    gc.disable()
    try:
        health = page.get("/api/ui/pipeline_health").get_json()
        opened = [os.path.realpath(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")]
    finally:
        gc.enable()
    assert health["groups"]
    assert opened.count(str(db)) == 0
