"""Tester for `/api/ui/bot_status` endpoint (sub-fase 12.9 D5).

Verifiserer at endpointet leverer service-state + daily-loss + last-trade +
signals_bot.json-alder, og at missing files håndteres tolerant uten 500.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import Flask

from bedrock.bot.config import load_bot_config
from bedrock.bot.exit import DEFAULT_TRADE_LOG_PATH as BOT_TRADE_LOG_PATH
from bedrock.signal_server import create_app
from bedrock.signal_server.config import ServerConfig


def _make_app(*, bot_state_dir: Path, signals_bot_path: Path | None = None) -> Flask:
    cfg = ServerConfig(
        bot_state_dir=bot_state_dir,
        trade_log_path=bot_state_dir / "signal_log.json",
        signals_bot_path=signals_bot_path or (bot_state_dir / "signals_bot.json"),
    )
    return create_app(cfg)


def _trade(
    instrument: str,
    direction: str,
    horizon: str,
    closed_at: str | None,
    **pnl: object,
) -> dict[str, object]:
    """En linje i handelsloggen, slik boten skriver den."""
    return {
        "timestamp": "2026-05-01 12:00 timezone.utc",
        "signal": {"instrument": instrument, "direction": direction, "horizon": horizon},
        "closed_at": closed_at,
        "result": "win" if closed_at else None,
        "pnl": {"pnl_usd": 12.34, "pips": 3.0, **pnl} if closed_at else None,
    }


def _write_trade_log(bot_dir: Path, entries: list[dict[str, object]]) -> None:
    (bot_dir / "signal_log.json").write_text(json.dumps({"entries": entries}))


@pytest.fixture
def client(tmp_path: Path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    signals_bot = tmp_path / "signals_bot.json"
    app = _make_app(bot_state_dir=bot_dir, signals_bot_path=signals_bot)
    return app.test_client(), bot_dir, signals_bot


def test_bot_status_missing_everything(client) -> None:
    """Ingen state-filer + ingen systemd → endpoint svarer 200 m/ defaults."""
    c, _bot_dir, _signals = client
    with patch("bedrock.signal_server.endpoints.ui._systemctl_user_is_active") as mock:
        mock.return_value = ("inactive", "dead")
        resp = c.get("/api/ui/bot_status")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["service"]["state"] == "inactive"
    assert body["service"]["sub_state"] == "dead"
    assert body["service"]["name"] == "bedrock-bot.service"
    assert body["daily_loss"] == {}
    assert body["last_trade"] is None
    assert body["signals_bot"]["exists"] is False
    assert body["signals_bot"]["age_seconds"] is None
    assert "last_check" in body


def test_bot_status_with_daily_loss_and_trade(client, tmp_path: Path) -> None:
    """Når state-filer finnes, parser endpointet dem korrekt."""
    c, bot_dir, signals = client

    daily = bot_dir / "daily_loss_state.json"
    daily.write_text(json.dumps({"date": "2026-05-01", "daily_loss": 42.50}))

    _write_trade_log(
        bot_dir,
        [
            _trade("AUDUSD", "BUY", "SCALP", None),
            _trade("GOLD", "SELL", "SWING", "2026-05-01 15:30 timezone.utc", pnl_real=True),
        ],
    )

    signals.write_text("[]")

    with patch("bedrock.signal_server.endpoints.ui._systemctl_user_is_active") as mock:
        mock.return_value = ("active", "running")
        resp = c.get("/api/ui/bot_status")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["service"]["state"] == "active"
    assert body["service"]["sub_state"] == "running"
    assert body["daily_loss"]["date"] == "2026-05-01"
    assert body["daily_loss"]["daily_loss"] == 42.50
    assert body["daily_loss"]["currency"] == "NOK"
    assert body["last_trade"] == {
        "instrument": "GOLD",
        "direction": "SELL",
        "horizon": "SWING",
        "result": "win",
        "pnl_usd": 12.34,
        "currency": "NOK",
        "closed_at": "2026-05-01T15:30:00+00:00",
    }
    assert body["signals_bot"]["exists"] is True
    assert body["signals_bot"]["age_seconds"] is not None
    assert body["signals_bot"]["age_seconds"] >= 0


def test_bot_status_corrupt_daily_loss_tolerated(client) -> None:
    """Korrupt daily_loss_state.json → returneres som tom dict, ikke 500."""
    c, bot_dir, _signals = client
    (bot_dir / "daily_loss_state.json").write_text("not-json")

    with patch("bedrock.signal_server.endpoints.ui._systemctl_user_is_active") as mock:
        mock.return_value = ("inactive", "dead")
        resp = c.get("/api/ui/bot_status")
    assert resp.status_code == 200
    assert resp.get_json()["daily_loss"] == {}


def test_bot_status_empty_trade_log(client) -> None:
    """Tom handelslogg → last_trade=None, ikke 500."""
    c, bot_dir, _signals = client
    (bot_dir / "signal_log.json").write_text("")

    with patch("bedrock.signal_server.endpoints.ui._systemctl_user_is_active") as mock:
        mock.return_value = ("inactive", "dead")
        resp = c.get("/api/ui/bot_status")
    assert resp.status_code == 200
    assert resp.get_json()["last_trade"] is None


def test_last_trade_is_the_one_closed_last_not_opened_last(client) -> None:
    """Loggen er sortert på når handlene ble åpnet, og MAKRO står lenge åpen."""
    c, bot_dir, _signals = client
    _write_trade_log(
        bot_dir,
        [
            _trade("Sugar", "BUY", "MAKRO", None),
            _trade("SILVER", "SELL", "SWING", "2026-12-29 08:40 timezone.utc"),
            _trade("US100", "BUY", "SWING", "2026-12-28 07:17 timezone.utc"),
            _trade("EURUSD", "SELL", "MAKRO", "2026-12-30 13:05 timezone.utc"),
        ],
    )

    with patch("bedrock.signal_server.endpoints.ui._systemctl_user_is_active") as mock:
        mock.return_value = ("active", "running")
        bot_status = c.get("/api/ui/bot_status").get_json()
    widget = c.get("/api/ui/widget").get_json()

    for last in (bot_status["last_trade"], widget["bot"]["last_close"]):
        assert (last["instrument"], last["closed_at"]) == ("EURUSD", "2026-12-30T13:05:00+00:00")
    assert widget["bot"]["open_positions"] == 1


def test_last_trade_with_an_old_estimate_says_dollars(client) -> None:
    c, bot_dir, _signals = client
    _write_trade_log(bot_dir, [_trade("GOLD", "BUY", "SWING", "2026-05-04 10:03 timezone.utc")])

    with patch("bedrock.signal_server.endpoints.ui._systemctl_user_is_active") as mock:
        mock.return_value = ("active", "running")
        last = c.get("/api/ui/bot_status").get_json()["last_trade"]
    assert (last["pnl_usd"], last["currency"]) == (12.34, "USD")


def test_last_trade_shows_a_time_it_cannot_read_as_it_stands(client) -> None:
    c, bot_dir, _signals = client
    _write_trade_log(bot_dir, [_trade("GOLD", "BUY", "SWING", "4. mai 2026")])
    widget = c.get("/api/ui/widget").get_json()
    assert widget["bot"]["last_close"]["closed_at"] == "4. mai 2026"


def test_page_reads_the_same_trade_log_as_the_bot_writes() -> None:
    """Siden lette fra mai til desember 2026 etter en fil boten ikke skriver."""
    written = BOT_TRADE_LOG_PATH.relative_to(Path.home() / "bedrock")
    assert ServerConfig().trade_log_path == written


def test_page_uses_the_same_account_currency_as_the_bot() -> None:
    bot_yaml = Path(__file__).parents[2] / "config" / "bot.yaml"
    sizing = load_bot_config(bot_yaml).reloadable.sizing
    assert ServerConfig().account_currency == sizing.account_currency


def test_bot_status_systemctl_unavailable_no_proc(client) -> None:
    """systemctl + /proc-fallback begge negative → state=inactive."""
    c, _bot_dir, _signals = client

    with (
        patch("subprocess.run", side_effect=FileNotFoundError),
        patch(
            "bedrock.signal_server.endpoints.ui._bedrock_bot_proc_running",
            return_value=False,
        ),
    ):
        resp = c.get("/api/ui/bot_status")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["service"]["state"] == "inactive"
    assert body["service"]["sub_state"] == "dead"


def test_bot_status_proc_fallback_when_systemctl_silent(client) -> None:
    """systemctl gir tomme felter → /proc-fallback rapporterer running hvis bot-pid finnes."""
    c, _bot_dir, _signals = client

    fake_result = type("R", (), {"stdout": "ActiveState=\nSubState=\n", "returncode": 0})()
    with (
        patch("subprocess.run", return_value=fake_result),
        patch(
            "bedrock.signal_server.endpoints.ui._bedrock_bot_proc_running",
            return_value=True,
        ),
    ):
        resp = c.get("/api/ui/bot_status")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["service"]["state"] == "active"
    assert body["service"]["sub_state"] == "running"


def test_pipeline_health_includes_horizons(tmp_path: Path) -> None:
    """`/api/ui/pipeline_health` har `horizons`-felt per § 20.2 mapping."""
    cfg = ServerConfig(
        fetch_config_path=Path("config/fetch.yaml"),
    )
    app = create_app(cfg)
    c = app.test_client()
    resp = c.get("/api/ui/pipeline_health")
    assert resp.status_code == 200
    body = resp.get_json()

    found_known = False
    for grp in body.get("groups", []):
        for src in grp.get("sources", []):
            assert "horizons" in src, f"{src['name']} mangler horizons-felt"
            assert isinstance(src["horizons"], list)
            if src["name"] == "calendar_ff":
                assert src["horizons"] == ["Sw", "Sc"]
                found_known = True
            if src["name"] == "prices":
                assert "M" in src["horizons"]
                assert "Sw" in src["horizons"]
                assert "Sc" in src["horizons"]
            # Per § 20.2: COT er primærkilde alle 3 horisonter
            # (M=percentil, Sw=delta, Sc=fre-release-event)
            if src["name"] == "cot_disaggregated":
                assert src["horizons"] == ["M", "Sw", "Sc"]
            # Crop_progress er mandag-release → scalp-event også
            if src["name"] == "crop_progress":
                assert "Sc" in src["horizons"]
            # Crypto_sentiment: intra-day, ikke macro
            if src["name"] == "crypto_sentiment":
                assert src["horizons"] == ["Sw", "Sc"]
    assert found_known, "calendar_ff burde være i fetch.yaml + horisont-mapping"
