"""Tester for signal_server/endpoints/ui.py (Fase 9 runde 1 session 47).

Dekker:
- GET / serverer index.html
- GET / returnerer 404 hvis web_root mangler index.html
- GET /assets/<path> serverer statiske filer
- GET /api/ui/trade_log: fersk fil → entries + total_count
- GET /api/ui/trade_log med ?limit=N kutter resultatet
- GET /api/ui/trade_log: manglende fil → tom liste (graceful)
- GET /api/ui/trade_log: ugyldig JSON → tom liste (logger warning)
- GET /api/ui/trade_log/summary: KPI-aggregat riktig regnet
- GET /api/ui/trade_log/summary: wins/losses/managed/open-fordeling
- GET /api/ui/trade_log/summary: total_pnl summerer både positive og negative
- GET /api/ui/trade_log/summary: win_rate regnes på closed-trades
"""

from __future__ import annotations

import json
import subprocess
from datetime import timezone
from pathlib import Path
from typing import Any

import pytest
from flask.testing import FlaskClient

from bedrock.signal_server.app import create_app
from bedrock.signal_server.config import ServerConfig
from bedrock.signal_server.endpoints import ui
from bedrock.signal_server.endpoints.ui import _parse_decisions


@pytest.fixture
def web_root(tmp_path: Path) -> Path:
    """Opprett web_root med minimum index.html + assets/ for tester."""
    root = tmp_path / "web"
    root.mkdir()
    (root / "index.html").write_text("<html><body>Skipsloggen</body></html>")
    (root / "admin.html").write_text("<html><body>Admin rule editor</body></html>")
    (root / "widget.html").write_text("<html><body>Widget panel</body></html>")
    (root / "assets").mkdir()
    (root / "assets" / "app.js").write_text("console.log('hei');")
    (root / "assets" / "style.css").write_text("body { color: red; }")
    return root


@pytest.fixture
def trade_log_path(tmp_path: Path) -> Path:
    return tmp_path / "signal_log.json"


@pytest.fixture
def signals_path(tmp_path: Path) -> Path:
    return tmp_path / "signals.json"


@pytest.fixture
def agri_signals_path(tmp_path: Path) -> Path:
    return tmp_path / "agri_signals.json"


@pytest.fixture
def fetch_config_path(tmp_path: Path) -> Path:
    """Minimal fetch.yaml for Kartrommet-tester."""
    path = tmp_path / "fetch.yaml"
    path.write_text(
        """
fetchers:
  prices:
    module: bedrock.fetch.prices
    cron: "40 * * * 1-5"
    stale_hours: 30
    on_failure: retry_with_backoff
    table: prices
    ts_column: ts
  cot_disaggregated:
    module: bedrock.fetch.cot_cftc
    cron: "0 22 * * 5"
    stale_hours: 168
    on_failure: log_and_skip
    table: cot_disaggregated
    ts_column: report_date
  weather:
    module: bedrock.fetch.weather
    cron: "0 3 * * *"
    stale_hours: 30
    on_failure: retry_with_backoff
    table: weather
    ts_column: date
  unknown_fetcher:
    module: bedrock.fetch.custom
    cron: "0 * * * *"
    stale_hours: 12
    on_failure: log_and_skip
    table: custom
    ts_column: ts
""".strip()
    )
    return path


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


@pytest.fixture
def signals_bot_path(tmp_path: Path) -> Path:
    return tmp_path / "signals_bot.json"


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    root.mkdir()
    return root


@pytest.fixture
def app_with_config(
    web_root: Path,
    trade_log_path: Path,
    signals_path: Path,
    agri_signals_path: Path,
    fetch_config_path: Path,
    db_path: Path,
    signals_bot_path: Path,
    data_root: Path,
):
    cfg = ServerConfig(
        web_root=web_root,
        trade_log_path=trade_log_path,
        signals_path=signals_path,
        agri_signals_path=agri_signals_path,
        fetch_config_path=fetch_config_path,
        db_path=db_path,
        signals_bot_path=signals_bot_path,
        data_root=data_root,
    )
    return create_app(cfg)


@pytest.fixture
def client(app_with_config) -> FlaskClient:
    return app_with_config.test_client()


# ─────────────────────────────────────────────────────────────
# Static: index.html + assets
# ─────────────────────────────────────────────────────────────


def test_index_serves_html(client: FlaskClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert b"Skipsloggen" in r.data


def test_index_404_when_missing(tmp_path: Path) -> None:
    """web_root finnes men index.html mangler → 404."""
    empty = tmp_path / "web_empty"
    empty.mkdir()
    cfg = ServerConfig(web_root=empty, trade_log_path=tmp_path / "x.json")
    app = create_app(cfg)
    r = app.test_client().get("/")
    assert r.status_code == 404


def test_admin_serves_html(client: FlaskClient) -> None:
    """Fase 9 runde 3 session 54: /admin serverer admin.html. Ikke
    linket fra index.html — bruker når den via direkte URL + kode-gate."""
    r = client.get("/admin")
    assert r.status_code == 200
    assert b"Admin rule editor" in r.data


def test_admin_404_when_missing(tmp_path: Path) -> None:
    """web_root finnes men admin.html mangler → 404."""
    empty = tmp_path / "web_no_admin"
    empty.mkdir()
    (empty / "index.html").write_text("<html></html>")
    cfg = ServerConfig(web_root=empty, trade_log_path=tmp_path / "x.json")
    app = create_app(cfg)
    r = app.test_client().get("/admin")
    assert r.status_code == 404


def test_assets_serves_js(client: FlaskClient) -> None:
    r = client.get("/assets/app.js")
    assert r.status_code == 200
    assert b"console.log" in r.data


def test_assets_serves_css(client: FlaskClient) -> None:
    r = client.get("/assets/style.css")
    assert r.status_code == 200
    assert b"color: red" in r.data


def test_assets_404_for_missing_file(client: FlaskClient) -> None:
    r = client.get("/assets/does-not-exist.js")
    assert r.status_code == 404


# ─────────────────────────────────────────────────────────────
# /api/ui/trade_log
# ─────────────────────────────────────────────────────────────


def _write_log(path: Path, entries: list[dict]) -> None:
    path.write_text(
        json.dumps({"entries": entries, "last_updated": "2026-04-24 12:00 timezone.utc"})
    )


def test_trade_log_returns_entries(client: FlaskClient, trade_log_path: Path) -> None:
    _write_log(
        trade_log_path,
        [
            {
                "timestamp": "2026-04-24 10:00 timezone.utc",
                "signal": {"id": "a", "instrument": "EURUSD"},
                "result": "win",
                "pnl": {"pnl_usd": 12.5},
            },
            {
                "timestamp": "2026-04-24 11:00 timezone.utc",
                "signal": {"id": "b", "instrument": "GOLD"},
                "result": None,
            },
        ],
    )
    r = client.get("/api/ui/trade_log")
    assert r.status_code == 200
    data = r.get_json()
    assert data["total_count"] == 2
    assert len(data["entries"]) == 2
    assert data["entries"][0]["signal"]["id"] == "a"
    assert data["last_updated"] == "2026-04-24 12:00 timezone.utc"


def test_trade_log_limit_truncates(client: FlaskClient, trade_log_path: Path) -> None:
    _write_log(trade_log_path, [{"signal": {"id": f"s{i}"}, "result": "win"} for i in range(10)])
    r = client.get("/api/ui/trade_log?limit=3")
    data = r.get_json()
    assert data["total_count"] == 10
    assert len(data["entries"]) == 3


def test_trade_log_limit_keeps_old_trades_that_are_still_open(
    client: FlaskClient, trade_log_path: Path
) -> None:
    """En posisjon fra september lå utenfor de 100 nyeste og manglet i lista."""
    closed = [{"signal": {"id": f"s{i}"}, "result": "win"} for i in range(5)]
    _write_log(trade_log_path, [*closed, {"signal": {"id": "gammel"}, "result": None}])
    data = client.get("/api/ui/trade_log?limit=2").get_json()
    assert [e["signal"]["id"] for e in data["entries"]] == ["s0", "s1", "gammel"]


def test_trade_log_invalid_limit_ignored(client: FlaskClient, trade_log_path: Path) -> None:
    _write_log(trade_log_path, [{"signal": {"id": "x"}}])
    r = client.get("/api/ui/trade_log?limit=not-a-number")
    assert r.status_code == 200
    assert len(r.get_json()["entries"]) == 1


def test_trade_log_missing_file_returns_empty(client: FlaskClient) -> None:
    r = client.get("/api/ui/trade_log")
    assert r.status_code == 200
    data = r.get_json()
    assert data["entries"] == []
    assert data["total_count"] == 0
    assert data["last_updated"] is None


def test_trade_log_invalid_json_returns_empty(
    client: FlaskClient,
    trade_log_path: Path,
) -> None:
    trade_log_path.write_text("{ not valid json")
    r = client.get("/api/ui/trade_log")
    assert r.status_code == 200
    assert r.get_json()["entries"] == []


def test_trade_log_non_dict_toplevel(
    client: FlaskClient,
    trade_log_path: Path,
) -> None:
    """Top-level array i stedet for dict → graceful tom."""
    trade_log_path.write_text(json.dumps(["a", "b"]))
    r = client.get("/api/ui/trade_log")
    assert r.status_code == 200
    assert r.get_json()["entries"] == []


# ─────────────────────────────────────────────────────────────
# /api/ui/trade_log/summary
# ─────────────────────────────────────────────────────────────


def test_summary_empty_when_no_trades(client: FlaskClient) -> None:
    r = client.get("/api/ui/trade_log/summary")
    data = r.get_json()
    assert data["total"] == 0
    assert data["open"] == 0
    assert data["wins"] == 0
    assert data["losses"] == 0
    assert data["win_rate"] == 0.0
    assert data["total_pnl_usd"] == 0.0


def test_summary_counts_results(
    client: FlaskClient,
    trade_log_path: Path,
) -> None:
    _write_log(
        trade_log_path,
        [
            {"result": "win", "pnl": {"pnl_usd": 10.0, "pnl_ccy": "NOK"}},
            {"result": "win", "pnl": {"pnl_usd": 5.5, "pnl_ccy": "NOK"}},
            {"result": "loss", "pnl": {"pnl_usd": -7.25, "pnl_ccy": "NOK"}},
            {"result": "managed", "pnl": {"pnl_usd": 0.0, "pnl_ccy": "NOK"}},
            {"result": None},  # åpen
        ],
    )
    r = client.get("/api/ui/trade_log/summary")
    data = r.get_json()
    assert data["total"] == 5
    assert data["open"] == 1
    assert data["closed"] == 4
    assert data["wins"] == 2
    assert data["losses"] == 1
    assert data["managed"] == 1
    # PnL-sum: 10 + 5.5 - 7.25 + 0 = 8.25
    assert data["total_pnl_usd"] == 8.25
    # win_rate = 2/4 = 0.5
    assert data["win_rate"] == 0.5


def test_summary_handles_missing_pnl(
    client: FlaskClient,
    trade_log_path: Path,
) -> None:
    """Entries uten pnl-felt skal ikke krasje."""
    _write_log(
        trade_log_path,
        [
            {"result": "win"},  # ingen pnl-dict
            {"result": "loss", "pnl": {}},  # tom pnl
            {"result": "win", "pnl": {"pnl_usd": 2.5, "pnl_ccy": "NOK"}},
        ],
    )
    r = client.get("/api/ui/trade_log/summary")
    data = r.get_json()
    assert data["total"] == 3
    assert data["wins"] == 2
    assert data["total_pnl_usd"] == 2.5


def test_summary_ignores_non_numeric_pnl(
    client: FlaskClient,
    trade_log_path: Path,
) -> None:
    _write_log(
        trade_log_path,
        [
            {"result": "win", "pnl": {"pnl_usd": "not a number", "pnl_ccy": "NOK"}},
            {"result": "win", "pnl": {"pnl_usd": 3.0, "pnl_ccy": "NOK"}},
        ],
    )
    r = client.get("/api/ui/trade_log/summary")
    data = r.get_json()
    assert data["total_pnl_usd"] == 3.0
    assert data["pnl_left_out"] == 0


# De fire slagene beløp som finnes i den ekte handelsloggen.
_FROM_BROKER = {"close_price": 1.08, "pips": -39.2, "pnl_usd": -2164.12, "pnl_real": True}
_FILLED_IN_LATER = {
    "backfilled": True,
    "close_price": 1.09,
    "commission": 0.0,
    "gross_profit": 512.4,
    "pnl_usd": 500.0,
    "swap": -12.4,
}
_WITH_CURRENCY = {**_FROM_BROKER, "pnl_usd": -335.88, "pnl_ccy": "NOK"}
_OLD_ESTIMATE = {"close_price": 1.07, "pips": 12.0, "pnl_usd": 44.0}


def test_summary_adds_only_amounts_in_the_account_currency(
    client: FlaskClient,
    trade_log_path: Path,
) -> None:
    """Kroner og dollar kan ikke legges sammen (siden gjorde det til 2026-12-29)."""
    amounts = (_FROM_BROKER, _FILLED_IN_LATER, _WITH_CURRENCY, _OLD_ESTIMATE)
    _write_log(trade_log_path, [{"result": "loss", "pnl": pnl} for pnl in amounts])

    data = client.get("/api/ui/trade_log/summary").get_json()
    assert data["total_pnl_usd"] == -2000.0  # -2164,12 + 500 - 335,88
    assert data["currency"] == "NOK"
    assert data["pnl_left_out"] == 1
    assert data["closed"] == 4


def test_trade_log_says_which_currency_each_amount_is_in(
    client: FlaskClient,
    trade_log_path: Path,
) -> None:
    amounts = (_FROM_BROKER, _FILLED_IN_LATER, _WITH_CURRENCY, _OLD_ESTIMATE)
    _write_log(
        trade_log_path,
        [{"result": "loss", "pnl": pnl} for pnl in amounts] + [{"result": None, "pnl": None}],
    )
    before = trade_log_path.read_text()

    entries = client.get("/api/ui/trade_log").get_json()["entries"]
    assert [e["pnl"]["pnl_ccy"] for e in entries[:4]] == ["NOK", "NOK", "NOK", "USD"]
    assert [e["pnl"]["pnl_usd"] for e in entries[:4]] == [-2164.12, 500.0, -335.88, 44.0]
    assert entries[4]["pnl"] is None
    assert trade_log_path.read_text() == before


# ─────────────────────────────────────────────────────────────
# /api/ui/setups/financial (session 48)
# /api/ui/setups/agri (session 49 — endepunktet finnes allerede)
# ─────────────────────────────────────────────────────────────


def _write_signals(path: Path, entries: list[dict]) -> None:
    path.write_text(json.dumps(entries))


def test_setups_financial_empty_when_file_missing(client: FlaskClient) -> None:
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    assert r.status_code == 200
    data = r.get_json()
    assert data["setups"] == []
    assert data["total_count"] == 0
    assert data["visible_count"] == 0


def test_setups_financial_returns_entries(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    _write_signals(
        signals_path,
        [
            {
                "instrument": "EURUSD",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 3.5,
                "grade": "B",
            },
            {
                "instrument": "GOLD",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 4.2,
                "grade": "A",
            },
        ],
    )
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    data = r.get_json()
    assert data["total_count"] == 2
    assert data["visible_count"] == 2
    assert len(data["setups"]) == 2


def test_setups_financial_sorts_by_grade_then_score(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    """A+ før A før B; innen samme grade: høyere score først."""
    _write_signals(
        signals_path,
        [
            {
                "instrument": "X1",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 3.0,
                "grade": "B",
            },
            {
                "instrument": "X2",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 4.5,
                "grade": "A+",
            },
            {
                "instrument": "X3",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 4.0,
                "grade": "A",
            },
            {
                "instrument": "X4",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 5.0,
                "grade": "A",
            },
        ],
    )
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    setups = r.get_json()["setups"]
    assert [s["instrument"] for s in setups] == ["X2", "X4", "X3", "X1"]


def test_setups_financial_hides_invalidated(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    _write_signals(
        signals_path,
        [
            {
                "instrument": "EURUSD",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 3.0,
                "grade": "A",
                "invalidated": True,
            },
            {
                "instrument": "GOLD",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 2.5,
                "grade": "B",
            },
        ],
    )
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    data = r.get_json()
    assert data["total_count"] == 2
    assert data["visible_count"] == 1
    assert data["setups"][0]["instrument"] == "GOLD"


def test_setups_financial_limit_truncates(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    _write_signals(
        signals_path,
        [
            {
                "instrument": f"X{i}",
                "direction": "BUY",
                "horizon": "SWING",
                "score": float(10 - i),
                "grade": "A",
            }
            for i in range(10)
        ],
    )
    r = client.get("/api/ui/setups/financial?limit=3&include_unpublished=1")
    data = r.get_json()
    assert data["visible_count"] == 3
    # Høyeste score først → X0, X1, X2
    assert [s["instrument"] for s in data["setups"]] == ["X0", "X1", "X2"]


def test_setups_financial_invalid_limit_returns_all(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    _write_signals(
        signals_path,
        [{"instrument": "X", "direction": "BUY", "horizon": "SWING", "score": 3.0, "grade": "A"}],
    )
    r = client.get("/api/ui/setups/financial?limit=abc&include_unpublished=1")
    assert len(r.get_json()["setups"]) == 1


def test_setups_financial_corrupt_file_returns_empty(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    signals_path.write_text("{ not valid json")
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    assert r.status_code == 200
    assert r.get_json()["setups"] == []


def test_setups_financial_non_list_toplevel(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    signals_path.write_text(json.dumps({"foo": "bar"}))
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    assert r.get_json()["setups"] == []


def test_setups_financial_skips_non_dict_rows(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    """Ugyldige rader (ikke-dict) filtreres ut."""
    signals_path.write_text(
        json.dumps(
            [
                "not a dict",
                {
                    "instrument": "OK",
                    "direction": "BUY",
                    "horizon": "SWING",
                    "score": 3.0,
                    "grade": "A",
                },
                None,
            ]
        )
    )
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    data = r.get_json()
    assert data["total_count"] == 1
    assert len(data["setups"]) == 1


def test_setups_agri_reads_agri_path(
    client: FlaskClient,
    agri_signals_path: Path,
    signals_path: Path,
) -> None:
    """Agri-endepunktet leser fra agri_signals_path, ikke signals_path."""
    _write_signals(
        signals_path,
        [
            {
                "instrument": "EURUSD",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 3.0,
                "grade": "A",
            }
        ],
    )
    _write_signals(
        agri_signals_path,
        [
            {
                "instrument": "Corn",
                "asset_class": "grains",
                "direction": "BUY",
                "horizon": "MAKRO",
                "score": 4.0,
                "grade": "A",
            },
            {
                "instrument": "Wheat",
                "asset_class": "grains",
                "direction": "SELL",
                "horizon": "SWING",
                "score": 2.5,
                "grade": "B",
            },
        ],
    )
    r = client.get("/api/ui/setups/agri?include_unpublished=1")
    data = r.get_json()
    assert data["total_count"] == 2
    assert [s["instrument"] for s in data["setups"]] == ["Corn", "Wheat"]


def test_setups_agri_empty_when_file_missing(client: FlaskClient) -> None:
    r = client.get("/api/ui/setups/agri?include_unpublished=1")
    assert r.status_code == 200
    assert r.get_json()["setups"] == []


def test_setups_financial_filters_out_agri_asset_classes(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    """Defensiv filter: signals.json polluted med softs/grains skal
    ikke lekke til finans-fanen. Skjedde i praksis når et manuelt
    `bedrock signals-all --no-split` overskrev fila."""
    _write_signals(
        signals_path,
        [
            {
                "instrument": "EURUSD",
                "asset_class": "fx",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 3.0,
                "grade": "A",
            },
            {
                "instrument": "Sugar",
                "asset_class": "softs",
                "direction": "BUY",
                "horizon": "MAKRO",
                "score": 4.0,
                "grade": "A",
            },
            {
                "instrument": "Corn",
                "asset_class": "grains",
                "direction": "SELL",
                "horizon": "MAKRO",
                "score": 3.5,
                "grade": "B",
            },
        ],
    )
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    data = r.get_json()
    assert data["total_count"] == 1
    assert [s["instrument"] for s in data["setups"]] == ["EURUSD"]


def test_setups_agri_filters_out_financial_asset_classes(
    client: FlaskClient,
    agri_signals_path: Path,
) -> None:
    """Symmetri-test: agri-fanen viser kun softs/grains uansett."""
    _write_signals(
        agri_signals_path,
        [
            {
                "instrument": "Corn",
                "asset_class": "grains",
                "direction": "BUY",
                "horizon": "MAKRO",
                "score": 4.0,
                "grade": "A",
            },
            {
                "instrument": "EURUSD",
                "asset_class": "fx",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 3.0,
                "grade": "A",
            },
        ],
    )
    r = client.get("/api/ui/setups/agri?include_unpublished=1")
    data = r.get_json()
    assert data["total_count"] == 1
    assert [s["instrument"] for s in data["setups"]] == ["Corn"]


def test_setups_passes_through_setup_dict(
    client: FlaskClient,
    signals_path: Path,
) -> None:
    """`setup`-dict passerer uendret til frontend."""
    _write_signals(
        signals_path,
        [
            {
                "instrument": "GOLD",
                "direction": "BUY",
                "horizon": "SWING",
                "score": 4.0,
                "grade": "A",
                "setup": {"entry": 2050.25, "stop_loss": 2040.0, "target_1": 2070.0, "rr_t1": 2.5},
            },
        ],
    )
    r = client.get("/api/ui/setups/financial?include_unpublished=1")
    setup = r.get_json()["setups"][0]["setup"]
    assert setup["entry"] == 2050.25
    assert setup["stop_loss"] == 2040.0
    assert setup["target_1"] == 2070.0
    assert setup["rr_t1"] == 2.5


# ─────────────────────────────────────────────────────────────
# /api/ui/pipeline_health (session 50 — Kartrommet)
# ─────────────────────────────────────────────────────────────


def test_pipeline_health_empty_db_all_missing(client: FlaskClient) -> None:
    """Tom database (ingen observasjoner) → alle kilder status='missing'."""
    r = client.get("/api/ui/pipeline_health")
    assert r.status_code == 200
    data = r.get_json()
    assert "groups" in data
    # Alle fetchere fra fetch_config_path skal være "missing"
    all_sources = [s for g in data["groups"] for s in g["sources"]]
    assert len(all_sources) == 4  # prices, cot_disaggregated, weather, unknown_fetcher
    for src in all_sources:
        assert src["status"] == "missing"
        assert src["age_hours"] is None
        assert src["latest_observation"] is None


def test_pipeline_health_groups_by_plan_categories(client: FlaskClient) -> None:
    """Fetchere grupperes per PLAN § 10.4."""
    r = client.get("/api/ui/pipeline_health")
    data = r.get_json()
    group_names = [g["name"] for g in data["groups"]]
    # Core kommer før CFTC, før Geo, før Other (per _GROUP_ORDER)
    assert group_names.index("Core") < group_names.index("CFTC")
    assert group_names.index("CFTC") < group_names.index("Geo")
    assert group_names.index("Geo") < group_names.index("Other")


def test_pipeline_health_kartrommet_groups_for_new_fetchers(
    tmp_path: Path,
    web_root: Path,
    trade_log_path: Path,
    signals_path: Path,
    agri_signals_path: Path,
    db_path: Path,
) -> None:
    """ENSO/WASDE/NASS/BDI havner i riktige grupper (USDA, Shipping, Fundamentals)."""
    fetch_path = tmp_path / "fetch_full.yaml"
    fetch_path.write_text(
        """
fetchers:
  enso:
    module: bedrock.fetch.enso
    cron: "0 6 12 * *"
    stale_hours: 720
    on_failure: log_and_skip
    table: fundamentals
    ts_column: date
  wasde:
    module: bedrock.fetch.wasde
    cron: "0 17 13 * *"
    stale_hours: 840
    on_failure: log_and_skip
    table: wasde
    ts_column: report_date
  crop_progress:
    module: bedrock.fetch.nass
    cron: "30 21 * 4-11 1"
    stale_hours: 200
    on_failure: log_and_skip
    table: crop_progress
    ts_column: week_ending
  shipping:
    module: bedrock.fetch.shipping
    cron: "0 23 * * 1-5"
    stale_hours: 30
    on_failure: retry_with_backoff
    table: shipping_indices
    ts_column: date
""".strip()
    )
    cfg = ServerConfig(
        web_root=web_root,
        trade_log_path=trade_log_path,
        signals_path=signals_path,
        agri_signals_path=agri_signals_path,
        fetch_config_path=fetch_path,
        db_path=db_path,
    )
    client = create_app(cfg).test_client()
    data = client.get("/api/ui/pipeline_health").get_json()

    by_name = {s["name"]: g["name"] for g in data["groups"] for s in g["sources"]}
    assert by_name["enso"] == "Fundamentals"
    assert by_name["wasde"] == "USDA"
    assert by_name["crop_progress"] == "USDA"
    assert by_name["shipping"] == "Shipping"

    group_names = [g["name"] for g in data["groups"]]
    # USDA før Shipping før Other per _GROUP_ORDER
    assert group_names.index("USDA") < group_names.index("Shipping")


def test_pipeline_health_unknown_fetcher_in_other_group(
    client: FlaskClient,
) -> None:
    """Fetchere som ikke er i _FETCHER_GROUPS havner i 'Other'."""
    r = client.get("/api/ui/pipeline_health")
    data = r.get_json()
    other = next(g for g in data["groups"] if g["name"] == "Other")
    assert any(s["name"] == "unknown_fetcher" for s in other["sources"])


def test_pipeline_health_fresh_status_under_stale_threshold(
    client: FlaskClient,
    db_path: Path,
) -> None:
    """Observasjon nyere enn stale_hours → status='fresh'."""
    import sqlite3
    from datetime import datetime, timedelta

    # Tvang DataStore til å opprette schema først (ellers er db tom)
    from bedrock.data.store import DataStore

    DataStore(db_path)  # initialiserer schema

    # Sett inn en prises-observasjon som er 1 time gammel (stale_hours=30)
    one_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO prices (instrument, tf, ts, close) VALUES (?, ?, ?, ?)",
            ("Gold", "D1", one_hour_ago, 2050.0),
        )
        conn.commit()

    r = client.get("/api/ui/pipeline_health")
    data = r.get_json()
    prices = next(s for g in data["groups"] for s in g["sources"] if s["name"] == "prices")
    assert prices["status"] == "fresh"
    assert prices["age_hours"] is not None
    assert prices["age_hours"] < 2
    assert prices["latest_observation"] is not None


def test_pipeline_health_aging_between_1x_and_2x_stale(
    client: FlaskClient,
    db_path: Path,
) -> None:
    """Observasjon 1×-2×stale_hours gammel → status='aging'."""
    import sqlite3
    from datetime import datetime, timedelta

    from bedrock.data.store import DataStore

    DataStore(db_path)

    # 45 timer gammel (1.5 × 30)
    aging = (datetime.now(timezone.utc) - timedelta(hours=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO prices (instrument, tf, ts, close) VALUES (?, ?, ?, ?)",
            ("Gold", "D1", aging, 2050.0),
        )
        conn.commit()

    r = client.get("/api/ui/pipeline_health")
    prices = next(s for g in r.get_json()["groups"] for s in g["sources"] if s["name"] == "prices")
    assert prices["status"] == "aging"


def test_pipeline_health_stale_above_2x(
    client: FlaskClient,
    db_path: Path,
) -> None:
    """Observasjon > 2×stale_hours gammel → status='stale'."""
    import sqlite3
    from datetime import datetime, timedelta

    from bedrock.data.store import DataStore

    DataStore(db_path)

    # 100 timer gammel (> 2 × 30)
    old = (datetime.now(timezone.utc) - timedelta(hours=100)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO prices (instrument, tf, ts, close) VALUES (?, ?, ?, ?)",
            ("Gold", "D1", old, 2050.0),
        )
        conn.commit()

    r = client.get("/api/ui/pipeline_health")
    prices = next(s for g in r.get_json()["groups"] for s in g["sources"] if s["name"] == "prices")
    assert prices["status"] == "stale"


def test_pipeline_health_missing_fetch_config(
    tmp_path: Path,
    web_root: Path,
) -> None:
    """fetch.yaml ikke funnet → 200 + error-melding, tom groups."""
    cfg = ServerConfig(
        web_root=web_root,
        fetch_config_path=tmp_path / "does-not-exist.yaml",
        db_path=tmp_path / "x.db",
        trade_log_path=tmp_path / "log.json",
        signals_path=tmp_path / "s.json",
        agri_signals_path=tmp_path / "a.json",
    )
    client = create_app(cfg).test_client()
    r = client.get("/api/ui/pipeline_health")
    assert r.status_code == 200
    data = r.get_json()
    assert data["groups"] == []
    assert "error" in data
    assert "ikke funnet" in data["error"]


def test_pipeline_health_includes_cron_and_stale_hours(
    client: FlaskClient,
) -> None:
    """Svar skal inkludere cron-streng + stale_hours per fetcher."""
    r = client.get("/api/ui/pipeline_health")
    prices = next(s for g in r.get_json()["groups"] for s in g["sources"] if s["name"] == "prices")
    assert prices["cron"] == "40 * * * 1-5"
    assert prices["stale_hours"] == 30
    assert prices["table"] == "prices"
    assert prices["module"] == "bedrock.fetch.prices"


# ─────────────────────────────────────────────────────────────
# News intel — Sentiment-fane (sub-fase 12.5+ session 114)
# ─────────────────────────────────────────────────────────────


def test_news_intel_empty_db_returns_empty_categories(client: FlaskClient) -> None:
    """Tom DB → alle 9 kategorier returneres med count=0."""
    r = client.get("/api/ui/news_intel")
    assert r.status_code == 200
    data = r.get_json()
    assert data["total"] == 0
    cat_ids = [c["id"] for c in data["categories"]]
    assert set(cat_ids) == {
        "gold",
        "silver",
        "copper",
        "oil",
        "gas",
        "grains",
        "softs",
        "geopolitics",
        "agri_weather",
    }
    for c in data["categories"]:
        assert c["count"] == 0
        assert c["articles"] == []


def test_news_intel_returns_articles_grouped(client: FlaskClient, db_path: Path) -> None:
    """Etter populering skal endpoint gruppere per kategori med riktig count."""
    import pandas as pd

    from bedrock.data.store import DataStore

    store = DataStore(db_path)
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    store.append_news_intel(
        pd.DataFrame(
            [
                {
                    "url": "https://x.test/A1",
                    "event_ts": now.isoformat(),
                    "fetched_at": now.isoformat(),
                    "category": "gold",
                    "title": "Gold rally",
                    "source": "Reuters",
                    "query_id": "gold",
                    "sentiment_label": None,
                    "disruption_score": None,
                },
                {
                    "url": "https://x.test/A2",
                    "event_ts": now.isoformat(),
                    "fetched_at": now.isoformat(),
                    "category": "oil",
                    "title": "Oil supply shock",
                    "source": "Bloomberg",
                    "query_id": "oil",
                    "sentiment_label": None,
                    "disruption_score": None,
                },
            ]
        )
    )

    data = client.get("/api/ui/news_intel").get_json()
    assert data["total"] == 2
    by_id = {c["id"]: c for c in data["categories"]}
    assert by_id["gold"]["count"] == 1
    assert by_id["oil"]["count"] == 1
    assert by_id["silver"]["count"] == 0
    gold_article = by_id["gold"]["articles"][0]
    assert gold_article["url"] == "https://x.test/A1"
    assert gold_article["title"] == "Gold rally"


def test_news_intel_filter_by_days(client: FlaskClient, db_path: Path) -> None:
    """?days=N skal filtrere ut gamle artikler."""
    import pandas as pd

    from bedrock.data.store import DataStore

    store = DataStore(db_path)
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old = now - timedelta(days=30)
    store.append_news_intel(
        pd.DataFrame(
            [
                {
                    "url": "https://x.test/recent",
                    "event_ts": now.isoformat(),
                    "fetched_at": now.isoformat(),
                    "category": "gold",
                    "title": "Recent",
                    "source": None,
                    "query_id": "gold",
                    "sentiment_label": None,
                    "disruption_score": None,
                },
                {
                    "url": "https://x.test/old",
                    "event_ts": old.isoformat(),
                    "fetched_at": old.isoformat(),
                    "category": "gold",
                    "title": "Old",
                    "source": None,
                    "query_id": "gold",
                    "sentiment_label": None,
                    "disruption_score": None,
                },
            ]
        )
    )

    data = client.get("/api/ui/news_intel?days=7").get_json()
    by_id = {c["id"]: c for c in data["categories"]}
    assert by_id["gold"]["count"] == 1
    assert by_id["gold"]["articles"][0]["url"] == "https://x.test/recent"


def test_news_intel_filter_by_category(client: FlaskClient, db_path: Path) -> None:
    """?category=oil skal kun returnere oil-artikler."""
    import pandas as pd

    from bedrock.data.store import DataStore

    store = DataStore(db_path)
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    store.append_news_intel(
        pd.DataFrame(
            [
                {
                    "url": "https://x.test/G",
                    "event_ts": now.isoformat(),
                    "fetched_at": now.isoformat(),
                    "category": "gold",
                    "title": "G",
                    "source": None,
                    "query_id": "gold",
                    "sentiment_label": None,
                    "disruption_score": None,
                },
                {
                    "url": "https://x.test/O",
                    "event_ts": now.isoformat(),
                    "fetched_at": now.isoformat(),
                    "category": "oil",
                    "title": "O",
                    "source": None,
                    "query_id": "oil",
                    "sentiment_label": None,
                    "disruption_score": None,
                },
            ]
        )
    )

    data = client.get("/api/ui/news_intel?category=oil").get_json()
    assert data["total"] == 1
    by_id = {c["id"]: c for c in data["categories"]}
    assert by_id["oil"]["count"] == 1
    assert by_id["gold"]["count"] == 0


# ─────────────────────────────────────────────────────────────
# Crypto sentiment endpoint (sub-fase 12.5+ session 115)
# ─────────────────────────────────────────────────────────────


def test_crypto_sentiment_empty_db_returns_unavailable(client: FlaskClient) -> None:
    """Tom DB → available=False, alle felter null."""
    r = client.get("/api/ui/crypto_sentiment")
    assert r.status_code == 200
    data = r.get_json()
    assert data["available"] is False
    assert data["fng"]["latest"] is None
    assert data["fng"]["history"] == []
    assert data["market"]["btc_dominance"] is None


def test_crypto_sentiment_with_fng_data(client: FlaskClient, db_path: Path) -> None:
    """Når F&G-rader finnes returnerer endpoint latest + label + history."""
    import pandas as pd

    from bedrock.data.store import DataStore

    store = DataStore(db_path)
    store.append_crypto_sentiment(
        pd.DataFrame(
            [
                {
                    "indicator": "crypto_fng",
                    "date": "2026-04-25",
                    "value": 30.0,
                    "source": "ALTERNATIVE_ME",
                },
                {
                    "indicator": "crypto_fng",
                    "date": "2026-04-26",
                    "value": 50.0,
                    "source": "ALTERNATIVE_ME",
                },
                {
                    "indicator": "crypto_fng",
                    "date": "2026-04-27",
                    "value": 80.0,
                    "source": "ALTERNATIVE_ME",
                },
            ]
        )
    )

    data = client.get("/api/ui/crypto_sentiment").get_json()
    assert data["available"] is True
    assert data["fng"]["latest"] == 80.0
    assert data["fng"]["label"] == "Extreme Greed"
    assert data["fng"]["history"] == [30.0, 50.0, 80.0]


def test_crypto_sentiment_with_market_data(client: FlaskClient, db_path: Path) -> None:
    """CoinGecko-indikatorer returneres som siste verdi."""
    import pandas as pd

    from bedrock.data.store import DataStore

    store = DataStore(db_path)
    store.append_crypto_sentiment(
        pd.DataFrame(
            [
                {
                    "indicator": "btc_dominance",
                    "date": "2026-04-27",
                    "value": 52.3,
                    "source": "COINGECKO",
                },
                {
                    "indicator": "eth_dominance",
                    "date": "2026-04-27",
                    "value": 17.8,
                    "source": "COINGECKO",
                },
                {
                    "indicator": "total_mcap_usd",
                    "date": "2026-04-27",
                    "value": 2.85e12,
                    "source": "COINGECKO",
                },
                {
                    "indicator": "total_mcap_chg24h_pct",
                    "date": "2026-04-27",
                    "value": 1.2,
                    "source": "COINGECKO",
                },
            ]
        )
    )

    data = client.get("/api/ui/crypto_sentiment").get_json()
    assert data["available"] is True
    assert data["market"]["btc_dominance"] == 52.3
    assert data["market"]["eth_dominance"] == 17.8
    assert data["market"]["total_mcap_usd"] == 2.85e12
    assert data["market"]["total_mcap_chg24h_pct"] == 1.2


def test_crypto_sentiment_classifies_fng_correctly(client: FlaskClient, db_path: Path) -> None:
    """F&G-label skal følge alternative.me-buckets."""
    import pandas as pd

    from bedrock.data.store import DataStore

    cases = [
        (10.0, "Extreme Fear"),
        (35.0, "Fear"),
        (50.0, "Neutral"),
        (65.0, "Greed"),
        (90.0, "Extreme Greed"),
    ]
    store = DataStore(db_path)
    for i, (value, _expected_label) in enumerate(cases):
        store.append_crypto_sentiment(
            pd.DataFrame(
                [
                    {
                        "indicator": "crypto_fng",
                        "date": f"2026-04-{20 + i:02d}",
                        "value": value,
                        "source": "ALTERNATIVE_ME",
                    }
                ]
            )
        )

    data = client.get("/api/ui/crypto_sentiment").get_json()
    # Siste verdi (i=4 → 90 → Extreme Greed)
    assert data["fng"]["latest"] == 90.0
    assert data["fng"]["label"] == "Extreme Greed"


# ─────────────────────────────────────────────────────────────
# SSE: /api/ui/events  (Mål 2)
# ─────────────────────────────────────────────────────────────


def test_events_returns_503_when_broker_not_registered(client: FlaskClient) -> None:
    """Default app uten broker (test-modus) skal returnere 503 — frontend
    faller tilbake på safety-poll uten å henge."""
    response = client.get("/api/ui/events")
    assert response.status_code == 503


def test_events_streams_initial_connected_event(app_with_config) -> None:
    """Med broker registrert: stream skal starte med 'connected'-event."""
    from bedrock.signal_server.file_watcher import EventBroker

    broker = EventBroker()
    app_with_config.extensions["bedrock_event_broker"] = broker

    with app_with_config.test_client() as client:
        response = client.get("/api/ui/events", buffered=False)
        assert response.status_code == 200
        assert response.mimetype == "text/event-stream"
        assert response.headers["Cache-Control"] == "no-cache"

        # Les første chunk (initial 'connected'-event). iter_encoded() er
        # generator over bytes; ta én chunk og lukk koblingen.
        chunks_iter = response.response
        first_chunk = next(iter(chunks_iter))
        assert b"event: connected" in first_chunk
        # Lukk eksplisitt for å unngå hengende generator
        if hasattr(chunks_iter, "close"):
            chunks_iter.close()


def test_events_format_sse_helper() -> None:
    """_format_sse skal følge EventSource-spec: event + data + tom linje."""
    from bedrock.signal_server.endpoints.ui import _format_sse
    from bedrock.signal_server.file_watcher import FileEvent

    msg = _format_sse(FileEvent(event_type="trade_log_changed", path="/x", mtime=1.5))
    assert msg.startswith("event: trade_log_changed\n")
    assert "data: " in msg
    assert msg.endswith("\n\n")
    # data skal være valid JSON
    data_line = next(line for line in msg.split("\n") if line.startswith("data: "))
    payload = json.loads(data_line[len("data: ") :])
    assert payload == {"path": "/x", "mtime": 1.5}


# ─────────────────────────────────────────────────────────────
# Widget (session 2026-05-26)
# ─────────────────────────────────────────────────────────────


def test_widget_serves_html(client: FlaskClient) -> None:
    """/widget serverer web/widget.html (kompakt status-side)."""
    r = client.get("/widget")
    assert r.status_code == 200
    assert b"Widget panel" in r.data


def test_widget_404_when_missing(tmp_path: Path) -> None:
    """web_root finnes men widget.html mangler → 404."""
    empty = tmp_path / "web_no_widget"
    empty.mkdir()
    (empty / "index.html").write_text("<html></html>")
    cfg = ServerConfig(web_root=empty, trade_log_path=tmp_path / "x.json")
    app = create_app(cfg)
    r = app.test_client().get("/widget")
    assert r.status_code == 404


def test_widget_payload_empty_state(client: FlaskClient) -> None:
    """Ingen filer → defaults i alle felt; ingen 500."""
    r = client.get("/api/ui/widget")
    assert r.status_code == 200
    payload = r.get_json()
    assert "ts" in payload
    assert payload["bot"]["open_positions"] == 0
    assert payload["bot"]["last_close"] is None
    assert payload["pnl"]["pnl_today_usd"] == 0.0
    assert payload["pnl"]["pnl_total_usd"] == 0.0
    assert payload["signals"]["n_published"] == 0
    assert payload["signals"]["n_total"] == 0
    assert payload["signals"]["top3"] == []
    # monitor: ingen fil i dag → overall_ok=None
    assert payload["monitor"]["overall_ok"] is None


def test_widget_payload_top3_grade_sorted(client: FlaskClient, signals_bot_path: Path) -> None:
    """Topp 3 sorteres A+ > A > B > C, score desc innen samme grade."""
    signals_bot_path.write_text(
        json.dumps(
            [
                {
                    "instrument": "Sugar",
                    "direction": "sell",
                    "horizon": "swing",
                    "grade": "B",
                    "score": 8.0,
                    "published": True,
                },
                {
                    "instrument": "Wheat",
                    "direction": "buy",
                    "horizon": "makro",
                    "grade": "A+",
                    "score": 12.0,
                    "published": True,
                },
                {
                    "instrument": "Coffee",
                    "direction": "sell",
                    "horizon": "makro",
                    "grade": "A",
                    "score": 11.0,
                    "published": True,
                },
                {
                    "instrument": "Cocoa",
                    "direction": "buy",
                    "horizon": "swing",
                    "grade": "C",
                    "score": 5.0,
                    "published": True,
                },
                {
                    "instrument": "AUDUSD",
                    "direction": "sell",
                    "horizon": "scalp",
                    "grade": "A",
                    "score": 4.0,
                    "published": False,  # ikke publisert → skal ekskluderes
                },
            ]
        )
    )
    r = client.get("/api/ui/widget")
    payload = r.get_json()
    assert payload["signals"]["n_published"] == 4
    assert payload["signals"]["n_total"] == 5
    top = payload["signals"]["top3"]
    assert len(top) == 3
    assert top[0]["instrument"] == "Wheat"  # A+
    assert top[1]["instrument"] == "Coffee"  # A
    assert top[2]["instrument"] == "Sugar"  # B (C lavere)


def test_widget_payload_pnl_today(client: FlaskClient, trade_log_path: Path) -> None:
    """P&L i dag-felt summerer kun trades closed today (UTC)."""
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    trade_log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "timestamp": f"{today} 09:00 timezone.utc",
                        "closed_at": f"{today} 14:30 timezone.utc",
                        "result": "win",
                        "signal": {"instrument": "EURUSD", "direction": "buy"},
                        "pnl": {"pnl_usd": 25.50, "pnl_ccy": "NOK"},
                    },
                    {
                        "timestamp": f"{today} 10:00 timezone.utc",
                        "closed_at": f"{today} 15:00 timezone.utc",
                        "result": "loss",
                        "signal": {"instrument": "GOLD", "direction": "sell"},
                        "pnl": {"pnl_usd": -10.0, "pnl_ccy": "NOK"},
                    },
                    {
                        "timestamp": "2025-01-01 10:00 timezone.utc",
                        "closed_at": "2025-01-01 12:00 timezone.utc",
                        "result": "win",
                        "signal": {"instrument": "SILVER", "direction": "buy"},
                        "pnl": {"pnl_usd": 100.0, "pnl_real": True},
                    },
                    {
                        "timestamp": "2025-01-01 09:00 timezone.utc",
                        "closed_at": "2025-01-01 11:00 timezone.utc",
                        "result": "win",
                        "signal": {"instrument": "SILVER", "direction": "buy"},
                        "pnl": {"pnl_usd": 7.0},  # eldre anslag i USD
                    },
                ],
                "last_updated": f"{today} 15:00 timezone.utc",
            }
        )
    )
    r = client.get("/api/ui/widget")
    payload = r.get_json()
    assert payload["pnl"]["pnl_today_usd"] == pytest.approx(15.50)
    assert payload["pnl"]["closes_today"] == 2
    assert payload["pnl"]["wins_today"] == 1
    assert payload["pnl"]["losses_today"] == 1
    assert payload["pnl"]["pnl_total_usd"] == pytest.approx(115.50)
    assert payload["pnl"]["currency"] == "NOK"
    assert (payload["pnl"]["pnl_today_left_out"], payload["pnl"]["pnl_total_left_out"]) == (0, 1)


# ---------------------------------------------------------------------------
# Dagens beslutninger: hver gang boten sier nei, skal det telles
#
# Avslagene ved ordresending testes med boten selv, i
# tests/unit/bot/test_entry_same_direction.py, og svarene fra megleren i
# tests/logical/test_bot_unsent_calls.py. Her er de som kommer før det.
# ---------------------------------------------------------------------------

_SETUP = "f96b6b2db67b"
_OTHER_SETUP = "34bfb94ef6e5"
_IN_ZONE = "[ALERT] {} [SWING] — pris 1262.57000 i entry_zone [1262.13, 1274.43]"
_CONFIRMED = "[BEKREFTET] {} ✅ (2/2)"
_FULL = "[AGRI] {} blokkert — 2/2 agri-posisjoner aktive."
_ORDER = (
    "[ORDRE] {} | SELL 4168 enheter @ 85.79000 | SL=88.42536 | T1=0.00000 | Risk=1093.38 (0.5%)"
)
_FILLED = "[UTFØRT] {} — posisjon #17813474 åpnet (vol=4168 spread=0.1)"
_IN_THE_LOG = "[TRADE-LOG] {} åpnet"


def _journal(message: str, clock: str = "16:15", module: str = "entry") -> str:
    """En linje slik `journalctl` viser den for boten."""
    return (
        f"Dec 29 {clock}:00 pc-probook python[945939]: "
        f"2026-12-29 {clock}:00,781 INFO bedrock.bot.{module}: {message}"
    )


def _decisions(*messages: str) -> dict[str, Any]:
    return _parse_decisions([_journal(m) for m in messages], [])


# Linjer fra botens logg i november og desember 2026.
@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (
            f"[KONFLIKT] {_SETUP} [SWING] buy blokkert — motsatt sell allerede åpen "
            f"(state {_OTHER_SETUP}). Venter på at motsatt side stenger.",
            "KONFLIKT",
        ),
        (
            f"[SAMME-RETNING] {_SETUP} [SCALP] sell blokkert — 1/1 sell-posisjon(er) allerede "
            f"åpen på GBPUSD ({_OTHER_SETUP}/SWING).",
            "SAMME-RETNING",
        ),
        (
            f"[RE-ENTRY-PAUSE] {_SETUP} [SCALP] US100 buy blokkert — forrige exit "
            "2026-12-28 07:17 UTC, pause 24t (til 2026-12-29 07:17 UTC).",
            "RE-ENTRY-PAUSE",
        ),
        (
            f"[COOLDOWN] {_SETUP} [MAKRO] — tap 2026-12-23 20:16 UTC @ 41.01500 (entry nå "
            "41.69724, toleranse 1.00×ATR=1.31822); blokkerer re-entry til nivået flytter seg.",
            "cooldown",
        ),
        (
            f"[FILTER] {_SETUP} — event-blackout: CPI m/m + CPI y/y (USD) om 45 min",
            "news",
        ),
        (
            f"[FILTER] {_SETUP} — utilstrekkelig spread-historikk (3/10 samples). "
            "Venter på flere spot-events.",
            "FILTER",
        ),
    ],
)
def test_decisions_count_refusals_before_the_order(message: str, reason: str) -> None:
    decisions = _decisions(message)
    assert decisions["totals"]["blocked"] == 1
    assert decisions["block_reasons"] == {reason: 1}
    [row] = decisions["per_setup"]
    assert (row["setup_id"], row["blocked"], row["last_block_reason"]) == (_SETUP, 1, reason)


def test_decisions_do_not_count_other_lines_as_refusals() -> None:
    decisions = _decisions(
        _IN_ZONE.format(_SETUP),
        f"[BEKREFT] {_SETUP} score=2/3 body=✓ wick=✓ ema=✗ (grad=+0.516)",
        _CONFIRMED.format(_SETUP),
        _ORDER.format(_SETUP),
        _FILLED.format(_SETUP),
        _IN_THE_LOG.format(_SETUP),
        "[COOLDOWN] Lastet 32 signal_ids med tap (71 nivåer, permanent, maks 90d); droppet 338.",
    )
    assert decisions["totals"] == {"alerts": 1, "confirmed": 1, "blocked": 0, "opened": 1}
    assert decisions["loss_limit_hit"] is None


def test_decisions_show_only_a_refusal_that_came_after_the_opening() -> None:
    refused, opened = _FULL.format(_SETUP), _IN_THE_LOG.format(_SETUP)
    [row] = _decisions(refused, opened)["per_setup"]
    assert (row["blocked"], row["opened"], row["last_block_reason"]) == (1, 1, None)
    [row] = _decisions(opened, refused)["per_setup"]
    assert (row["blocked"], row["opened"], row["last_block_reason"]) == (1, 1, "agri_positions")


def test_decisions_count_a_repeated_refusal_once_per_attempt() -> None:
    """Boten gjentar [KONFLIKT] hvert kvarter. 9. november var 106 av 149 slike."""
    conflict = f"[KONFLIKT] {_SETUP} [SWING] buy blokkert — motsatt sell allerede åpen"
    attempt = [t.format(_SETUP) for t in (_IN_ZONE, _CONFIRMED, _FULL)]
    decisions = _decisions(conflict, conflict, conflict, *attempt, *attempt)
    assert decisions["block_reasons"] == {"KONFLIKT": 1, "agri_positions": 2}


def test_decisions_put_orders_first_and_leave_out_setups_without_any() -> None:
    """Widgeten viser de seks øverste. Åpne posisjoner uten ny hendelse tok plassen."""
    decisions = _decisions(
        f"[TRAIL] {_OTHER_SETUP} flyttet stoppen",
        *(_FULL.format(f"{n:012x}") for n in range(8)),
        _IN_THE_LOG.format(_SETUP),
    )
    ids = [row["setup_id"] for row in decisions["per_setup"]]
    assert ids[0] == _SETUP
    assert len(ids) == 9
    assert _OTHER_SETUP not in ids


def test_decisions_say_when_the_loss_limit_stopped_the_bot() -> None:
    """Botens dag skifter klokka 01 om vinteren. Da handler den igjen. Starter
    den på nytt etter det, skriver den ikke [RESET]."""
    hit = _journal(
        "[DAGLIG TAP] Grense passert (12725 ≥ 8538) — avviser alle nye signaler resten av dagen.",
        clock="00:30",
    )
    reset = _journal("[RESET] Daglig tap nullstilt for 2026-12-29", clock="01:00", module="safety")
    assert _parse_decisions([hit], [])["loss_limit_hit"] == "00:30"
    assert _parse_decisions([hit, reset], [])["loss_limit_hit"] is None
    trades_again = _journal(_IN_ZONE.format(_SETUP))
    assert _parse_decisions([hit, trades_again], [])["loss_limit_hit"] is None


def test_decisions_are_read_from_the_start_of_the_bots_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Boten som stoppet 3. desember kl. 17:44, sto til kl. 01. Fra midnatt
    var meldingen borte."""
    commands: list[list[str]] = []

    def journalctl(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="en linje\n")

    monkeypatch.setattr(subprocess, "run", journalctl)
    monkeypatch.setattr(ui, "_today_utc_iso_date", lambda: "2026-12-03")
    assert ui._read_bot_journal_today() == ["en linje"]
    [command] = commands
    assert command[command.index("--since") + 1] == "2026-12-03 00:00:00 UTC"
