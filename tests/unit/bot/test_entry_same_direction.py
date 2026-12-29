"""Enhetstester for del A (2026-12-22): vakter som gjentas ved ordresending.

Atferden («to bekreftelser på samme candle → én ordre») står i
`tests/logical/test_bot_same_direction.py`. Her testes byggeklossene:

- config-nøkkelen `entry_guard.same_direction_priority`
- sorteringen av symbolets signaler etter horisont-prioritet
- hvem som teller i samme-retning-sjekken når ordren sendes
- at tellevaktene ikke teller staten selv
- at ALLE veier ut av `_execute_trade_impl` som avviser handelen
  frigjør plassen (ellers sperrer et avvist ben det neste)
"""

from __future__ import annotations

import ast
import inspect
import logging
import textwrap
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from pydantic import ValidationError

from bedrock.bot.config import (
    AgriSessionTime,
    BotConfig,
    EntryGuardConfig,
    ReloadableConfig,
    apply_reloadable_inplace,
    load_bot_config_from_yaml_string,
)
from bedrock.bot.entry import EntryEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState
from bedrock.signal_server.endpoints.ui import _parse_decisions

REPO_ROOT = Path(__file__).resolve().parents[3]
BUNDLED_YAML = REPO_ROOT / "config" / "bot.yaml"

PIP = 0.0001
PRICE = 1.0800

# horisont → (stopp-avstand, T1-avstand) i pips; MAKRO har ingen T1
_GEOMETRY: dict[str, tuple[int, int]] = {"SCALP": (15, 30), "SWING": (40, 110), "MAKRO": (80, 0)}


# ─────────────────────────────────────────────────────────────
# Config: entry_guard.same_direction_priority
# ─────────────────────────────────────────────────────────────


def test_priority_default_is_swing_scalp_makro() -> None:
    assert EntryGuardConfig().same_direction_priority == ["SWING", "SCALP", "MAKRO"]
    assert BotConfig().reloadable.entry_guard.same_direction_priority == [
        "SWING",
        "SCALP",
        "MAKRO",
    ]


def test_priority_is_written_out_in_bundled_yaml() -> None:
    """Nøkkelen skal stå i config/bot.yaml med samme verdi som defaulten,
    ikke bare arves stille fra Pydantic-modellen."""
    raw = yaml.safe_load(BUNDLED_YAML.read_text(encoding="utf-8"))
    assert raw["reloadable"]["entry_guard"]["same_direction_priority"] == [
        "SWING",
        "SCALP",
        "MAKRO",
    ]


def test_priority_missing_in_yaml_gives_default() -> None:
    """Bakoverkompatibelt: en eldre bot.yaml uten nøkkelen skal lastes."""
    cfg = load_bot_config_from_yaml_string(
        """
reloadable:
  entry_guard:
    min_sl_distance_frac: 0.6
    max_sl_distance_frac: 1.5
    check_rr_at_fill: true
    max_same_direction_per_instrument: 1
"""
    )
    assert cfg.reloadable.entry_guard.same_direction_priority == ["SWING", "SCALP", "MAKRO"]


def test_priority_is_normalised_to_upper_case() -> None:
    cfg = EntryGuardConfig.model_validate(
        {"same_direction_priority": ["makro", " Swing ", "SCALP"]}
    )
    assert cfg.same_direction_priority == ["MAKRO", "SWING", "SCALP"]


def test_priority_may_be_partial_or_empty() -> None:
    """Horisonter som ikke står i lista behandles sist; tom liste = feed-rekkefølge."""
    assert EntryGuardConfig(same_direction_priority=["SCALP"]).same_direction_priority == ["SCALP"]
    assert EntryGuardConfig(same_direction_priority=[]).same_direction_priority == []


@pytest.mark.parametrize(
    "bad",
    [
        ["SWING", "MACRO"],  # skrivefeil
        ["SWING", "SCALP", "SWING"],  # duplikat
        ["SWING", "swing"],  # duplikat etter normalisering
        "SWING",  # ikke en liste
        None,
    ],
)
def test_priority_rejects_unknown_duplicate_and_wrong_type(bad: object) -> None:
    with pytest.raises(ValidationError):
        EntryGuardConfig.model_validate({"same_direction_priority": bad})


def test_priority_yaml_roundtrip_and_reload() -> None:
    """SIGHUP: ny rekkefølge i YAML tas i bruk på den delte config-instansen."""
    active = BotConfig().reloadable
    new = load_bot_config_from_yaml_string(
        "reloadable:\n  entry_guard:\n    same_direction_priority: [MAKRO, SWING, SCALP]\n"
    )
    apply_reloadable_inplace(active, new.reloadable)
    assert active.entry_guard.same_direction_priority == ["MAKRO", "SWING", "SCALP"]
    dumped = yaml.safe_dump(BotConfig(reloadable=active).model_dump(), sort_keys=False)
    assert load_bot_config_from_yaml_string(dumped).reloadable == active


# ─────────────────────────────────────────────────────────────
# Oppsett for motor-testene
# ─────────────────────────────────────────────────────────────


def _client(*instruments: str) -> MagicMock:
    symbol_map = {name: i + 1 for i, name in enumerate(instruments)}
    sids = list(symbol_map.values())
    stub = MagicMock()
    stub.symbol_map = symbol_map
    stub.last_bid = dict.fromkeys(sids, PRICE)
    stub.last_ask = dict.fromkeys(sids, PRICE + PIP)
    stub.spread_history = {sid: deque([PIP] * 15, maxlen=20) for sid in sids}
    stub.symbol_digits = dict.fromkeys(sids, 5)
    stub.symbol_price_digits = dict.fromkeys(sids, 5)
    stub.symbol_info = {
        sid: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000} for sid in sids
    }
    stub.price_feed_sids = {}
    stub.account_balance = 100_000.0
    return stub


@pytest.fixture
def config() -> ReloadableConfig:
    cfg = BotConfig().reloadable
    cfg.sizing.account_currency = "USD"
    for name in list(cfg.agri.session_times_cet):
        cfg.agri.session_times_cet[name] = AgriSessionTime(start="00:00", end="23:59")
    return cfg


@pytest.fixture
def safety(tmp_path: Path) -> SafetyMonitor:
    return SafetyMonitor(state_path=tmp_path / "daily.json")


def _engine(
    client: MagicMock,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    states: list[TradeState],
    tmp_path: Path,
) -> EntryEngine:
    eng = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=states,
        manage_open_positions=MagicMock(),
        stats_path=tmp_path / "confirmation_stats.json",
        trade_log_path=tmp_path / "signal_log.json",
    )
    eng.on_symbols_ready(client)
    for sid in client.symbol_map.values():
        eng.atr14[sid] = [10 * PIP]
    return eng


def _sig(
    instrument: str,
    horizon: str,
    *,
    direction: str = "sell",
    group: str = "fx",
    alert: float = PRICE,
) -> dict:
    stop_pips, t1_pips = _GEOMETRY[horizon]
    sign = 1 if direction == "sell" else -1
    return {
        "id": f"{instrument}-{direction}-{horizon}".lower(),
        "instrument": instrument,
        "direction": direction,
        "horizon": horizon,
        "status": "watchlist",
        "alert_level": alert,
        "entry_zone": [alert - 5 * PIP, alert + 5 * PIP],
        "stop": alert + sign * stop_pips * PIP,
        "t1": alert - sign * t1_pips * PIP if t1_pips else 0.0,
        "atr": 100 * PIP,
        "correlation_group": group,
        "horizon_config": {"use_limit_orders": False},
    }


def _awaiting(sig: dict, symbol_id: int = 1, **overrides: object) -> TradeState:
    """Staten slik den ser ut etter ALERT: venter på bekreftelse, ingen ordre."""
    state = TradeState(
        signal_id=sig["id"],
        instrument=sig["instrument"],
        symbol_id=symbol_id,
        direction=sig["direction"],
        horizon=sig["horizon"],
        correlation_group=sig["correlation_group"],
        stop_price=sig["stop"],
        t1_price=sig["t1"],
    )
    for key, value in overrides.items():
        setattr(state, key, value)
    return state


def _candle() -> Candle:
    return Candle(
        open=PRICE + 3 * PIP,
        high=PRICE + 4 * PIP,
        low=PRICE - 2 * PIP,
        close=PRICE - 1 * PIP,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )


def _batch(*, max_per_group: int = 2, max_total: int = 20, **global_state: object) -> dict:
    return {
        "signals": [],
        "global_state": {
            "correlation_config": {"max_per_group": max_per_group, "max_total": max_total},
            **global_state,
        },
        "rules": {"stop_multiplier": 3.0},
    }


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records]


# ─────────────────────────────────────────────────────────────
# Sortering etter horisont-prioritet
# ─────────────────────────────────────────────────────────────


def test_priority_sort_is_stable_and_puts_unknown_horizons_last(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    eng = _engine(_client("EURUSD"), safety, config, [], tmp_path)
    feed = [
        {"id": "a", "horizon": "MAKRO"},
        {"id": "b", "horizon": "INTRADAY"},  # ukjent → sist, i feed-rekkefølge
        {"id": "c", "horizon": "SCALP"},
        {"id": "d", "horizon": "swing"},  # små bokstaver tåles
        {"id": "e", "horizon": "POSITION"},
        {"id": "f", "horizon": "SWING"},
        {"id": "g"},  # uten horisont = SWING, som ellers i motoren
        {"id": "h", "horizon": None},
    ]
    before = [dict(s) for s in feed]
    ordered = eng._by_horizon_priority(feed)
    assert [s["id"] for s in ordered] == ["d", "f", "g", "h", "c", "a", "b", "e"]
    assert feed == before  # feeden selv røres ikke


def test_priority_sort_follows_config_at_call_time(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    eng = _engine(_client("EURUSD"), safety, config, [], tmp_path)
    feed = [{"id": h, "horizon": h} for h in ("MAKRO", "SCALP", "SWING")]
    assert [s["id"] for s in eng._by_horizon_priority(feed)] == ["SWING", "SCALP", "MAKRO"]
    config.entry_guard.same_direction_priority = ["MAKRO"]
    assert [s["id"] for s in eng._by_horizon_priority(feed)] == ["MAKRO", "SCALP", "SWING"]
    config.entry_guard.same_direction_priority = []
    assert [s["id"] for s in eng._by_horizon_priority(feed)] == ["MAKRO", "SCALP", "SWING"]


# ─────────────────────────────────────────────────────────────
# Samme-retning-sjekken ved ordresending: hvem teller
# ─────────────────────────────────────────────────────────────


def _send_with_other(
    other: TradeState | None,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> tuple[MagicMock, list[TradeState], TradeState]:
    """Send EURUSD sell SCALP mens `other` ligger i active_states."""
    client = _client("EURUSD", "GBPUSD")
    sig = _sig("EURUSD", "SCALP")
    state = _awaiting(sig)
    states = [state] if other is None else [other, state]
    eng = _engine(client, safety, config, states, tmp_path)
    eng.signal_data = _batch()
    eng._execute_trade_impl(sig, state, _candle())
    return client, states, state


def test_order_send_blocked_by_other_horizon_with_order_in_flight(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    other = _awaiting(_sig("EURUSD", "SWING"), order_sent=True)
    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        client, states, state = _send_with_other(other, safety, config, tmp_path)
    client.send_new_order.assert_not_called()
    assert states == [other]
    assert state.order_sent is False
    lines = [m for m in _messages(caplog) if "[SAMME-RETNING]" in m]
    assert len(lines) == 1
    assert "eurusd-sell-scalp [SCALP] sell blokkert ved ordresending" in lines[0]
    assert "1/1" in lines[0] and "eurusd-sell-swing/SWING" in lines[0]


def test_order_send_blocked_by_open_position_on_other_horizon(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Også en posisjon overtatt ved reconcile (IN_TRADE, order_sent=False) teller."""
    other = _awaiting(_sig("EURUSD", "MAKRO"), phase=TradePhase.IN_TRADE, position_id=7)
    client, states, _ = _send_with_other(other, safety, config, tmp_path)
    client.send_new_order.assert_not_called()
    assert states == [other]


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(None, id="alene"),
        pytest.param(_awaiting(_sig("EURUSD", "SWING")), id="annen-horisont-venter-uten-ordre"),
        pytest.param(
            _awaiting(_sig("GBPUSD", "SWING"), symbol_id=2, order_sent=True),
            id="annet-instrument-med-ordre",
        ),
        pytest.param(
            _awaiting(_sig("EURUSD", "SWING", direction="buy"), order_sent=True),
            id="motsatt-retning-med-ordre",
        ),
    ],
)
def test_order_send_not_blocked_by_states_that_hold_no_slot(
    other: TradeState | None, safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    client, _, state = _send_with_other(other, safety, config, tmp_path)
    client.send_new_order.assert_called_once()
    assert client.send_new_order.call_args.kwargs["comment"] == "eurusd-sell-scalp"
    assert state.order_sent is True


@pytest.mark.parametrize(("max_same", "expect_order"), [(0, True), (1, False), (2, True)])
def test_order_send_respects_max_same_direction(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    max_same: int,
    expect_order: bool,
) -> None:
    config.entry_guard.max_same_direction_per_instrument = max_same
    other = _awaiting(_sig("EURUSD", "SWING"), order_sent=True)
    client, _, _ = _send_with_other(other, safety, config, tmp_path)
    assert client.send_new_order.called is expect_order


def test_order_send_check_never_counts_the_state_itself(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Staten selv skal aldri telle med — heller ikke om sjekken en gang
    flyttes til etter at plassen er reservert (`order_sent=True`). Da
    ville den ellers alltid sperret seg selv."""
    sig = _sig("EURUSD", "SCALP")
    state = _awaiting(sig, order_sent=True)
    eng = _engine(_client("EURUSD"), safety, config, [state], tmp_path)
    assert eng._same_direction_holders("EURUSD", "sell") == [state]
    assert eng._same_direction_holders("EURUSD", "sell", exclude=state) == []
    assert eng._blocked_at_order_send(sig, state) is False


def test_dup_guard_still_keeps_state_with_own_order_in_flight(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Staten selv med ordre ute: DUP-GUARD returnerer uten å fjerne den."""
    client = _client("EURUSD")
    sig = _sig("EURUSD", "SCALP")
    state = _awaiting(sig, order_sent=True)
    states = [state]
    eng = _engine(client, safety, config, states, tmp_path)
    eng.signal_data = _batch()
    eng._execute_trade_impl(sig, state, _candle())
    client.send_new_order.assert_not_called()
    assert states == [state] and state.order_sent is True


# ─────────────────────────────────────────────────────────────
# Tellevaktene teller ikke staten selv
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("instrument", "group", "limits"),
    [
        pytest.param("EURUSD", "fx", {"max_per_group": 1}, id="korrelasjon-per-gruppe"),
        pytest.param("EURUSD", "fx", {"max_total": 1}, id="totaltaket"),
        pytest.param("Corn", "grains", {"agri_max_concurrent": 1}, id="agri-maks-samtidige"),
        pytest.param("Corn", "grains", {"agri_max_per_subgroup": 1}, id="agri-undergruppe"),
    ],
)
def test_counting_guard_with_one_slot_lets_single_order_through(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    instrument: str,
    group: str,
    limits: dict[str, int],
) -> None:
    """Med akkurat én plass skal én ordre gå: staten har `order_sent=True`
    når vaktene teller, og må ikke telle seg selv."""
    config.agri.max_concurrent = limits.get("agri_max_concurrent", config.agri.max_concurrent)
    config.agri.max_per_subgroup = limits.get("agri_max_per_subgroup", config.agri.max_per_subgroup)
    client = _client(instrument)
    sig = _sig(instrument, "SWING", group=group)
    state = _awaiting(sig)
    states = [state]
    eng = _engine(client, safety, config, states, tmp_path)
    eng.signal_data = _batch(
        max_per_group=limits.get("max_per_group", 2), max_total=limits.get("max_total", 20)
    )
    eng._execute_trade_impl(sig, state, _candle())
    client.send_new_order.assert_called_once()
    assert states == [state]


# ─────────────────────────────────────────────────────────────
# Alle veier som avviser handelen frigjør plassen
# ─────────────────────────────────────────────────────────────


@dataclass
class _Ctx:
    eng: EntryEngine
    client: MagicMock
    config: ReloadableConfig
    safety: SafetyMonitor
    states: list[TradeState]
    sig: dict
    monkeypatch: pytest.MonkeyPatch


def _open(instrument: str, horizon: str, group: str = "fx") -> TradeState:
    return TradeState(
        signal_id=f"{instrument}-{horizon}-open".lower(),
        instrument=instrument,
        symbol_id=99,
        direction="sell",
        horizon=horizon,
        correlation_group=group,
        phase=TradePhase.IN_TRADE,
        position_id=99,
    )


def _reject_monday_gap(c: _Ctx) -> None:
    c.monkeypatch.setattr(c.eng, "_is_monday_gap", lambda _sid: True)


def _reject_zero_risk(c: _Ctx) -> None:
    c.sig["stop"] = PRICE  # sell fylles på bid = PRICE


def _reject_fill_guard(c: _Ctx) -> None:
    c.client.last_bid[1] = PRICE + 20 * PIP  # SL-avstand 20 av planlagt 40 pips = 50 %
    c.client.last_ask[1] = PRICE + 21 * PIP


def _reject_oil_geo_tight_sl(c: _Ctx) -> None:
    c.eng.signal_data = _batch(oil_geo_warning=True)  # risk 0,0040 < 25 pips


def _reject_oil_geo_spread(c: _Ctx) -> None:
    c.eng.signal_data = _batch(oil_geo_warning=True)
    c.client.last_bid[1], c.client.last_ask[1] = 80.00, 80.20
    c.sig.update(alert_level=80.00, stop=80.50, t1=0.0)  # risk 0,50 < 3 × spread 0,20


def _reject_sl_spread(c: _Ctx) -> None:
    c.client.last_ask[1] = PRICE + 30 * PIP  # risk 40 pips < 2 × spread 30 pips


def _reject_daily_loss(c: _Ctx) -> None:
    c.safety.add_loss(10_000.0)  # grense 2 % av 100 000


def _reject_agri_max_concurrent(c: _Ctx) -> None:
    c.states[:0] = [_open("Coffee", "SWING", "softs"), _open("Cotton", "SWING", "softs")]


def _reject_agri_subgroup(c: _Ctx) -> None:
    c.states.insert(0, _open("Wheat", "SWING", "grains"))


def _reject_agri_session(c: _Ctx) -> None:
    c.monkeypatch.setattr(c.eng, "_agri_session_ok", lambda _name: False)


def _reject_agri_spread(c: _Ctx) -> None:
    c.eng.atr14[1] = [PIP]  # spread 1 pip > 40 % av ATR 1 pip


def _reject_agri_no_atr(c: _Ctx) -> None:
    c.eng.atr14.clear()


def _reject_agri_no_ask(c: _Ctx) -> None:
    c.client.last_ask.clear()  # et salg fylles på bid og trenger ikke ask


def _reject_balance_unknown(c: _Ctx) -> None:
    c.client.account_balance = 0.0


def _reject_missing_fx_rate(c: _Ctx) -> None:
    c.config.sizing.account_currency = "NOK"  # ingen USDNOK-feed i stubben


def _reject_sizing(c: _Ctx) -> None:
    c.client.symbol_info = {}


def _reject_correlation_group(c: _Ctx) -> None:
    c.states[:0] = [_open("GBPUSD", "SWING"), _open("AUDUSD", "SWING")]


def _reject_total(c: _Ctx) -> None:
    c.eng.signal_data = _batch(max_total=1)
    c.states.insert(0, _open("GOLD", "MAKRO", "metals"))


def _reject_missing_stop(c: _Ctx) -> None:
    c.sig["stop"] = 0.0


def _reject_same_direction(c: _Ctx) -> None:
    c.states.insert(0, _awaiting(_sig(c.sig["instrument"], "SCALP"), order_sent=True))


def _reject_reentry_pause(c: _Ctx) -> None:
    c.eng.record_exit(c.sig["instrument"], "sell")


_REJECTIONS: list[tuple[str, str, str, Callable[[_Ctx], None], str]] = [
    ("re-entry-pause", "EURUSD", "SWING", _reject_reentry_pause, "[RE-ENTRY-PAUSE]"),
    ("samme-retning", "EURUSD", "SWING", _reject_same_direction, "[SAMME-RETNING]"),
    ("monday-gap", "EURUSD", "SWING", _reject_monday_gap, "[MONDAY GAP]"),
    ("risk-null", "EURUSD", "SWING", _reject_zero_risk, "risk_per_unit=0"),
    ("fill-vakt", "EURUSD", "SWING", _reject_fill_guard, "[FILL-GUARD]"),
    ("olje-geo-smal-sl", "OIL BRENT", "MAKRO", _reject_oil_geo_tight_sl, "SL for smal"),
    ("olje-geo-spread", "OIL BRENT", "MAKRO", _reject_oil_geo_spread, "× spread (0.200) under"),
    ("sl-spread", "EURUSD", "SWING", _reject_sl_spread, "[SL-SPREAD BLOKKERT]"),
    ("daglig-tap", "EURUSD", "SWING", _reject_daily_loss, "[DAGLIG TAP]"),
    ("agri-maks", "Corn", "SWING", _reject_agri_max_concurrent, "agri-posisjoner aktive"),
    ("agri-undergruppe", "Corn", "SWING", _reject_agri_subgroup, "subgroup 'grains' full"),
    ("agri-session", "Corn", "SWING", _reject_agri_session, "utenfor session"),
    ("agri-spread", "Corn", "SWING", _reject_agri_spread, "spread for vid"),
    ("agri-uten-atr", "Corn", "SWING", _reject_agri_no_atr, "kan ikke vurderes (ATR=None"),
    ("agri-uten-ask", "Corn", "SWING", _reject_agri_no_ask, "ask=None"),
    ("balanse-ukjent", "EURUSD", "SWING", _reject_balance_unknown, "kontobalanse ukjent"),
    ("mangler-kurs", "EURUSD", "SWING", _reject_missing_fx_rate, "mangler valutakurs"),
    ("sizing", "EURUSD", "SWING", _reject_sizing, "symbol_info/lot_size mangler"),
    ("korrelasjon", "EURUSD", "SWING", _reject_correlation_group, "2/2 i fx/SWING"),
    ("totaltak", "EURUSD", "SWING", _reject_total, "total posisjoner aktive"),
    ("stopp-mangler", "EURUSD", "MAKRO", _reject_missing_stop, "[ENTRY-GUARD]"),
]


def _ctx(
    instrument: str,
    horizon: str,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_Ctx, TradeState]:
    group = {"Corn": "grains", "OIL BRENT": "energy"}.get(instrument, "fx")
    client = _client(instrument)
    sig = _sig(instrument, horizon, group=group)
    state = _awaiting(sig)
    states = [state]
    eng = _engine(client, safety, config, states, tmp_path)
    eng.signal_data = _batch()
    return _Ctx(eng, client, config, safety, states, sig, monkeypatch), state


@pytest.mark.parametrize(("instrument", "horizon"), sorted({(r[1], r[2]) for r in _REJECTIONS}))
def test_baseline_scenario_sends_order(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    instrument: str,
    horizon: str,
) -> None:
    """Kontroll: uten avvisningsgrunn går ordren — hver avvisning i testen
    under skyldes altså det ene forholdet testen legger til."""
    ctx, state = _ctx(instrument, horizon, safety, config, tmp_path, monkeypatch)
    ctx.eng._execute_trade_impl(ctx.sig, state, _candle())
    ctx.client.send_new_order.assert_called_once()
    assert state.order_sent is True and state in ctx.states


@pytest.mark.parametrize(
    ("instrument", "horizon", "reject", "expected_log"),
    [pytest.param(*r[1:], id=r[0]) for r in _REJECTIONS],
)
def test_every_rejecting_exit_frees_the_slot(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    instrument: str,
    horizon: str,
    reject: Callable[[_Ctx], None],
    expected_log: str,
) -> None:
    """Hver vei ut av `_execute_trade_impl` som avviser handelen skal
    fjerne staten og nullstille `order_sent`. En avvist state som blir
    stående med `order_sent=True` sperrer neste ben i samme instrument og
    retning, og teller i gruppe- og totaltakene."""
    ctx, state = _ctx(instrument, horizon, safety, config, tmp_path, monkeypatch)
    reject(ctx)
    with caplog.at_level(logging.DEBUG, logger="bedrock.bot.entry"):
        ctx.eng._execute_trade_impl(ctx.sig, state, _candle())
    ctx.client.send_new_order.assert_not_called()
    assert any(expected_log in m for m in _messages(caplog)), _messages(caplog)
    assert state not in ctx.states
    assert state.order_sent is False
    assert not any(s.order_sent and s.signal_id == state.signal_id for s in ctx.states)


def _order_not_sent(c: _Ctx) -> None:
    c.client.send_new_order.return_value = None  # kontoen er ikke innlogget


@pytest.mark.parametrize(
    ("instrument", "horizon", "reject"),
    [
        *(pytest.param(*r[1:4], id=r[0]) for r in _REJECTIONS),
        pytest.param("EURUSD", "SWING", _order_not_sent, id="ikke-sendt"),
    ],
)
def test_the_page_counts_every_rejection(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    instrument: str,
    horizon: str,
    reject: Callable[[_Ctx], None],
) -> None:
    """Panelet «Dagens beslutninger» finner avslagene i botens logg. Endrer
    boten ordlyden, skal det merkes her. Tapsgrensen stopper alle setups på en
    gang, og vises for seg."""
    ctx, state = _ctx(instrument, horizon, safety, config, tmp_path, monkeypatch)
    ctx.sig["id"] = state.signal_id = "f96b6b2db67b"
    reject(ctx)
    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        ctx.eng._execute_trade_impl(ctx.sig, state, _candle())
    journal = [
        f"Dec 29 16:15:00 pc python[1]: 2026-12-29 16:15:00,781 INFO bedrock.bot.entry: {message}"
        for message in _messages(caplog)
    ]
    decisions = _parse_decisions(journal, [])
    shown = decisions["totals"]["blocked"] + (decisions["loss_limit_hit"] == "16:15")
    assert (shown, decisions["totals"]["opened"]) == (1, 0), journal


def test_gate_function_frees_slot_before_every_return() -> None:
    """Strukturvakt: i `_gate_size_and_send` skal hver `return` stå rett etter
    `self._remove_state(state)`, og siste setning skal være ordresendingen.
    En ny vakt som returnerer uten å frigjøre plassen ville latt staten stå
    med `order_sent=True` — den sperrer da neste ben og teller i takene.
    (Flyttes avvisningen til en hjelpefunksjon må denne testen følge med.)"""
    source = textwrap.dedent(inspect.getsource(EntryEngine._gate_size_and_send))
    fn = ast.parse(source).body[0]
    assert isinstance(fn, ast.FunctionDef)

    def frees_slot(stmt: ast.stmt | None) -> bool:
        return (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and stmt.value.func.attr == "_remove_state"
        )

    returns: list[tuple[int, bool]] = []

    def walk(body: list[ast.stmt]) -> None:
        for i, stmt in enumerate(body):
            if isinstance(stmt, ast.Return):
                returns.append((stmt.lineno, frees_slot(body[i - 1] if i else None)))
            for name in ("body", "orelse", "finalbody"):
                inner = getattr(stmt, name, None)
                if isinstance(inner, list):
                    walk(inner)
            for handler in getattr(stmt, "handlers", []):
                walk(handler.body)

    walk(fn.body)
    assert len(returns) >= 17  # 17 avvisningsveier per 2026-12-22
    assert [line for line, ok in returns if not ok] == []
    assert "send_new_order" in ast.unparse(fn.body[-1])


def test_unexpected_error_after_reservation_frees_the_slot(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Uventet feil etter at plassen er reservert (her: megler-klienten
    kaster) skal ikke velte candle-løkka og ikke etterlate en state med
    `order_sent=True`. Neste ben skal kunne sendes."""
    client = _client("EURUSD")
    client.send_new_order.side_effect = [RuntimeError("socket borte"), MagicMock()]
    swing, scalp = _sig("EURUSD", "SWING"), _sig("EURUSD", "SCALP")
    swing_state, scalp_state = _awaiting(swing), _awaiting(scalp)
    states = [swing_state, scalp_state]
    eng = _engine(client, safety, config, states, tmp_path)
    eng.signal_data = _batch()

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        eng._execute_trade_impl(swing, swing_state, _candle())  # skal ikke kaste
        eng._execute_trade_impl(scalp, scalp_state, _candle())

    assert swing_state not in states and swing_state.order_sent is False
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "eurusd-sell-swing" in errors[0].getMessage() and errors[0].exc_info is not None
    assert client.send_new_order.call_count == 2
    assert client.send_new_order.call_args.kwargs["comment"] == "eurusd-sell-scalp"
    assert states == [scalp_state] and scalp_state.order_sent is True


def test_unexpected_error_in_gates_frees_the_slot(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Samme for et misdannet signal (stop=None gir TypeError i risk-regnestykket)."""
    client = _client("EURUSD")
    sig = _sig("EURUSD", "SWING")
    sig["stop"] = None
    state = _awaiting(sig, stop_price=0.0)
    states = [state]
    eng = _engine(client, safety, config, states, tmp_path)
    eng.signal_data = _batch()
    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        eng._execute_trade_impl(sig, state, _candle())
    client.send_new_order.assert_not_called()
    assert states == [] and state.order_sent is False
    assert any(r.levelno >= logging.ERROR for r in caplog.records)
