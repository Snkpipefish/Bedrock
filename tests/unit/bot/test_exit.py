"""Tester for bot.exit — P0-P5 exit-prioritet + cTrader-event-handlere.

Dekker:
- P1 geo-spike (kun uten SL): close > entry_price + geo_mult × ATR → STENG
- P2 kill-switch → STENG
- P2.5 weekend-gate (fredag ≥20 CET lukker SCALP; 19 strammer SL)
- P3 T1-hit → partial close + BE + trail-aktiv
- P3.5 trail-stop (ratchet)
- P3.6 give-back (pre-T1)
- P4 EMA9-kryss (post-T1)
- P5a timeout med progress-basert forgrening
- P5b hard close (2× expiry)
- _set_break_even + _compute_weekend_sl + _calc_close_volume + _compute_progress
- _calc_pnl: USD-quote vs USD-base, halv-spread-fratrekk
- _log_trade_closed + _log_reconcile_opened
- on_execution: fill med SL/TP-amend; partial; duplikat-ignorering
- on_order_error: POSITION_NOT_FOUND (TP vs SL-detektering); stuck-state-rydd
- on_reconcile: oppretter TradeState med reconciled=True
"""

from __future__ import annotations

import json
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.entry import EntryEngine
from bedrock.bot.exit import ExitEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState

# ─────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────


def _make_client_stub(
    *,
    symbol_map: dict[str, int],
    last_bid: dict[int, float] | None = None,
    last_ask: dict[int, float] | None = None,
    symbol_info: dict[int, dict] | None = None,
    symbol_price_digits: dict[int, int] | None = None,
) -> MagicMock:
    stub = MagicMock()
    stub.symbol_map = symbol_map
    stub.last_bid = last_bid or {}
    stub.last_ask = last_ask or {}
    stub.symbol_info = symbol_info or {}
    stub.symbol_price_digits = symbol_price_digits or dict.fromkeys(symbol_map.values(), 5)
    stub.symbol_digits = dict.fromkeys(symbol_map.values(), 5)
    stub.spread_history = {sid: deque(maxlen=20) for sid in symbol_map.values()}
    stub.price_feed_sids = {}
    stub.account_balance = 100_000.0
    return stub


@pytest.fixture
def safety(tmp_path: Path) -> SafetyMonitor:
    return SafetyMonitor(state_path=tmp_path / "daily.json")


@pytest.fixture
def config() -> ReloadableConfig:
    return BotConfig().reloadable


@pytest.fixture
def active_states() -> list[TradeState]:
    return []


@pytest.fixture(autouse=True)
def _freeze_to_thursday(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: freezer datetime i `bot.exit` til torsdag 12:00 CET slik at
    weekend-guard (fredag 19-20+ CET) ikke triggs utilsiktet. Tester som
    eksplisitt tester weekend-gate overstyrer ved å monkeypatche
    `bot.exit.datetime` direkte — test-lokal patch vinner."""
    from bedrock.bot import exit as exit_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 23, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(exit_mod, "datetime", _FrozenDT)


def _make_engines(
    *,
    client: MagicMock,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> tuple[EntryEngine, ExitEngine]:
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "stats.json",
        trade_log_path=tmp_path / "signal_log.json",
    )
    entry.on_symbols_ready(client)
    exit_engine = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=tmp_path / "signal_log.json",
    )
    entry.set_manage_open_positions(exit_engine.manage_open_positions)
    return entry, exit_engine


def _in_trade_state(
    *,
    symbol_id: int = 1,
    instrument: str = "EURUSD",
    direction: str = "buy",
    entry_price: float = 1.0800,
    stop_price: float = 1.0780,
    t1_price: float = 1.0850,
    full_volume: int = 2000,
    position_id: int = 42,
    horizon: str = "SWING",
) -> TradeState:
    return TradeState(
        signal_id=f"{instrument}-{direction}",
        symbol_id=symbol_id,
        instrument=instrument,
        direction=direction,
        entry_price=entry_price,
        stop_price=stop_price,
        t1_price=t1_price,
        full_volume=full_volume,
        remaining_volume=full_volume,
        position_id=position_id,
        phase=TradePhase.IN_TRADE,
        horizon=horizon,
    )


# ─────────────────────────────────────────────────────────────
# P1 Geo-spike
# ─────────────────────────────────────────────────────────────


def test_p1_geo_spike_closes_buy(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1}, last_bid={1: 1.07}, last_ask={1: 1.07})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.0050] * 20  # ATR = 0.0050
    # Ikke SWING → unngå 1H-branch
    state = _in_trade_state(horizon="SCALP", stop_price=0.0)
    active_states.append(state)
    # Move against buy: entry=1.08, close=1.07 → 0.01 > 2.0 × 0.0050 = 0.01? akkurat.
    # Bruk close=1.069 → 0.011 > 0.010
    candle = Candle(
        open=1.08, high=1.08, low=1.069, close=1.069, volume=0, timestamp=datetime.now(timezone.utc)
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_called_once()
    assert state not in active_states


def test_p1_geo_spike_respects_planned_sl_distance(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Backstop (session 2026-06-12): geo-vakten skal IKKE fyre når
    mot-bevegelsen er forbi geo_mult×intradag-ATR men fortsatt godt
    innenfor planlagt SL-avstand. Setup-SL er i dags-ATR; 2×15m/1H-ATR
    er typisk mye trangere — vakten forhåndsstoppet geometrien (44
    live-exits, 0% win). Med SL er det P0 som lukker."""
    client = _make_client_stub(symbol_map={"EURUSD": 1}, last_bid={1: 1.075}, last_ask={1: 1.075})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.0010] * 20  # intradag-ATR = 0.0010 (trang)
    # Planlagt SL-avstand 0.010 (entry 1.08, stop 1.07) — 10× intradag-ATR
    state = _in_trade_state(horizon="SCALP", stop_price=1.0700)
    active_states.append(state)
    # Mot-bevegelse 0.005: > 2×ATR (0.002) men godt innenfor SL (0.010)
    # og over stop_price → verken P0-breach eller geo-spike skal stenge
    candle = Candle(
        open=1.08, high=1.08, low=1.075, close=1.075, volume=0, timestamp=datetime.now(timezone.utc)
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_not_called()
    assert state in active_states


def test_p1_geo_spike_does_not_trigger_in_favor(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.0005] * 20
    state = _in_trade_state(horizon="SCALP", stop_price=0.0)
    active_states.append(state)
    # Close 1.082 er i favør for buy (entry=1.08) med fire ganger ATR, men UNDER
    # T1=1.0850 → ingen exit
    candle = Candle(
        open=1.08, high=1.083, low=1.08, close=1.082, volume=0, timestamp=datetime.now(timezone.utc)
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_not_called()


# ─────────────────────────────────────────────────────────────
# P2 Kill-switch
# ─────────────────────────────────────────────────────────────


def test_p2_kill_switch_closes(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.001] * 20
    state = _in_trade_state(horizon="SCALP")
    state.kill_switch = True
    active_states.append(state)
    candle = Candle(
        open=1.08,
        high=1.081,
        low=1.079,
        close=1.080,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_called_once()
    assert state not in active_states


# ─────────────────────────────────────────────────────────────
# P3 T1-hit → partial close + BE + trail-aktiv
# ─────────────────────────────────────────────────────────────


def test_p3_t1_hit_partial_close_buy(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.085},
        last_ask={1: 1.0852},
        symbol_info={1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}},
        symbol_price_digits={1: 5},
    )
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    # ATR & EMA for BE-buffer + trail-update (SCALP → 15m)
    entry.atr14[1] = [0.0010] * 20
    entry.ema9[1] = [1.082] * 20
    state = _in_trade_state(horizon="SCALP", full_volume=2000)
    active_states.append(state)
    # Close=1.0851 ≥ T1=1.0850 → T1 reached
    candle = Candle(
        open=1.084,
        high=1.0852,
        low=1.084,
        close=1.0851,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    # Partial close: 50% av 2000 = 1000
    assert any(c.kwargs.get("volume") == 1000 for c in client.close_position.call_args_list)
    assert state.t1_price_reached is True
    assert state.t1_hit is True
    assert state.trail_active is True
    assert state.remaining_volume == 1000
    # BE satt: stop_price ≠ gammelt 1.0780 (flyttet til ~entry)
    assert state.stop_price > 1.0780
    # Trail-level satt
    assert state.trail_level is not None
    # amend_sl_tp kalt (både for BE og trail)
    assert client.amend_sl_tp.called


def test_p3_t1_hit_forced_full_close_when_remaining_below_min(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Hvis 50%-rest < min_vol → steng hele (forced_full)."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.085},
        last_ask={1: 1.0852},
        symbol_info={1: {"lot_size": 100_000, "min_volume": 1500, "step_volume": 1000}},
        symbol_price_digits={1: 5},
    )
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.001] * 20
    entry.ema9[1] = [1.082] * 20
    state = _in_trade_state(horizon="SCALP", full_volume=2000)
    active_states.append(state)
    # Desired = 1000, men remaining 1000 < min 1500 → steng alt
    candle = Candle(
        open=1.084,
        high=1.0852,
        low=1.084,
        close=1.0851,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    # Pre-create log-entry så _log_trade_closed finner den
    (tmp_path / "signal_log.json").write_text(
        json.dumps(
            {
                "entries": [{"signal": {"id": state.signal_id}, "result": None}],
            }
        )
    )
    ex.manage_open_positions(1, candle)
    assert state not in active_states  # Helt fjernet


# ─────────────────────────────────────────────────────────────
# P3.6 Give-back (pre-T1)
# ─────────────────────────────────────────────────────────────


def test_p36_giveback_closes_when_peak_dropped(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.0010] * 20
    state = _in_trade_state(horizon="SCALP")
    state.peak_progress = 0.9  # Allerede nær T1 tidligere
    active_states.append(state)
    # Close=1.0805 (progress = (1.0805-1.08)/(1.0850-1.08) = 0.1) < gb_exit=0.3 for fx
    candle = Candle(
        open=1.081,
        high=1.082,
        low=1.080,
        close=1.0805,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_called_once()
    assert state not in active_states


# ─────────────────────────────────────────────────────────────
# P5a Timeout
# ─────────────────────────────────────────────────────────────


def test_p5a_timeout_negative_progress_closes_loss(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.0010] * 20
    state = _in_trade_state(horizon="SCALP")
    state.candles_since_entry = 31  # +1 in loop = 32 = expiry
    state.expiry_candles = 32
    active_states.append(state)
    # Negativ progress (close=1.0795 < entry=1.0800 for buy)
    candle = Candle(
        open=1.08,
        high=1.08,
        low=1.0795,
        close=1.0795,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_called_once()
    assert state not in active_states


def test_p5a_timeout_with_good_progress_activates_trail(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        symbol_price_digits={1: 5},
    )
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.0010] * 20
    state = _in_trade_state(horizon="SCALP")
    state.candles_since_entry = 31
    state.expiry_candles = 32
    active_states.append(state)
    # Progress = (1.0840-1.08)/(1.085-1.08) = 0.8 > 0.5 default → trail
    candle = Candle(
        open=1.083,
        high=1.084,
        low=1.083,
        close=1.0840,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_not_called()
    assert state.trail_active is True
    assert state in active_states


# ─────────────────────────────────────────────────────────────
# P5b Hard close
# ─────────────────────────────────────────────────────────────


def test_p5b_hard_close_at_double_expiry(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.0010] * 20
    # Post-T1 så P3/P3.6/P5a ikke triggs
    state = _in_trade_state(horizon="SCALP")
    state.t1_price_reached = True
    state.candles_since_entry = 63  # +1 = 64 = 2×32
    state.expiry_candles = 32
    active_states.append(state)
    candle = Candle(
        open=1.084,
        high=1.085,
        low=1.083,
        close=1.084,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_called_once()
    assert state not in active_states


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────


def test_compute_progress_buy() -> None:
    safety = SafetyMonitor(state_path=Path("/tmp/x.json"))
    config = BotConfig().reloadable
    client = _make_client_stub(symbol_map={})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=Path("/tmp/s.json"),
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=Path("/tmp/l.json"),
    )
    state = TradeState(signal_id="x", direction="buy", entry_price=1.08, t1_price=1.09)
    assert ex._compute_progress(state, 1.08) == 0.0
    assert ex._compute_progress(state, 1.09) == 1.0
    assert abs(ex._compute_progress(state, 1.085) - 0.5) < 1e-9
    assert ex._compute_progress(state, 1.07) == -1.0


def test_compute_progress_sell() -> None:
    safety = SafetyMonitor(state_path=Path("/tmp/x.json"))
    config = BotConfig().reloadable
    client = _make_client_stub(symbol_map={})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=Path("/tmp/s.json"),
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=Path("/tmp/l.json"),
    )
    state = TradeState(signal_id="x", direction="sell", entry_price=1.09, t1_price=1.08)
    assert ex._compute_progress(state, 1.09) == 0.0
    assert ex._compute_progress(state, 1.08) == 1.0


def test_compute_progress_zero_when_t1_missing() -> None:
    safety = SafetyMonitor(state_path=Path("/tmp/x.json"))
    config = BotConfig().reloadable
    client = _make_client_stub(symbol_map={})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=Path("/tmp/s.json"),
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=Path("/tmp/l.json"),
    )
    state = TradeState(signal_id="x", direction="buy", entry_price=1.08, t1_price=0.0)
    assert ex._compute_progress(state, 1.10) == 0.0


def test_calc_close_volume_partial(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        symbol_info={1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(full_volume=2000)
    state.remaining_volume = 2000
    close_vol, remaining = ex._calc_close_volume(state, 0.5)
    assert close_vol == 1000
    assert remaining == 1000


def test_calc_close_volume_forces_full_when_remaining_below_min(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        symbol_info={1: {"lot_size": 100_000, "min_volume": 1500, "step_volume": 1000}},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(full_volume=2000)
    state.remaining_volume = 2000
    close_vol, remaining = ex._calc_close_volume(state, 0.5)
    # 50% = 1000, men remaining 1000 < min 1500 → steng alt
    assert close_vol == 2000
    assert remaining == 0


def test_weekend_action_friday_evening(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bedrock.bot import exit as exit_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 24, 20, 30, 0, tzinfo=tz)  # Fredag 20:30

    monkeypatch.setattr(exit_mod, "datetime", _FrozenDT)

    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    action = ex._weekend_action()
    assert action["close_scalp"] is True
    assert action["tighten_sl"] is True


def test_weekend_action_friday_late_afternoon(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bedrock.bot import exit as exit_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 24, 19, 30, 0, tzinfo=tz)

    monkeypatch.setattr(exit_mod, "datetime", _FrozenDT)

    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    action = ex._weekend_action()
    assert action["close_scalp"] is False
    assert action["tighten_sl"] is True


def test_weekend_action_non_friday(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bedrock.bot import exit as exit_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 23, 20, 30, 0, tzinfo=tz)  # Torsdag

    monkeypatch.setattr(exit_mod, "datetime", _FrozenDT)

    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    action = ex._weekend_action()
    assert action == {"close_scalp": False, "tighten_sl": False}


def test_compute_weekend_sl_tightens_for_buy(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction="buy", stop_price=1.0700)
    # Close=1.0850, ATR=0.005 → new_sl = 1.0850 - 1.5×0.005 = 1.07750. Strammere enn 1.07.
    new_sl = ex._compute_weekend_sl(state, 1.0850, 0.005)
    assert new_sl is not None
    assert new_sl > 1.07


def test_compute_weekend_sl_none_when_not_tighter(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction="buy", stop_price=1.08)  # SL allerede høy
    new_sl = ex._compute_weekend_sl(state, 1.0810, 0.005)  # 1.0735 < 1.08 → ikke strammere
    assert new_sl is None


@pytest.mark.parametrize(
    ("direction", "break_even", "close", "trail", "tighter"),
    [
        # Helge-stoppen blir close ∓ 1,5 x 0,005 = 1.0875 (kjøp) / 1.0725 (salg).
        ("buy", 1.0800, 1.0950, 1.0900, None),
        ("buy", 1.0800, 1.0950, 1.0850, 1.0875),
        ("sell", 1.0800, 1.0650, 1.0700, None),
        ("sell", 1.0800, 1.0650, 1.0750, 1.0725),
    ],
    ids=[
        "kjøp-trail-strammere",
        "kjøp-helg-strammere",
        "salg-trail-strammere",
        "salg-helg-strammere",
    ],
)
def test_compute_weekend_sl_is_measured_against_the_trail_after_t1(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    direction: str,
    break_even: float,
    close: float,
    trail: float,
    tighter: float | None,
) -> None:
    """Etter T1 er stoppen megleren har trailen, ikke break-even."""
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction=direction, stop_price=break_even)
    state.trail_level = trail

    new_sl = ex._compute_weekend_sl(state, close, 0.005)

    assert new_sl == (pytest.approx(tighter) if tighter else None)


def test_set_break_even_buy_sends_amend(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0850},
        last_ask={1: 1.0852},
        symbol_price_digits={1: 5},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    entry.on_symbols_ready(client)
    entry.atr14[1] = [0.0010] * 20
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction="buy", entry_price=1.08, stop_price=1.0780)
    ex._set_break_even(state, 1)
    client.amend_sl_tp.assert_called_once()
    kwargs = client.amend_sl_tp.call_args.kwargs
    assert kwargs["position_id"] == 42
    assert kwargs["stop_loss"] > 1.0780
    assert kwargs["stop_loss"] < 1.08


def test_update_trail_ratchet_for_buy(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    entry.on_symbols_ready(client)
    entry.atr14[1] = [0.0010] * 20
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction="buy", horizon="SCALP")
    # Close=1.085, mult=1.5, ATR=0.001 → trail = 1.0835
    ex._update_trail(state, 1.085, 1, mult=1.5)
    trail1 = state.trail_level
    assert trail1 is not None and abs(trail1 - 1.0835) < 1e-9
    # Lavere close → trail skal IKKE falle (ratchet)
    ex._update_trail(state, 1.082, 1, mult=1.5)
    assert state.trail_level == trail1
    # Høyere close → trail skal heve
    ex._update_trail(state, 1.090, 1, mult=1.5)
    assert state.trail_level > trail1


def test_update_trail_respects_tighter_state_stop_price_buy(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Når state.stop_price er strammere enn trail_level (f.eks. etter
    P2.5 weekend-tighten på SWING post-T1), skal amend_sl_tp bruke den
    strammere SL — ikke overskrive den med trail_level.

    Buy: tightere SL = høyere. trail = close − mult×ATR; weekend-SL kan
    være høyere (close − weekend_mult×ATR med lavere mult).
    """
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    entry.on_symbols_ready(client)
    entry.atr14[1] = [0.0010] * 20
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction="buy", horizon="SWING", entry_price=1.080, stop_price=1.0780)
    # Simulér: weekend-tighten har satt state.stop_price = 1.0845 (strammere)
    state.stop_price = 1.0845
    # Trail: close=1.085, mult=3.5, ATR=0.001 → trail = 1.0815 (LØSERE enn weekend-SL)
    ex._update_trail(state, 1.085, 1, mult=3.5)
    # Trail-level oppdateres uavhengig (intern state)
    assert state.trail_level == 1.0815
    # Men amend skal bruke max(trail, stop_price) = 1.0845 — strammere SL
    kwargs = client.amend_sl_tp.call_args.kwargs
    assert kwargs["stop_loss"] == 1.0845, (
        f"Trail amend skulle bruke strammere weekend-SL 1.0845, men brukte {kwargs['stop_loss']}"
    )


def test_update_trail_respects_tighter_state_stop_price_sell(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Sell-speilbilde: tightere SL = lavere, så amend skal bruke
    min(trail, stop_price).
    """
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    entry.on_symbols_ready(client)
    entry.atr14[1] = [0.0010] * 20
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction="sell", horizon="SWING", entry_price=1.080, stop_price=1.0820)
    # Weekend-tighten satte state.stop_price = 1.0775 (strammere for sell = lavere)
    state.stop_price = 1.0775
    # Trail: close=1.075, mult=3.5, ATR=0.001 → trail = 1.0785 (LØSERE: høyere enn weekend-SL)
    ex._update_trail(state, 1.075, 1, mult=3.5)
    assert state.trail_level == 1.0785
    kwargs = client.amend_sl_tp.call_args.kwargs
    assert kwargs["stop_loss"] == 1.0775, (
        f"Sell trail skulle bruke strammere weekend-SL 1.0775 (lavere=strammere for sell), "
        f"men brukte {kwargs['stop_loss']}"
    )


def test_update_trail_uses_trail_level_when_it_is_tighter_buy(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Når trail-level rachet høyere enn state.stop_price (forventet i god
    progress), skal amend bruke trail_level — ikke gå tilbake til løsere SL.
    """
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    entry.on_symbols_ready(client)
    entry.atr14[1] = [0.0010] * 20
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction="buy", horizon="SCALP", entry_price=1.080, stop_price=1.0780)
    # close=1.090, mult=1.5, ATR=0.001 → trail = 1.0885 (HØYERE = strammere enn 1.0780)
    ex._update_trail(state, 1.090, 1, mult=1.5)
    assert state.trail_level == 1.0885
    kwargs = client.amend_sl_tp.call_args.kwargs
    assert kwargs["stop_loss"] == 1.0885, "Trail er strammere enn stop_price → bruk trail"


# ─────────────────────────────────────────────────────────────
# _calc_pnl
# ─────────────────────────────────────────────────────────────


def test_calc_pnl_usd_quote_buy(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0850},
        symbol_price_digits={1: 5},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(direction="buy", entry_price=1.08, full_volume=100_000)
    state.remaining_volume = 100_000
    pnl = ex._calc_pnl(state, 1.09)
    # price_diff = 0.01 (BUY), vol = 100000/100 = 1000, pnl_usd = 10.0
    assert pnl["pnl_usd"] == 10.0
    assert pnl["pips"] == 100.0


def test_calc_pnl_usd_base_usdjpy(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"USDJPY": 2},
        symbol_price_digits={2: 3},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = TradeState(
        signal_id="usdjpy-1",
        symbol_id=2,
        instrument="USDJPY",
        direction="buy",
        entry_price=150.00,
        t1_price=151.0,
        full_volume=100_000,
        remaining_volume=100_000,
        position_id=9,
        phase=TradePhase.IN_TRADE,
    )
    pnl = ex._calc_pnl(state, 151.00)
    # USD-base: pnl_jpy / close → USD. price_diff=1.0, vol=1000
    # pnl_usd = 1.0 × 1000 / 151 ≈ 6.62
    assert pnl["pnl_usd"] > 6.5
    assert pnl["pnl_usd"] < 6.7


def test_calc_pnl_empty_when_no_entry(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = TradeState(signal_id="x", entry_price=0.0)
    assert ex._calc_pnl(state, 1.08) == {}


# ─────────────────────────────────────────────────────────────
# _log_trade_closed / reconcile-logging
# ─────────────────────────────────────────────────────────────


def test_log_trade_closed_updates_entry_and_accumulates_daily_loss(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Loss → daily_loss akkumuleres via SafetyMonitor."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "signal": {"id": "sig-1"},
                        "result": None,
                        "closed_at": None,
                        "exit_reason": None,
                    }
                ]
            }
        )
    )
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.07},
        symbol_price_digits={1: 5},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=log_path,
    )
    state = TradeState(
        signal_id="sig-1",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        entry_price=1.08,
        full_volume=100_000,
        remaining_volume=100_000,
        position_id=5,
        phase=TradePhase.IN_TRADE,
    )
    ex._log_trade_closed(state, "SL", 1.07)
    data = json.loads(log_path.read_text())
    e = data["entries"][0]
    assert e["result"] == "loss"
    assert e["exit_reason"] == "SL"
    assert e["pnl"]["pnl_usd"] < 0
    # Daily-loss akkumulert
    assert safety.daily_loss > 0


def test_log_trade_closed_write_failure_still_registers_cooldown_and_daily_loss(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full disk ved logg-skriving → cooldown + daily_loss registreres likevel."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "signal": {"id": "sig-1", "position_id": 5},
                        "result": None,
                        "closed_at": None,
                        "exit_reason": None,
                    }
                ]
            }
        )
    )
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.07},
        symbol_price_digits={1: 5},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=log_path,
    )

    def _disk_full(_data: dict[str, object]) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ex, "_atomic_write_json", _disk_full)
    state = TradeState(
        signal_id="sig-1",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        entry_price=1.08,
        full_volume=100_000,
        remaining_volume=100_000,
        position_id=5,
        phase=TradePhase.IN_TRADE,
    )
    ex._log_trade_closed(state, "8-CANDLE-LOSS", 1.07)
    # Loggen er urørt (skrivingen feilet) …
    assert json.loads(log_path.read_text())["entries"][0]["result"] is None
    # … men sikkerhetsnettene gjelder
    assert safety.daily_loss > 0
    lost = entry._lost_signal_ids["sig-1"]
    assert len(lost) == 1
    assert lost[0].entry_price == 1.08


def test_log_trade_closed_no_op_when_file_missing(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Fil-mangler → logger ikke exception, ingen akkumulering."""
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "missing.json",
    )
    state = _in_trade_state()
    ex._log_trade_closed(state, "SL", 1.07)
    assert safety.daily_loss == 0


def test_log_reconcile_opened_creates_entry(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "signal_log.json"
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        symbol_info={1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=log_path,
    )
    state = _in_trade_state(full_volume=2000)
    state.horizon_config = {"exit_trail_atr_mult": {"fx": 3.5}}
    ex._log_reconcile_opened(state)
    data = json.loads(log_path.read_text())
    signal = data["entries"][0]["signal"]
    assert signal["reconciled"] is True
    assert signal["position_id"] == 42
    assert (signal["volume"], signal["trail_atr_mult"]) == (2000, 3.5)


def test_log_reconcile_opened_skips_when_already_present(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Eksisterende åpen entry for signal_id → ikke dupliser."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(json.dumps({"entries": [{"signal": {"id": "EURUSD-buy"}, "result": None}]}))
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=log_path,
    )
    state = _in_trade_state()
    ex._log_reconcile_opened(state)
    data = json.loads(log_path.read_text())
    assert len(data["entries"]) == 1


# ─────────────────────────────────────────────────────────────
# cTrader event-handlers: on_execution, on_order_error, on_reconcile
# ─────────────────────────────────────────────────────────────


def _make_position_event(
    *,
    position_id: int,
    label: str,
    filled_volume: int | None = None,
) -> MagicMock:
    """Mock event med `position` + `deal` fields matching protobuf layout."""
    event = MagicMock()
    event.HasField = lambda fld: fld in ("position", "deal")

    event.position = MagicMock()
    event.position.positionId = position_id
    event.position.HasField = lambda fld: fld == "tradeData"
    event.position.tradeData.label = label

    event.deal = MagicMock()
    event.deal.HasField = lambda fld: False  # no closePositionDetail
    event.deal.dealId = 123
    event.deal.positionId = position_id
    event.deal.dealStatus = 0
    event.deal.moneyDigits = 2
    event.deal.commission = 0
    event.deal.filledVolume = filled_volume
    event.deal.volume = filled_volume
    return event


def _make_order_event(
    *,
    order_id: int,
    label: str,
    execution_type: int,
) -> MagicMock:
    """Mock execution-event for ORDER_ACCEPTED / EXPIRED / CANCELLED / REJECTED."""
    event = MagicMock()
    event.executionType = execution_type
    event.HasField = lambda fld: fld == "order"
    event.order = MagicMock()
    event.order.orderId = order_id
    event.order.HasField = lambda fld: fld == "tradeData"
    event.order.tradeData.label = label
    return event


def test_on_execution_order_accepted_captures_order_id(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """ORDER_ACCEPTED skal sette state.order_id = real orderId fra cTrader.
    Uten dette har vi ingen orderId å kanselle med ved sweep."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType

    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    state = TradeState(
        signal_id="eur-pending",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        entry_price=1.080,
        stop_price=1.078,
        t1_price=1.085,
        full_volume=2000,
        order_id=-1,  # placeholder
        phase=TradePhase.AWAITING_CONFIRMATION,
    )
    active_states.append(state)
    event = _make_order_event(
        order_id=42,
        label="SE-eur-pending",
        execution_type=ProtoOAExecutionType.ORDER_ACCEPTED,
    )
    ex.on_execution(event)
    assert state.order_id == 42
    assert state.phase == TradePhase.AWAITING_CONFIRMATION  # still pending
    assert state in active_states


def test_on_execution_order_accepted_does_not_overwrite_market_state_order_id(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """KRITISK regresjons-vakt: ORDER_ACCEPTED skal IKKE sette order_id på
    MARKET-state. MARKET har order_id=None som default; is_limit-check
    (`state.order_id is not None and state.order_id != 0`) bruker det
    til å bestemme at SL/TP må amendes etter fill. Hvis vi overskriver
    med real orderId, vil MARKET-fill aldri amende SL/TP og posisjonen
    kjører uten beskyttelse.
    """
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType

    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    state = TradeState(
        signal_id="market-sig",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        order_id=None,  # MARKET — ingen placeholder satt av entry.py
        phase=TradePhase.AWAITING_CONFIRMATION,
    )
    active_states.append(state)
    event = _make_order_event(
        order_id=999,
        label="SE-market-sig",
        execution_type=ProtoOAExecutionType.ORDER_ACCEPTED,
    )
    ex.on_execution(event)
    # MARKET-state skal beholde order_id=None — ellers bryter is_limit-checken
    assert state.order_id is None, (
        "ORDER_ACCEPTED på MARKET-state skal IKKE sette order_id "
        "(ville brutt is_limit-check + ført til MARKET-fill uten SL/TP)"
    )


def test_on_execution_order_expired_removes_state(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """ORDER_EXPIRED på en LIMIT skal fjerne AWAITING_CONFIRMATION-state
    så ny signal kan opprette fersk state for samme (instrument, dir, hor)."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType

    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    state = TradeState(
        signal_id="expired-sig",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        order_id=42,
        phase=TradePhase.AWAITING_CONFIRMATION,
    )
    active_states.append(state)
    event = _make_order_event(
        order_id=42,
        label="SE-expired-sig",
        execution_type=ProtoOAExecutionType.ORDER_EXPIRED,
    )
    ex.on_execution(event)
    assert state not in active_states


def test_on_execution_order_rejected_removes_state(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """ORDER_REJECTED (server avviste LIMIT — feil pris/volum/etc.) skal
    fjerne staten så dedup-blokken ikke holder igjen for samme triplet."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType

    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    state = TradeState(
        signal_id="rejected-sig",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        order_id=-1,  # rejected før real orderId ble allokert
        phase=TradePhase.AWAITING_CONFIRMATION,
    )
    active_states.append(state)
    event = _make_order_event(
        order_id=0,
        label="SE-rejected-sig",
        execution_type=ProtoOAExecutionType.ORDER_REJECTED,
    )
    ex.on_execution(event)
    assert state not in active_states


def test_on_execution_order_expired_skips_in_trade_state(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """ORDER_EXPIRED på state som er IN_TRADE (= LIMIT er fylt; expiry-event
    er for et annet pending-LIMIT for samme symbol) skal IKKE fjerne staten."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType

    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    state = TradeState(
        signal_id="filled-sig",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        order_id=42,
        phase=TradePhase.IN_TRADE,
    )
    active_states.append(state)
    event = _make_order_event(
        order_id=42,
        label="SE-filled-sig",
        execution_type=ProtoOAExecutionType.ORDER_EXPIRED,
    )
    ex.on_execution(event)
    assert state in active_states  # IN_TRADE-state bevart


def test_on_execution_flips_to_in_trade_and_amends_sl_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0799},
        last_ask={1: 1.0801},
        symbol_price_digits={1: 5},
    )
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    # AWAITING-state med signal_id matching label
    state = TradeState(
        signal_id="eur-1",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        entry_price=1.0801,
        stop_price=1.0780,
        t1_price=1.0850,
        full_volume=2000,
        phase=TradePhase.AWAITING_CONFIRMATION,
    )
    active_states.append(state)
    event = _make_position_event(position_id=99, label="SE-eur-1", filled_volume=2000)
    ex.on_execution(event)
    assert state.phase == TradePhase.IN_TRADE
    assert state.position_id == 99
    assert state.remaining_volume == 2000
    # MARKET → SL/TP ammendes etter fill
    client.amend_sl_tp.assert_called_once()
    kwargs = client.amend_sl_tp.call_args.kwargs
    assert kwargs["position_id"] == 99
    assert abs(kwargs["stop_loss"] - 1.0780) < 1e-9


def test_on_execution_partial_fill_records_actual_volume(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0799},
        last_ask={1: 1.0801},
        symbol_price_digits={1: 5},
    )
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    state = TradeState(
        signal_id="eur-1",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        entry_price=1.08,
        stop_price=1.07,
        t1_price=1.09,
        full_volume=2000,
        phase=TradePhase.AWAITING_CONFIRMATION,
    )
    active_states.append(state)
    event = _make_position_event(position_id=5, label="SE-eur-1", filled_volume=1500)
    ex.on_execution(event)
    assert state.full_volume == 1500
    assert state.remaining_volume == 1500


def test_on_execution_duplicate_event_ignored(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    state = _in_trade_state()
    active_states.append(state)
    event = _make_position_event(
        position_id=42, label=f"SE-{state.signal_id}", filled_volume=state.full_volume
    )
    ex.on_execution(event)
    # Ingen endring + ikke nytt amend
    client.amend_sl_tp.assert_not_called()


def test_on_execution_non_se_label_ignored(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    state = TradeState(
        signal_id="eur-1",
        symbol_id=1,
        phase=TradePhase.AWAITING_CONFIRMATION,
    )
    active_states.append(state)
    event = _make_position_event(position_id=7, label="MANUAL-trade", filled_volume=1000)
    ex.on_execution(event)
    assert state.phase == TradePhase.AWAITING_CONFIRMATION


def test_on_order_error_position_not_found_detects_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """POSITION_NOT_FOUND + last_price nær T1 → reason=TP."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(json.dumps({"entries": [{"signal": {"id": "eur-1"}, "result": None}]}))
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0849},  # nær T1=1.0850
        symbol_price_digits={1: 5},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    state = _in_trade_state()
    state.signal_id = "eur-1"
    active_states.append(state)
    event = MagicMock()
    event.errorCode = "POSITION_NOT_FOUND"
    event.positionId = state.position_id
    event.orderId = 0
    event.description = "Posisjon stengt eksternt"
    ex.on_order_error(event)
    data = json.loads(log_path.read_text())
    assert data["entries"][0]["exit_reason"] == "TP"
    assert state not in active_states


def test_on_order_error_position_not_found_does_not_cascade(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """POSITION_NOT_FOUND scopes til DEN posisjonen — andre åpne states
    skal IKKE masse-lukkes (regresjonsvern mot logg/cTrader-desync)."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {"signal": {"id": "eur-1"}, "result": None},
                    {"signal": {"id": "eur-2"}, "result": None},
                ]
            }
        )
    )
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    closing = _in_trade_state(position_id=42)
    closing.signal_id = "eur-1"
    surviving = _in_trade_state(position_id=99)
    surviving.signal_id = "eur-2"
    active_states.extend([closing, surviving])
    event = MagicMock()
    event.errorCode = "POSITION_NOT_FOUND"
    event.positionId = 42
    event.orderId = 0
    ex.on_order_error(event)
    assert closing not in active_states
    assert surviving in active_states
    data = json.loads(log_path.read_text())
    by_id = {e["signal"]["id"]: e for e in data["entries"]}
    assert by_id["eur-1"]["result"] is not None
    assert by_id["eur-2"]["result"] is None


def test_on_order_error_parses_position_id_from_description(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """cTrader-error-eventet mangler positionId/orderId i praksis — ID-en
    står kun i beskrivelsen. Uten parse-fallback ble staten aldri pruned
    og trail-amend re-trigget POSITION_NOT_FOUND hvert kvarter
    (observert 2026-06-11, posId 16742913, 13+ ganger)."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(json.dumps({"entries": [{"signal": {"id": "eur-1"}, "result": None}]}))
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0781},  # nær stop=1.0780 → reason=SL
        symbol_price_digits={1: 5},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    state = _in_trade_state(position_id=16742913)
    state.signal_id = "eur-1"
    active_states.append(state)
    event = MagicMock()
    event.errorCode = "POSITION_NOT_FOUND"
    event.positionId = 0  # mangler — som i ekte cTrader-events
    event.orderId = 0
    event.description = "Position not found with id 16742913"
    ex.on_order_error(event)
    assert state not in active_states
    data = json.loads(log_path.read_text())
    assert data["entries"][0]["exit_reason"] == "SL"


def test_on_order_error_position_not_found_no_match_keeps_states(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """POSITION_NOT_FOUND for ukjent posId → ingen state fjernes."""
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(position_id=42)
    active_states.append(state)
    event = MagicMock()
    event.errorCode = "POSITION_NOT_FOUND"
    event.positionId = 12345  # ikke i active_states
    event.orderId = 0
    ex.on_order_error(event)
    assert state in active_states


def test_on_order_error_cleans_stuck_state(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Ikke-POSITION_NOT_FOUND error → rydd stuck states (aldri fikk pos)."""
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    stuck = TradeState(
        signal_id="stuck-1",
        symbol_id=1,
        entry_price=1.08,
        phase=TradePhase.AWAITING_CONFIRMATION,
    )
    active_states.append(stuck)
    event = MagicMock()
    event.errorCode = "MARKET_CLOSED"
    event.description = "market closed"
    ex.on_order_error(event)
    assert stuck not in active_states


def test_on_reconcile_creates_states(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1, "GOLD": 2},
        symbol_info={1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    # Bygg res med 2 posisjoner, én SE og én manuell
    pos_se = MagicMock()
    pos_se.positionId = 100
    pos_se.HasField = lambda fld: fld == "tradeData"
    pos_se.tradeData.label = "SE-eur-reconcile"
    pos_se.tradeData.symbolId = 1
    pos_se.tradeData.tradeSide = 1  # BUY
    pos_se.tradeData.volume = 2000
    pos_se.stopLoss = 1.0780
    pos_se.takeProfit = 1.0850
    pos_se.price = 1.0800

    pos_manual = MagicMock()
    pos_manual.positionId = 200
    pos_manual.HasField = lambda fld: fld == "tradeData"
    pos_manual.tradeData.label = "MANUAL-trade"

    res = MagicMock()
    res.position = [pos_se, pos_manual]
    ex.on_reconcile(res)
    assert len(active_states) == 1
    state = active_states[0]
    assert state.position_id == 100
    assert state.reconciled is True
    assert state.reconciled_sl == 1.0780
    assert state.reconciled_tp == 1.0850
    assert state.t1_price_reached is False  # has_tp=True → ikke short-circuit
    assert state.instrument == "EURUSD"


def test_on_reconcile_skips_duplicates(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Allerede i active_states med samme position_id → skip."""
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    active_states.append(_in_trade_state(position_id=100))
    pos = MagicMock()
    pos.positionId = 100
    pos.HasField = lambda fld: fld == "tradeData"
    pos.tradeData.label = "SE-x"
    pos.tradeData.symbolId = 1
    pos.tradeData.tradeSide = 1
    pos.tradeData.volume = 2000
    pos.stopLoss = 1.07
    pos.takeProfit = 1.08
    pos.price = 1.075
    res = MagicMock()
    res.position = [pos]
    ex.on_reconcile(res)
    assert len(active_states) == 1  # ingen duplikat


def _make_reconcile_pos(
    *,
    position_id: int,
    label: str,
    symbol_id: int,
    side: int,
    volume: int,
    stop_loss: float,
    take_profit: float,
    price: float,
) -> MagicMock:
    """Helper for å bygge en cTrader Position-mock for reconcile-tester."""
    pos = MagicMock()
    pos.positionId = position_id
    pos.HasField = lambda fld: fld == "tradeData"
    pos.tradeData.label = label
    pos.tradeData.symbolId = symbol_id
    pos.tradeData.tradeSide = side
    pos.tradeData.volume = volume
    pos.stopLoss = stop_loss
    pos.takeProfit = take_profit
    pos.price = price
    return pos


def test_on_reconcile_restores_sl_tp_from_signal_log_when_server_has_zero(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Bot restarter ofte; cTrader kan rapportere SL=0 fordi tidligere
    amend-kall feilet. Reconcile må slå opp original SL/TP fra
    signal_log.json og sende amend slik at posisjonen igjen er
    beskyttet — uten å overskrive SL som faktisk ER satt på server."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "timestamp": "2026-05-04 18:00 timezone.utc",
                        "result": None,
                        "signal": {
                            "id": "ce2d898262d0",
                            "instrument": "PLATINUM",
                            "direction": "BUY",
                            "entry": 1972.80,
                            "stop": 1966.0,
                            "t1": 2074.80,
                            "position_id": 16567511,
                            "horizon": "SWING",
                            "volume": 200,
                            "trail_atr_mult": 4.0,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(
        symbol_map={"PLATINUM": 1},
        symbol_info={1: {"lot_size": 100, "min_volume": 100, "step_volume": 100}},
        symbol_price_digits={1: 2},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    pos = _make_reconcile_pos(
        position_id=16567511,
        label="SE-ce2d898262d0",
        symbol_id=1,
        side=1,
        volume=200,
        stop_loss=0.0,
        take_profit=0.0,
        price=1972.80,
    )
    res = MagicMock()
    res.position = [pos]
    ex.on_reconcile(res)

    # Amend må ha blitt sendt for å gjenopprette SL/TP
    client.amend_sl_tp.assert_called_once()
    kwargs = client.amend_sl_tp.call_args.kwargs
    assert kwargs["position_id"] == 16567511
    assert kwargs["stop_loss"] == 1966.0
    assert kwargs["take_profit"] == 2074.80
    assert kwargs["trailing_stop_loss"] is None  # før T1

    # State skal nå reflektere gjenopprettede verdier
    state = active_states[0]
    assert state.horizon_config == {"exit_trail_atr_mult": {"platinum": 4.0}}
    assert state.stop_price == 1966.0
    assert state.t1_price == 2074.80
    assert state.t1_hit is False  # Restored TP → ikke trail-only-modus
    assert state.reconciled_sl == 1966.0
    assert state.reconciled_tp == 2074.80


def test_on_reconcile_does_not_overwrite_existing_server_sl(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Hvis server allerede har SL/TP satt, restore-logikken skal IKKE
    sende ekstra amend (no-op). Vi sletter ikke eksisterende beskyttelse."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "result": None,
                        "signal": {
                            "id": "abc123",
                            "stop": 1900.0,
                            "t1": 2100.0,
                            "position_id": 999,
                            "instrument": "PLATINUM",
                            "direction": "BUY",
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(
        symbol_map={"PLATINUM": 1},
        symbol_price_digits={1: 2},
        symbol_info={1: {"lot_size": 100, "min_volume": 100, "step_volume": 100}},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    # Server har allerede SL=1950, TP=2050 (ulik fra signal_log) — vi skal IKKE røre den
    pos = _make_reconcile_pos(
        position_id=999,
        label="SE-abc123",
        symbol_id=1,
        side=1,
        volume=200,
        stop_loss=1950.0,
        take_profit=2050.0,
        price=1980.0,
    )
    res = MagicMock()
    res.position = [pos]
    ex.on_reconcile(res)
    client.amend_sl_tp.assert_not_called()
    state = active_states[0]
    assert state.stop_price == 1950.0  # uendret fra server
    assert state.t1_price == 2050.0


def test_p0_sl_breach_closes_buy_when_close_below_stop(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Software-SL-breach-vakt: hvis 15m-close er ≤ SL for BUY, bot
    stenger selv om server-side SL mangler. Beskytter mot scenarioet der
    amend feilet og posisjonen ligger ubeskyttet på cTrader-server.
    Stubben har ingen kurs, så candlen gjelder alene."""
    client = _make_client_stub(symbol_map={"PLATINUM": 1}, symbol_price_digits={1: 2})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [3.5] * 20
    state = _in_trade_state(
        instrument="PLATINUM",
        direction="buy",
        horizon="SWING",
        entry_price=1976.05,
        stop_price=1966.68,
        t1_price=2074.80,
    )
    active_states.append(state)
    candle = Candle(
        open=1970.0,
        high=1970.0,
        low=1963.0,
        close=1963.5,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_called_once()
    assert state not in active_states


def test_p0_sl_breach_closes_sell_when_close_above_stop(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Speilbilde for SELL: close ≥ SL → stenger. Heller ikke her er
    kursen nå kjent."""
    client = _make_client_stub(symbol_map={"AUDUSD": 1}, symbol_price_digits={1: 5})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.001] * 20
    state = _in_trade_state(
        instrument="AUDUSD",
        direction="sell",
        horizon="SWING",
        entry_price=0.71744,
        stop_price=0.71860,
        t1_price=0.71058,
    )
    active_states.append(state)
    candle = Candle(
        open=0.7180,
        high=0.7195,
        low=0.7180,
        close=0.7191,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_called_once()
    assert state not in active_states


def test_p0_sl_breach_skipped_when_stop_price_zero(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Hvis state.stop_price=0 (tatt over uten stopp hos megler og i loggen),
    P0 skal IKKE prøve å stenge basert på SL — geo-spike kan fortsatt fyre."""
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14[1] = [0.0010] * 20
    state = _in_trade_state(direction="sell", horizon="SWING", t1_price=1.0750)
    state.stop_price = 0.0
    active_states.append(state)
    # Liten move (under geo-spike-terskel) — ingen close skal fyre
    candle = Candle(
        open=1.080,
        high=1.0805,
        low=1.080,
        close=1.0804,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)
    client.close_position.assert_not_called()


def test_on_reconcile_logs_warning_when_no_signal_log_match(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """SL=0 + ingen match i signal_log → log warning, ikke send amend.
    Posisjonen står ubeskyttet men minst ikke tom-amendet til 0."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(json.dumps({"entries": []}), encoding="utf-8")
    client = _make_client_stub(
        symbol_map={"PLATINUM": 1},
        symbol_price_digits={1: 2},
        symbol_info={1: {"lot_size": 100, "min_volume": 100, "step_volume": 100}},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    pos = _make_reconcile_pos(
        position_id=42,
        label="SE-orphan",
        symbol_id=1,
        side=1,
        volume=200,
        stop_loss=0.0,
        take_profit=0.0,
        price=1972.0,
    )
    res = MagicMock()
    res.position = [pos]
    with caplog.at_level("WARNING"):
        ex.on_reconcile(res)
    client.amend_sl_tp.assert_not_called()
    assert any(
        "RECONCILE-RESTORE" in r.message and "fant ikke" in r.message for r in caplog.records
    ), "Forventet RECONCILE-RESTORE warning"


def test_on_reconcile_makro_activates_trail_from_signal_log(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """MAKRO-posisjoner har trail_active=True fra entry by design (entry.py:
    752–765, ingen fast TP). Reconcile må gjenopprette dette ved restart —
    ellers står MAKRO kun på hard SL."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "timestamp": "2026-05-04 18:00 timezone.utc",
                        "result": None,
                        "signal": {
                            "id": "makro-trade",
                            "instrument": "OIL WTI",
                            "direction": "SELL",
                            "entry": 106.33,
                            "stop": 106.74,
                            "t1": None,
                            "position_id": 9001,
                            "horizon": "MAKRO",
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(
        symbol_map={"OIL WTI": 1},
        symbol_info={1: {"lot_size": 100, "min_volume": 100, "step_volume": 100}},
        symbol_price_digits={1: 2},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    pos = _make_reconcile_pos(
        position_id=9001,
        label="SE-makro-trade",
        symbol_id=1,
        side=2,
        volume=200,
        stop_loss=106.74,
        take_profit=0.0,
        price=106.33,
    )
    res = MagicMock()
    res.position = [pos]
    ex.on_reconcile(res)

    state = active_states[0]
    assert state.horizon == "MAKRO"
    assert state.trail_active is True
    assert state.t1_price_reached is True  # MAKRO har aldri T1 by design
    # Ingen amend skal sendes for MAKRO uten TP — tail-only er korrekt
    client.amend_sl_tp.assert_not_called()


def test_on_reconcile_restores_tp_when_server_lost_it_but_log_has_t1(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """SCALP/SWING med server-SL ok men TP=0 + signal_log har gyldig t1 →
    amend TP tilbake til server, og t1_price_reached=False slik at T1-grenen
    i exit-loopen virker normalt (partial-close + BE + trail)."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "timestamp": "2026-05-04 18:00 timezone.utc",
                        "result": None,
                        "signal": {
                            "id": "swing-trade",
                            "instrument": "PLATINUM",
                            "direction": "BUY",
                            "entry": 1972.80,
                            "stop": 1966.0,
                            "t1": 2074.80,
                            "position_id": 7001,
                            "horizon": "SWING",
                            "volume": 200,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(
        symbol_map={"PLATINUM": 1},
        symbol_info={1: {"lot_size": 100, "min_volume": 100, "step_volume": 100}},
        symbol_price_digits={1: 2},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    pos = _make_reconcile_pos(
        position_id=7001,
        label="SE-swing-trade",
        symbol_id=1,
        side=1,
        volume=200,
        stop_loss=1966.0,  # Server-SL ok
        take_profit=0.0,  # Server-TP mistet
        price=1972.80,
    )
    res = MagicMock()
    res.position = [pos]
    ex.on_reconcile(res)

    # Amend skal være sendt for å gjenopprette TP
    client.amend_sl_tp.assert_called_once()
    kwargs = client.amend_sl_tp.call_args.kwargs
    assert kwargs["take_profit"] == 2074.80
    state = active_states[0]
    assert state.horizon == "SWING"
    assert state.t1_price == 2074.80
    assert state.t1_price_reached is False
    assert state.trail_active is False  # T1-flow vil aktivere ved hit


def test_on_reconcile_swing_without_t1_activates_emergency_trail(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """SCALP/SWING uten TP både på server og i log → kun hard SL som exit.
    Bot aktiverer trail som nød-exit slik at posisjonen får progressiv
    beskyttelse selv uten kjent T1-mål."""
    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "timestamp": "2026-05-04 18:00 timezone.utc",
                        "result": None,
                        "signal": {
                            "id": "no-tp-swing",
                            "instrument": "PLATINUM",
                            "direction": "SELL",
                            "entry": 1972.0,
                            "stop": 1980.0,
                            "t1": 0.0,
                            "position_id": 7002,
                            "horizon": "SWING",
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(
        symbol_map={"PLATINUM": 1},
        symbol_info={1: {"lot_size": 100, "min_volume": 100, "step_volume": 100}},
        symbol_price_digits={1: 2},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    pos = _make_reconcile_pos(
        position_id=7002,
        label="SE-no-tp-swing",
        symbol_id=1,
        side=2,
        volume=200,
        stop_loss=1980.0,
        take_profit=0.0,
        price=1972.0,
    )
    res = MagicMock()
    res.position = [pos]
    ex.on_reconcile(res)

    state = active_states[0]
    assert state.horizon == "SWING"
    assert state.t1_price == 0.0  # Ingen kjent TP
    assert state.trail_active is True  # Nød-exit aktivert
    client.amend_sl_tp.assert_not_called()


# ─────────────────────────────────────────────────────────────
# Price-digits-rounding på amend (cTrader avviser flere desimaler)
# ─────────────────────────────────────────────────────────────


def test_amend_sl_tp_rounds_trail_to_symbol_price_digits(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Trail-amend må runde stop_loss til symbolets price_digits.
    Eksempel: PLATINUM med digits=2 fikk tidligere SL=1966.6750244140626
    fra ATR-aritmetikk (float-presisjon) og cTrader avviste med
    INVALID_REQUEST. Med rounding må verdien bli 1966.68.
    """
    client = _make_client_stub(symbol_map={"PLATINUM": 1}, symbol_price_digits={1: 2})
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    entry.on_symbols_ready(client)
    entry.atr14[1] = [3.5] * 20
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(
        instrument="PLATINUM",
        direction="buy",
        horizon="SWING",
        entry_price=1972.80,
        stop_price=1966.0,
    )
    # close=1980 mult=2 ATR=3.5 → trail = 1980 − 7 = 1973.0 (eksakt)
    # Tving en float som har for mange desimaler ved å la state.stop_price
    # være strammere — koden velger max(trail, stop) for buy.
    state.stop_price = 1966.6750244140626
    ex._update_trail(state, 1980.0, 1, mult=2.0)
    kwargs = client.amend_sl_tp.call_args.kwargs
    sent_sl = kwargs["stop_loss"]
    assert sent_sl == round(sent_sl, 2), f"SL {sent_sl} har flere desimaler enn price_digits=2"
    assert sent_sl == 1973.0  # trail vinner; rundet eksakt


def test_amend_sl_tp_rounds_break_even_to_symbol_price_digits(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Break-even-amend må også runde. PLATINUM digits=2."""
    client = _make_client_stub(
        symbol_map={"PLATINUM": 1},
        last_bid={1: 1985.0},
        last_ask={1: 1985.0},
        symbol_price_digits={1: 2},
    )
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        stats_path=tmp_path / "s.json",
    )
    entry.on_symbols_ready(client)
    entry.atr14[1] = [3.5] * 20
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=[],
        entry=entry,
        trade_log_path=tmp_path / "l.json",
    )
    state = _in_trade_state(
        instrument="PLATINUM",
        direction="buy",
        horizon="SWING",
        entry_price=1972.7654321,
        stop_price=1966.0,
    )
    ex._set_break_even(state, 1)
    kwargs = client.amend_sl_tp.call_args.kwargs
    sent_sl = kwargs["stop_loss"]
    assert sent_sl == round(sent_sl, 2), f"BE-SL {sent_sl} har flere desimaler enn price_digits=2"


# ─────────────────────────────────────────────────────────────
# P3.5: MAKRO skal IKKE bot-trail'es (session 2026-06-11)
# ─────────────────────────────────────────────────────────────


def test_p3_5_makro_skips_bot_side_trail(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """MAKRO med trail_active=True skal IKKE få bot-side 1H-ATR-trail.

    cTrader server-side trailing (aktivert ved entry på original
    SL-distanse, 1.5×ATR(D1)) eier MAKRO-exiten. Bot-side trail på
    2.5-3.5×ATR(1H) amendet bort den brede generator-SL-en umiddelbart:
    live-data 2026-05/06 viste median holdetid 1.2t (forventet 720-2160t)
    og 10 % winrate. Regresjonsvern for exit.py P3.5-scoping.
    """
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0805},
        last_ask={1: 1.0807},
        symbol_price_digits={1: 5},
    )
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    # 1H-ATR tilgjengelig — gammel oppførsel ville trail'et på denne
    entry.atr14_h1[1] = [0.0010] * 20
    entry.atr14[1] = [0.0010] * 20
    # MAKRO: ingen T1, bred SL, trail_active fra entry (som i entry.py)
    state = _in_trade_state(
        horizon="MAKRO",
        entry_price=1.0800,
        stop_price=1.0650,  # 1.5×dATR-aktig bred SL
        t1_price=0.0,
    )
    state.trail_active = True
    state.t1_hit = True
    state.t1_price_reached = True
    active_states.append(state)

    # Liten bevegelse mot posisjonen — gammel bot-trail ville amendet SL
    # til ~close - 2.5×ATR(1H) og stengt på neste candle under trail
    candle = Candle(
        open=1.0808,
        high=1.0810,
        low=1.0800,
        close=1.0805,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)

    # Ingen bot-side trail: ingen trail_level, ingen SL-amend, ingen close
    assert state.trail_level is None
    assert not client.amend_sl_tp.called
    assert not client.close_position.called
    assert state in active_states


def test_p3_5_swing_still_trails_post_t1(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """SWING post-T1 beholder bot-side trail — kun MAKRO er unntatt."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0860},
        last_ask={1: 1.0862},
        symbol_price_digits={1: 5},
    )
    entry, ex = _make_engines(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
    )
    entry.atr14_h1[1] = [0.0010] * 20
    entry.atr14[1] = [0.0010] * 20
    state = _in_trade_state(horizon="SWING")
    state.trail_active = True
    state.t1_hit = True
    state.t1_price_reached = True
    active_states.append(state)

    candle = Candle(
        open=1.0858,
        high=1.0862,
        low=1.0855,
        close=1.0860,
        volume=0,
        timestamp=datetime.now(timezone.utc),
    )
    ex.manage_open_positions(1, candle)

    assert state.trail_level is not None
    assert client.amend_sl_tp.called


# ─────────────────────────────────────────────────────────────
# Server-side lukking (DEAL-CLOSE) → logg + fjern state
# (fix 2026-09-04: «SL-BREACH» var feilmerket server-SL)
# ─────────────────────────────────────────────────────────────


def _make_close_event(
    *,
    position_id: int,
    label: str,
    gross_cents: int,
    exec_price: float,
    closed_volume: int,
    position_status: int = 2,  # POSITION_STATUS_CLOSED
    with_position: bool = True,
) -> MagicMock:
    """Execution-event med deal.closePositionDetail slik cTrader sender
    ved SL/TP/trail/manuell lukking (positionStatus=2 = CLOSED)."""
    event = MagicMock()
    event.executionType = 3  # ORDER_FILLED
    fields = {"deal", "position"} if with_position else {"deal"}
    event.HasField = lambda fld: fld in fields

    event.deal = MagicMock()
    event.deal.HasField = lambda fld: fld == "closePositionDetail"
    event.deal.dealId = 555
    event.deal.positionId = position_id
    event.deal.dealStatus = 2
    event.deal.moneyDigits = 2
    event.deal.commission = 0
    event.deal.executionPrice = exec_price
    event.deal.closePositionDetail.grossProfit = gross_cents
    event.deal.closePositionDetail.swap = 0
    event.deal.closePositionDetail.commission = 0
    event.deal.closePositionDetail.closedVolume = closed_volume

    event.position = MagicMock()
    event.position.positionId = position_id
    event.position.positionStatus = position_status
    event.position.HasField = lambda fld: fld == "tradeData"
    event.position.tradeData.label = label
    return event


def _write_open_log(path: Path, *entries: dict) -> None:
    path.write_text(json.dumps({"entries": list(entries)}))


def _open_entry(signal_id: str, position_id: int, **sig: object) -> dict:
    return {
        "timestamp": "2026-09-01 10:00 timezone.utc",
        "closed_at": None,
        "result": None,
        "exit_reason": None,
        "signal": {
            "id": signal_id,
            "instrument": "EURUSD",
            "direction": "BUY",
            "entry": 1.08,
            "stop": 1.078,
            "t1": 1.085,
            "position_id": position_id,
            **sig,
        },
    }


def test_on_execution_server_sl_close_logs_real_pnl_and_removes_state(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    state = _in_trade_state(position_id=42)
    active_states.append(state)
    _write_open_log(tmp_path / "signal_log.json", _open_entry(state.signal_id, 42))

    ex.on_execution(
        _make_close_event(
            position_id=42,
            label=f"SE-{state.signal_id}",
            gross_cents=-420,
            exec_price=1.07795,
            closed_volume=2000,
        )
    )

    assert state not in active_states
    client.close_position.assert_not_called()  # ingen død close → ingen POSITION_NOT_FOUND
    e = json.loads((tmp_path / "signal_log.json").read_text())["entries"][0]
    assert e["result"] == "loss"
    assert e["exit_reason"] == "SL"
    assert e["pnl"]["pnl_real"] is True
    assert e["pnl"]["pnl_usd"] == -4.2
    assert e["pnl"]["close_price"] == 1.07795
    assert safety.daily_loss == pytest.approx(4.2)


def test_on_execution_server_close_classifies_tp_and_trail(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    tp_state = _in_trade_state(position_id=42)
    trail_state = _in_trade_state(position_id=43, stop_price=1.0820)  # SL flyttet i pluss
    trail_state.signal_id = "eur-trail"
    active_states.extend([tp_state, trail_state])
    _write_open_log(
        tmp_path / "signal_log.json",
        _open_entry(tp_state.signal_id, 42),
        _open_entry(trail_state.signal_id, 43),
    )

    ex.on_execution(
        _make_close_event(
            position_id=42, label="SE-x", gross_cents=1000, exec_price=1.0851, closed_volume=2000
        )
    )
    ex.on_execution(
        _make_close_event(
            position_id=43, label="SE-y", gross_cents=400, exec_price=1.0819, closed_volume=2000
        )
    )

    assert active_states == []
    entries = {
        e["signal"]["position_id"]: e
        for e in json.loads((tmp_path / "signal_log.json").read_text())["entries"]
    }
    assert entries[42]["exit_reason"] == "TP"
    assert entries[42]["result"] == "win"
    assert entries[43]["exit_reason"] == "TRAIL"
    assert entries[43]["result"] == "win"


def test_on_execution_partial_close_status_open_smaller_volume_keeps_state(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    state = _in_trade_state(position_id=42, full_volume=4000)
    # P3 oppdaterer remaining FØR dealen kommer → closedVolume == remaining.
    # positionStatus=OPEN skal likevel vinne (ikke full lukking).
    state.remaining_volume = 2000
    active_states.append(state)
    _write_open_log(tmp_path / "signal_log.json", _open_entry(state.signal_id, 42))

    ex.on_execution(
        _make_close_event(
            position_id=42,
            label=f"SE-{state.signal_id}",
            gross_cents=500,
            exec_price=1.085,
            closed_volume=2000,
            position_status=1,  # OPEN
        )
    )
    assert state in active_states
    assert state._real_pnl == pytest.approx(5.0)  # type: ignore[attr-defined]
    e = json.loads((tmp_path / "signal_log.json").read_text())["entries"][0]
    assert e["result"] is None


def test_on_execution_deal_close_after_bot_close_patches_real_pnl(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Bot lukket (state fjernet, entry logget [est]) → deal kommer
    etterpå → entry patches med ekte PnL + fill-pris."""
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    closed = _open_entry("eur-bot", 42)
    closed.update(
        result="loss",
        exit_reason="SL-BREACH",
        closed_at="2026-09-01 12:00 timezone.utc",
        pnl={"close_price": 1.0770, "pips": -30.0, "pnl_usd": -6.0},
    )
    _write_open_log(tmp_path / "signal_log.json", closed)

    ex.on_execution(
        _make_close_event(
            position_id=42,
            label="SE-eur-bot",
            gross_cents=-350,
            exec_price=1.07801,
            closed_volume=2000,
        )
    )
    e = json.loads((tmp_path / "signal_log.json").read_text())["entries"][0]
    assert e["pnl"]["pnl_usd"] == -3.5
    assert e["pnl"]["pnl_real"] is True
    assert e["pnl"]["close_price"] == 1.07801
    assert e["exit_reason"] == "SL-BREACH"  # årsak beholdes, tall korrigeres

    # Idempotent: ny deal på samme pos endrer ikke
    ex.on_execution(
        _make_close_event(
            position_id=42, label="SE-eur-bot", gross_cents=-999, exec_price=1.0, closed_volume=2000
        )
    )
    e = json.loads((tmp_path / "signal_log.json").read_text())["entries"][0]
    assert e["pnl"]["pnl_usd"] == -3.5


def test_log_trade_closed_prefers_position_id_over_signal_id(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """To åpne entries med samme signal-id (zombie + re-entry): lukkingen
    skal treffe entry med matchende position_id, ikke eldste."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1}, last_bid={1: 1.07}, symbol_price_digits={1: 5}
    )
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    _write_open_log(
        tmp_path / "signal_log.json",
        _open_entry("eur-1", 41),  # eldst, zombie
        _open_entry("eur-1", 42),
    )
    state = _in_trade_state(position_id=42)
    state.signal_id = "eur-1"
    ex._log_trade_closed(state, "SL", 1.078)
    entries = json.loads((tmp_path / "signal_log.json").read_text())["entries"]
    assert entries[0]["result"] is None  # zombie urørt
    assert entries[1]["result"] == "loss"
    assert entries[1]["signal"]["position_id"] == 42


def test_log_trade_closed_partial_real_plus_estimate_for_remainder(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Post-T1 bot-lukking: real fra T1-partial + estimat for resten,
    merket pnl_real_partial (patches når siste deal kommer)."""
    client = _make_client_stub(symbol_map={"EURUSD": 1}, symbol_price_digits={1: 5})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    _write_open_log(tmp_path / "signal_log.json", _open_entry("eur-1", 42))
    state = _in_trade_state(position_id=42, full_volume=200_000)
    state.signal_id = "eur-1"
    state.remaining_volume = state.booked_volume = 100_000
    state._real_pnl = 5.0  # type: ignore[attr-defined]
    ex._log_trade_closed(state, "TRAIL", 1.0820)
    e = json.loads((tmp_path / "signal_log.json").read_text())["entries"][0]
    assert e["pnl"]["pnl_real_partial"] == 5.0
    assert "pnl_real" not in e["pnl"]
    # est for rest: (1.0820-1.08) × 1000 lots-enheter = +2.0 → total 7.0
    assert e["pnl"]["pnl_usd"] == pytest.approx(7.0)


def test_on_reconcile_prunes_state_missing_at_broker(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """State med position_id som ikke finnes i reconcile-svaret er en
    fantom → logges lost-close og fjernes; reelle posisjoner beholdes."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0790},
        symbol_price_digits={1: 5},
        symbol_info={1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}},
    )
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    phantom = _in_trade_state(position_id=42)
    phantom.signal_id = "eur-phantom"
    real = _in_trade_state(position_id=43)
    real.signal_id = "eur-real"
    active_states.extend([phantom, real])
    _write_open_log(
        tmp_path / "signal_log.json",
        _open_entry("eur-phantom", 42),
        _open_entry("eur-real", 43),
    )
    res = MagicMock()
    res.position = [
        _make_reconcile_pos(
            position_id=43,
            label="SE-eur-real",
            symbol_id=1,
            side=1,
            volume=2000,
            stop_loss=1.078,
            take_profit=1.085,
            price=1.08,
        )
    ]
    ex.on_reconcile(res)

    assert phantom not in active_states
    assert real in active_states
    assert len(active_states) == 1
    entries = {
        e["signal"]["position_id"]: e
        for e in json.loads((tmp_path / "signal_log.json").read_text())["entries"]
    }
    assert entries[42]["exit_reason"] == "lost-close"
    assert entries[42]["result"] is not None
    assert entries[43]["result"] is None


# ─────────────────────────────────────────────────────────────
# on_trailing_sl_changed (ProtoOATrailingSLChangedEvent, 2107)
# ─────────────────────────────────────────────────────────────


def _trail_event(position_id: int, stop_price: float) -> MagicMock:
    return MagicMock(positionId=position_id, stopPrice=stop_price, orderId=1)


def test_trailing_sl_event_tightens_buy_stop(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"GOLD": 1})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    st = _in_trade_state(
        instrument="GOLD", direction="buy", entry_price=4390.0, stop_price=4314.0, horizon="MAKRO"
    )
    active_states.append(st)
    ex.on_trailing_sl_changed(_trail_event(42, 4350.0))
    assert st.stop_price == 4350.0


def test_trailing_sl_event_tightens_sell_stop(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"OIL WTI": 1})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    st = _in_trade_state(
        instrument="OIL WTI", direction="sell", entry_price=95.36, stop_price=98.14, horizon="MAKRO"
    )
    active_states.append(st)
    ex.on_trailing_sl_changed(_trail_event(42, 96.50))
    assert st.stop_price == 96.50


def test_trailing_sl_event_never_loosens_stop(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Et forsinket event med løsere SL skal ikke overskrive BE/trail
    boten selv har satt."""
    client = _make_client_stub(symbol_map={"GOLD": 1})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    st = _in_trade_state(direction="buy", entry_price=4390.0, stop_price=4380.0)
    active_states.append(st)
    ex.on_trailing_sl_changed(_trail_event(42, 4350.0))
    assert st.stop_price == 4380.0


def test_trailing_sl_event_unknown_position_or_zero_ignored(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(symbol_map={"GOLD": 1})
    _, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    st = _in_trade_state(direction="buy", entry_price=4390.0, stop_price=4314.0)
    active_states.append(st)
    ex.on_trailing_sl_changed(_trail_event(999, 4350.0))  # ukjent posisjon
    ex.on_trailing_sl_changed(_trail_event(42, 0.0))  # tom SL
    assert st.stop_price == 4314.0


# ─────────────────────────────────────────────────────────────
# Lost-close: estimat erstattes med ekte deal fra cTrader
# ─────────────────────────────────────────────────────────────


def _close_deal(
    deal_id: int,
    *,
    gross_cents: int,
    price: float,
    ts_ms: int,
    swap_cents: int = 0,
    commission_cents: int = 0,
) -> MagicMock:
    deal = MagicMock()
    deal.HasField.side_effect = lambda name: name == "closePositionDetail"
    deal.dealId = deal_id
    deal.executionPrice = price
    deal.executionTimestamp = ts_ms
    deal.moneyDigits = 2
    deal.closePositionDetail.moneyDigits = 2
    deal.closePositionDetail.grossProfit = gross_cents
    deal.closePositionDetail.swap = swap_cents
    deal.closePositionDetail.commission = commission_cents
    return deal


def _open_deal(deal_id: int) -> MagicMock:
    deal = MagicMock()
    deal.HasField.return_value = False
    deal.dealId = deal_id
    return deal


def _prune_phantom(
    *,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    last_bid: float,
    opened: str = "2026-04-23 10:00 timezone.utc",
) -> tuple[MagicMock, EntryEngine, ExitEngine, TradeState]:
    """Sett opp en IN_TRADE-state uten broker-posisjon og kjør reconcile.
    Klokka i `bot.exit` er frosset til 2026-04-23 12:00 UTC."""
    config.sizing.account_currency = "USD"
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: last_bid},
        symbol_price_digits={1: 5},
        symbol_info={1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}},
    )
    entry, ex = _make_engines(
        client=client, safety=safety, config=config, active_states=active_states, tmp_path=tmp_path
    )
    phantom = _in_trade_state(position_id=42, full_volume=100_000)
    phantom.signal_id = "eur-phantom"
    active_states.append(phantom)
    log_entry = _open_entry("eur-phantom", 42)
    log_entry["timestamp"] = opened
    _write_open_log(tmp_path / "signal_log.json", log_entry)
    res = MagicMock()
    res.position = []
    ex.on_reconcile(res)
    return client, entry, ex, phantom


def _logged(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "signal_log.json").read_text())["entries"][0]


def test_lost_close_estimate_replaced_by_real_trailing_stop_deal(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Gitt at prisen ved oppvåkning er 1.0900 (estimat +10), men
    cTrader stengte på trail-SL 1.0810 (+3,50 netto etter swap), skal
    loggen vise ekte PnL, fill, lukketid og årsak — ikke estimatet."""
    client, entry, _ex, _ = _prune_phantom(
        safety=safety, config=config, active_states=active_states, tmp_path=tmp_path, last_bid=1.09
    )
    before = _logged(tmp_path)
    assert before["exit_reason"] == "lost-close"
    assert before["pnl"]["pnl_usd"] == pytest.approx(10.0)

    pos_id, from_ms, to_ms, on_result = client.request_position_deals.call_args.args
    assert pos_id == 42
    assert to_ms == int(datetime(2026, 4, 23, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
    assert from_ms < int(datetime(2026, 4, 23, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)

    closed = datetime(2026, 4, 23, 3, 17, tzinfo=timezone.utc)
    on_result(
        42,
        [
            _open_deal(1),
            _close_deal(
                2,
                gross_cents=500,
                swap_cents=-150,
                price=1.0810,
                ts_ms=int(closed.timestamp() * 1000),
            ),
        ],
    )
    after = _logged(tmp_path)
    assert after["exit_reason"] == "TRAIL"
    assert after["result"] == "win"
    assert after["closed_at"] == "2026-04-23 03:17 timezone.utc"
    assert after["pnl"]["pnl_usd"] == pytest.approx(3.5)
    assert after["pnl"]["pnl_real"] is True
    assert after["pnl"]["lost_close_est"] == pytest.approx(10.0)
    assert after["pnl"]["close_price"] == pytest.approx(1.0810)
    assert after["pnl"]["swap"] == pytest.approx(-1.5)
    assert safety.daily_loss == 0.0
    assert "eur-phantom" not in entry._lost_signal_ids


def test_lost_close_estimated_win_but_real_loss_registers_cooldown_and_daily_loss(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Estimatet sier vinn (pris nå over entry), men posisjonen ble stoppet
    ut på SL mens boten sov. Da skal tapet inn i daglig tap og nivået i
    loss-cooldown — sikkerhetsnettene skal følge fasiten.

    Dealen er fra samme UTC-dato som klokka i testen (2026-04-23): daglig
    tap telles på dagen megleren lukket. Et tap fra en tidligere dato
    dekkes av test_exit_orphans.py."""
    client, entry, _ex, _ = _prune_phantom(
        safety=safety, config=config, active_states=active_states, tmp_path=tmp_path, last_bid=1.09
    )
    assert safety.daily_loss == 0.0
    assert "eur-phantom" not in entry._lost_signal_ids
    on_result = client.request_position_deals.call_args.args[3]
    closed_today_ms = int(datetime(2026, 4, 23, 3, 30, tzinfo=timezone.utc).timestamp() * 1000)
    on_result(42, [_close_deal(2, gross_cents=-20_000, price=1.0780, ts_ms=closed_today_ms)])
    after = _logged(tmp_path)
    assert after["result"] == "loss"
    assert after["exit_reason"] == "SL"
    assert after["pnl"]["pnl_usd"] == pytest.approx(-200.0)
    assert safety.daily_loss == pytest.approx(200.0)
    assert "eur-phantom" in entry._lost_signal_ids


def test_lost_close_keeps_estimate_when_deal_lookup_fails(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Uten svar fra cTrader (deals=None) skal estimatet stå urørt."""
    client, _entry, _ex, _ = _prune_phantom(
        safety=safety, config=config, active_states=active_states, tmp_path=tmp_path, last_bid=1.07
    )
    before = _logged(tmp_path)
    client.request_position_deals.call_args.args[3](42, None)
    assert _logged(tmp_path) == before
    assert before["exit_reason"] == "lost-close"


def test_lost_close_walks_back_in_windows_and_sums_partial_closes(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Posisjon åpnet for 13 dager siden: cTrader gir maks én uke per
    oppslag, så boten må spørre vindu for vindu bakover til åpningen og
    summere alle closing-deals (T1-partial + siste lukking). Samme deal
    i to vinduer telles én gang."""
    client, _entry, _ex, _ = _prune_phantom(
        safety=safety,
        config=config,
        active_states=active_states,
        tmp_path=tmp_path,
        last_bid=1.09,
        opened="2026-04-10 10:00 timezone.utc",
    )
    final = _close_deal(5, gross_cents=30_000, price=1.0810, ts_ms=1_776_900_000_000)
    partial = _close_deal(3, gross_cents=25_000, price=1.0850, ts_ms=1_776_000_000_000)

    calls = client.request_position_deals.call_args_list
    assert len(calls) == 1
    first_from = calls[0].args[1]
    calls[0].args[3](42, [final])
    assert _logged(tmp_path)["exit_reason"] == "lost-close"  # ikke ferdig ennå

    assert len(calls) == 2
    assert calls[1].args[2] == first_from  # neste vindu slutter der forrige startet
    calls[1].args[3](42, [final, partial])

    assert len(calls) == 3  # 13 dager = tre vinduer à 6 dager
    opened_ms = int(datetime(2026, 4, 10, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
    assert calls[2].args[1] < opened_ms
    calls[2].args[3](42, [_open_deal(1)])

    assert len(calls) == 3
    after = _logged(tmp_path)
    assert after["pnl"]["pnl_usd"] == pytest.approx(550.0)
    assert after["pnl"]["close_price"] == pytest.approx(1.0810)
    assert after["exit_reason"] == "TRAIL"


def test_lost_close_patch_is_idempotent(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Et duplikat-svar skal ikke endre en entry som alt har ekte tall."""
    client, _entry, _ex, _ = _prune_phantom(
        safety=safety, config=config, active_states=active_states, tmp_path=tmp_path, last_bid=1.07
    )
    on_result = client.request_position_deals.call_args.args[3]
    on_result(42, [_close_deal(2, gross_cents=-20_000, price=1.0780, ts_ms=1_776_900_000_000)])
    first = _logged(tmp_path)
    loss_after_first = safety.daily_loss
    on_result(42, [_close_deal(9, gross_cents=-99_900, price=1.0700, ts_ms=1_776_900_000_000)])
    assert _logged(tmp_path) == first
    assert safety.daily_loss == loss_after_first
