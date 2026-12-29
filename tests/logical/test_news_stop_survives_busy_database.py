"""Boten skal få nyhetsstoppen også når et annet program skriver i databasen.

Serveren gikk gjennom tabellene på nytt ved hver forespørsel, og det krever
skrivelåsen. Var låsen opptatt i mer enn fem sekunder, fikk boten setupene uten
nyhetsstoppen. Det skjedde fire ganger i desember 2026. Nå gjør serveren det én
gang, og klarer seg uten hvis låsen er opptatt da.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pandas as pd
import pytest
import yaml

from bedrock.data.store import DataStore
from bedrock.signal_server import create_app
from bedrock.signal_server.config import ServerConfig


@pytest.mark.parametrize("just_started", [False, True])
def test_bot_gets_the_news_stop_while_another_program_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, just_started: bool
) -> None:
    db = tmp_path / "bedrock.db"
    now = datetime.now(timezone.utc)
    DataStore(db).append_econ_events(
        pd.DataFrame(
            [
                {
                    "event_ts": now + timedelta(minutes=30),
                    "country": "USD",
                    "title": "Non-Farm Employment Change",
                    "impact": "High",
                    "forecast": None,
                    "previous": None,
                    "fetched_at": now,
                }
            ]
        )
    )
    signals = tmp_path / "signals_bot.json"
    signals.write_text("[]", encoding="utf-8")
    whitelist = tmp_path / "bot_whitelist.yaml"
    whitelist.write_text(yaml.safe_dump({"mapping": {"Gold": "GOLD", "EURUSD": "EURUSD"}}))
    usda = tmp_path / "usda.yaml"
    usda.write_text("prospective_plantings: []\n")
    bot = create_app(
        ServerConfig(
            signals_bot_path=signals,
            db_path=db,
            bot_whitelist_path=whitelist,
            usda_calendar_path=usda,
        )
    ).test_client()

    def stopped_by_news() -> set[str]:
        state = bot.get("/bot/signals").get_json()["global_state"]
        assert "event_blackout_error" not in state
        return set(state["event_blackout"])

    if not just_started:
        assert stopped_by_news() == {"GOLD", "EURUSD"}
    other_program = sqlite3.connect(db, isolation_level=None)
    other_program.execute("BEGIN IMMEDIATE")
    # Ellers venter serveren fem sekunder på låsen.
    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, timeout=0.1))
    try:
        assert stopped_by_news() == {"GOLD", "EURUSD"}
    finally:
        other_program.execute("ROLLBACK")
        other_program.close()
