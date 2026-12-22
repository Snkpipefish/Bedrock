"""Tester for bot.entry — candle-handling, filters, confirmation, bug-fix.

**Kritisk test**: `test_agri_signal_not_overridden` bekrefter at Fase 8s
hovedbug-fix er på plass — agri-signaler med pre-kalkulert SL/T1/T2/
entry_zone passerer uendret gjennom bot-pipelinen.

Dekker også:
- EntryEngine initial state
- on_symbols_ready populerer candle-buffere
- Indikator-oppdateringer (EMA9, ATR14, ATR14-5m)
- _passes_filters: USDA blackout, spread cold-start, spread-grense, R:R
- _check_confirmation: body, wick, EMA-gradient, strict_score ved USD-konflikt
- TTL-gate
- Daily-loss-gate
- Duplikat-blokk (allerede åpen trade for samme instrument+retning)
"""

from __future__ import annotations

import json
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.entry import DEFAULT_CONFIRMATION_STATS_PATH, EntryEngine, LostLevel
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, CandleBuffer, TradePhase, TradeState

# ─────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────


def _make_client_stub(
    *,
    symbol_map: dict[str, int],
    last_bid: dict[int, float] | None = None,
    last_ask: dict[int, float] | None = None,
    spread_history: dict[int, deque] | None = None,
    symbol_digits: dict[int, int] | None = None,
    account_balance: float = 100_000.0,
) -> MagicMock:
    """Lett stub for CtraderClient — eksponerer kun det EntryEngine leser."""
    stub = MagicMock()
    stub.symbol_map = symbol_map
    stub.last_bid = last_bid or {}
    stub.last_ask = last_ask or {}
    stub.spread_history = spread_history or {}
    stub.symbol_digits = symbol_digits or dict.fromkeys(symbol_map.values(), 5)
    stub.symbol_price_digits = {}
    stub.symbol_pip = {}
    stub.symbol_info = {}
    stub.price_feed_sids = {}
    stub.account_balance = account_balance
    return stub


@pytest.fixture
def safety(tmp_path: Path) -> SafetyMonitor:
    return SafetyMonitor(state_path=tmp_path / "daily.json")


@pytest.fixture
def config() -> ReloadableConfig:
    cfg = BotConfig().reloadable
    # Tester er broker-agnostiske: USD-konto → quote→konto-kurs = 1.0
    # uten USDNOK-feed i stubben.
    cfg.sizing.account_currency = "USD"
    # Faste risk-tiers: volum-regnestykkene i testene bruker 1 % som full
    # risiko, uavhengig av defaultene (halvert 2026-12-22).
    cfg.risk_pct.full, cfg.risk_pct.half, cfg.risk_pct.quarter = 1.0, 0.5, 0.25
    return cfg


@pytest.fixture
def active_states() -> list[TradeState]:
    return []


def _make_engine(
    client_stub: MagicMock,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    *,
    stats_path: Path,
    execute_trade: MagicMock | None = None,
    manage_positions: MagicMock | None = None,
    trade_log_path: Path | None = None,
) -> EntryEngine:
    return EntryEngine(
        client=client_stub,
        safety=safety,
        config=config,
        active_states=active_states,
        execute_trade=execute_trade or MagicMock(),
        manage_open_positions=manage_positions or MagicMock(),
        stats_path=stats_path,
        # Default tmp-fil for testing — unngår å lese live signal_log
        trade_log_path=trade_log_path or stats_path.parent / "signal_log.json",
    )


# ─────────────────────────────────────────────────────────────
# Initial state
# ─────────────────────────────────────────────────────────────


def test_engine_initial_state(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    assert engine.signal_data is None
    assert engine.candle_buffers == {}
    assert engine.ema9 == {}


def test_default_stats_path_in_bedrock() -> None:
    assert "bedrock" in str(DEFAULT_CONFIRMATION_STATS_PATH)
    assert "scalp_edge" not in str(DEFAULT_CONFIRMATION_STATS_PATH)


def test_on_symbols_ready_creates_buffers(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1, "GOLD": 2})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    assert 1 in engine.candle_buffers
    assert 2 in engine.candle_buffers
    assert 1 in engine.m5_candle_buffers
    assert 1 in engine.h1_candle_buffers
    assert engine.ema9[1] == []


# ─────────────────────────────────────────────────────────────
# KRITISK BUG-FIX: agri-signal passerer uendret
# ─────────────────────────────────────────────────────────────


def test_agri_signal_not_overridden(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """Fase 8 kritisk bug-fix: agri-signaler skal IKKE få
    SL/T1/entry_zone overstyrt av bot. Gammel bot kjørte
    `_recalibrate_agri_levels(sig, ...)` som overskrev disse med
    1.5/2.5/3.5×live_atr uansett setup-generator-nivå. Denne porten
    fjerner kall-stedet — signalet skal sendes uendret til
    `_process_watchlist_signal`.

    Test-teknikk: Kjør `_on_candle_closed` med et agri-signal hvor
    SL/T1 er satt til "mistenkelige" verdier som gammel bots ATR-
    override VILLE ha endret (f.eks. t1 = 5×ATR unna entry). Verifiser
    at `TradeState` som ender opp i active_states har EXAKT signal-
    verdiene.
    """
    symbol_map = {"Corn": 10}
    client = _make_client_stub(
        symbol_map=symbol_map,
        last_bid={10: 4.50},
        last_ask={10: 4.52},
        # Fylt spread_history slik at cold-start-vern ikke blokkerer
        spread_history={10: deque([0.001] * 15, maxlen=20)},
        account_balance=100_000.0,
    )
    execute = MagicMock()
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        execute_trade=execute,
    )
    engine.on_symbols_ready(client)

    # Signal-data: Corn BUY, entry ved 4.51, SL = 4.40 (IKKE 1.5×ATR unna!),
    # T1 = 4.90 (langt unna — reelt nivå). Entry-zone dekker 4.51.
    signal = {
        "id": "corn-buy-1",
        "source": "agri_fundamental",
        "instrument": "Corn",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 4.51,
        "stop": 4.40,  # distinktiv verdi — skal ikke bli overskrevet
        "t1": 4.90,  # distinktiv verdi — skal ikke bli overskrevet
        "t2_informational": 5.10,
        "entry_zone": [4.50, 4.53],
        "horizon": "SWING",
        "horizon_config": {},
    }
    engine.signal_data = {
        "signals": [signal],
        "global_state": {},
        "rules": {},
    }

    # Lag en lukket candle som trigger evaluation
    candle = Candle(
        open=4.51,
        high=4.52,
        low=4.50,
        close=4.515,
        volume=100,
        timestamp=datetime.now(timezone.utc),
    )
    engine._on_candle_closed(10, candle)

    # Verifiser: TradeState ble opprettet med signalets EXAKTE SL/T1
    assert len(active_states) == 1
    state = active_states[0]
    assert state.signal_id == "corn-buy-1"
    assert state.direction == "buy"
    assert state.instrument == "Corn"
    # KRITISK: stop og t1 er uendret fra signal
    assert state.stop_price == 4.40
    assert state.t1_price == 4.90


def test_technical_signal_also_unchanged(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """Regresjonstest: ikke-agri-signaler var aldri påvirket av bugen,
    men vi verifiserer samme garanti nå."""
    symbol_map = {"EURUSD": 1}
    client = _make_client_stub(
        symbol_map=symbol_map,
        last_bid={1: 1.0800},
        last_ask={1: 1.0802},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)

    signal = {
        "id": "eur-buy",
        "source": "technical",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0801,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.0800, 1.0803],
        "horizon": "SCALP",
        "horizon_config": {},
    }
    engine.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=1.0801,
            high=1.0802,
            low=1.0800,
            close=1.0801,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert len(active_states) == 1
    assert active_states[0].stop_price == 1.0750
    assert active_states[0].t1_price == 1.0900


# ─────────────────────────────────────────────────────────────
# Daily-loss-gate
# ─────────────────────────────────────────────────────────────


def test_daily_loss_gate_blocks_new_entry(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    # Balance 100000, 2%-limit = 2000. Legg på 2100 tap
    safety.add_loss(2100.0)
    symbol_map = {"EURUSD": 1}
    client = _make_client_stub(
        symbol_map=symbol_map,
        last_bid={1: 1.08},
        last_ask={1: 1.081},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
        account_balance=100_000.0,
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    signal = {
        "id": "blocked",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0805,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.08, 1.081],
        "horizon": "SCALP",
    }
    engine.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=1.08,
            high=1.081,
            low=1.08,
            close=1.081,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    # Daily-loss-gate stopper trade før state opprettes
    assert len(active_states) == 0


# ─────────────────────────────────────────────────────────────
# TTL-gate
# ─────────────────────────────────────────────────────────────


def test_ttl_blocks_stale_scalp(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    # SCALP TTL = 75 min. Batch generert 2 t tilbake skal droppes — uansett
    # hva per-signal created_at sier (den er first_seen og nullstilles ved
    # hver filskriving; ignoreres nå).
    symbol_map = {"EURUSD": 1}
    client = _make_client_stub(
        symbol_map=symbol_map,
        last_bid={1: 1.08},
        last_ask={1: 1.081},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    old_batch = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    fresh_created = datetime.now(timezone.utc).isoformat()
    signal = {
        "id": "stale-scalp",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0805,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.08, 1.081],
        "horizon": "SCALP",
        "created_at": fresh_created,  # ferskt — skal IKKE redde signalet
    }
    engine.signal_data = {
        "signals": [signal],
        "global_state": {},
        "rules": {},
        "signals_generated_at": old_batch,
    }
    engine._on_candle_closed(
        1,
        Candle(
            open=1.08,
            high=1.081,
            low=1.08,
            close=1.081,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert len(active_states) == 0


def test_ttl_allows_fresh_swing(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    # SWING TTL = 4t. Batch 30 min gammel er OK — selv om per-signal
    # created_at er 3 dager gammel (stabilt setup skal fortsatt handles).
    symbol_map = {"EURUSD": 1}
    client = _make_client_stub(
        symbol_map=symbol_map,
        last_bid={1: 1.08},
        last_ask={1: 1.081},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    batch_ts = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    old_created = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    signal = {
        "id": "fresh-swing",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0805,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.08, 1.081],
        "horizon": "SWING",
        "created_at": old_created,
    }
    engine.signal_data = {
        "signals": [signal],
        "global_state": {},
        "rules": {},
        "signals_generated_at": batch_ts,
    }
    engine._on_candle_closed(
        1,
        Candle(
            open=1.08,
            high=1.081,
            low=1.08,
            close=1.081,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert len(active_states) == 1


# ─────────────────────────────────────────────────────────────
# Duplikat-blokk
# ─────────────────────────────────────────────────────────────


def test_duplicate_instrument_direction_horizon_blocked(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """Samme (instrument, direction, horizon) blokkeres."""
    # Preload: allerede en åpen EURUSD-buy-state på SCALP
    active_states.append(
        TradeState(
            signal_id="existing",
            instrument="EURUSD",
            symbol_id=1,
            direction="buy",
            horizon="SCALP",
            phase=TradePhase.IN_TRADE,
        )
    )
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.08},
        last_ask={1: 1.081},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    signal = {
        "id": "new-eur-buy",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0805,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.08, 1.081],
        "horizon": "SCALP",
    }
    engine.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=1.08,
            high=1.081,
            low=1.08,
            close=1.081,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    # Fortsatt kun 1 state (den gamle) — ny ble blokkert
    assert len(active_states) == 1
    assert active_states[0].signal_id == "existing"


def test_sweep_stale_limit_cancels_disappeared_signal(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """LIMIT-state hvor signal_id ikke finnes i ferske signaler skal
    kanselleres + fjernes. Forhindrer gårsdagens MAKRO-LIMIT i å bli
    liggende på cTrader til 24t-expiry når underliggende setup_id endres."""
    # Preload: AWAITING_CONFIRMATION-state med real orderId (= LIMIT akseptert)
    state = _make_state(
        signal_id="gold-makro-buy-yesterday",
        instrument="GOLD",
        direction="buy",
    )
    state.order_id = 12345  # real orderId mottatt via ORDER_ACCEPTED
    state.horizon = "MAKRO"
    active_states.append(state)
    client = _make_client_stub(symbol_map={"GOLD": 2})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    # Ferske signaler inneholder IKKE gold-makro-buy-yesterday
    engine.on_signals({"signals": [{"id": "different-sig", "instrument": "EURUSD"}], "rules": {}})
    # State skal være fjernet og cancel_order kalt
    assert state not in active_states
    client.cancel_order.assert_called_once_with(order_id=12345)


def test_sweep_stale_limit_keeps_state_when_signal_still_present(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """Hvis signal_id fortsatt finnes i ferske signaler, skal state beholdes
    og cancel_order ikke kalles. Hysterese-stabilitet er normaltilstanden."""
    state = _make_state(signal_id="stable-sig", instrument="EURUSD", direction="buy")
    state.order_id = 99
    active_states.append(state)
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_signals({"signals": [{"id": "stable-sig", "instrument": "EURUSD"}], "rules": {}})
    assert state in active_states
    client.cancel_order.assert_not_called()


def test_sweep_stale_limit_skips_in_trade_states(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """IN_TRADE-states (= LIMIT er fylt, posisjon åpen) skal ALDRI bli
    cancellert av sweep — det er en aktiv trade som styres av ExitEngine."""
    state = _make_state(
        signal_id="filled-sig", instrument="EURUSD", direction="buy", phase=TradePhase.IN_TRADE
    )
    state.order_id = 50
    active_states.append(state)
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    # Non-empty fresh-list som ikke inneholder filled-sig → sweep ville
    # ellers cancellert. IN_TRADE-state skal beholdes uansett.
    engine.on_signals({"signals": [{"id": "other-sig"}], "rules": {}})
    assert state in active_states
    client.cancel_order.assert_not_called()


def test_sweep_stale_limit_skips_states_without_real_order_id(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """States med order_id <= 0 har ikke fått real orderId fra
    ORDER_ACCEPTED ennå — vi kan ikke kanselle uten orderId. La staten
    være; ORDER_REJECTED-event vil rydde hvis LIMIT ble avvist."""
    state = _make_state(signal_id="pending-sig", instrument="EURUSD", direction="buy")
    state.order_id = -1  # placeholder, ORDER_ACCEPTED ikke mottatt ennå
    active_states.append(state)
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_signals({"signals": [{"id": "other-sig"}], "rules": {}})
    assert state in active_states
    client.cancel_order.assert_not_called()


def test_sweep_skipped_when_fresh_signals_empty(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """Tom fresh-list = bot har midlertidig ikke fått signaler (poll-feil
    eller server-restart). IKKE cancell wholesale — vent til signaler
    kommer tilbake. Forhindrer mass-cancel ved transient connectivity-
    problemer."""
    state = _make_state(signal_id="any-sig", instrument="EURUSD", direction="buy")
    state.order_id = 88
    active_states.append(state)
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_signals({"signals": [], "rules": {}})
    assert state in active_states
    client.cancel_order.assert_not_called()


def test_sweep_handles_cancel_order_exception(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """Hvis cancel_order kaster (f.eks. orderId allerede borte på server),
    skal state likevel fjernes. Server-side LIMIT vil utløpe på sin
    expiration uansett."""
    state = _make_state(signal_id="orphan-sig", instrument="EURUSD", direction="buy")
    state.order_id = 77
    active_states.append(state)
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    client.cancel_order.side_effect = RuntimeError("orderId not found")
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    # Non-empty fresh-list (bare ikke orphan-sig) → sweep kjøres
    engine.on_signals({"signals": [{"id": "other-sig"}], "rules": {}})
    assert state not in active_states  # fjernet selv om cancel feilet


@pytest.mark.parametrize("max_same, expected_states", [(1, 1), (2, 2)])
def test_different_horizon_same_instrument_direction_gated_by_config(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
    max_same: int,
    expected_states: int,
) -> None:
    """Åpen SCALP-buy + ny SWING-buy på samme instrument styres av
    `entry_guard.max_same_direction_per_instrument`.

    Default 1: samme retning på annen horisont er samme tese med dobbel
    risiko (SILVER SWING+MAKRO 2026-09-04, begge stoppet 14:30:01).
    Med 2 ko-eksisterer de som før (uavhengige slots).
    """
    config.entry_guard.max_same_direction_per_instrument = max_same
    active_states.append(
        TradeState(
            signal_id="existing-scalp",
            instrument="EURUSD",
            symbol_id=1,
            direction="buy",
            horizon="SCALP",
            phase=TradePhase.IN_TRADE,
        )
    )
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.08},
        last_ask={1: 1.081},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    signal = {
        "id": "new-eur-buy-swing",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0805,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.08, 1.081],
        "horizon": "SWING",
    }
    engine.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=1.08,
            high=1.081,
            low=1.08,
            close=1.081,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert len(active_states) == expected_states
    horizons_active = {s.horizon for s in active_states}
    assert horizons_active == ({"SCALP", "SWING"} if expected_states == 2 else {"SCALP"})


# ─────────────────────────────────────────────────────────────
# _passes_filters
# ─────────────────────────────────────────────────────────────


def test_filter_spread_cold_start(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    # Kun 5 samples (< min_samples=10) → spread-filter returnerer False
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.08},
        last_ask={1: 1.081},
        spread_history={1: deque([0.00002] * 5, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.signal_data = {"global_state": {}, "rules": {}}
    sig = {
        "id": "x",
        "instrument": "EURUSD",
        "direction": "buy",
        "alert_level": 1.08,
        "stop": 1.07,
        "t1": 1.09,
        "entry_zone": [1.08, 1.081],
        "horizon": "SCALP",
    }
    assert engine._passes_filters(sig, 1) is False


def test_filter_spread_wide_blocked(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0800},
        last_ask={1: 1.0900},  # 0.01 bred spread
        spread_history={1: deque([0.00002] * 15, maxlen=20)},  # normal 0.00002
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.signal_data = {"global_state": {}, "rules": {"stop_multiplier": 3.0}}
    sig = {
        "id": "x",
        "instrument": "EURUSD",
        "direction": "buy",
        "alert_level": 1.0801,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.08, 1.081],
        "horizon": "SCALP",
    }
    assert engine._passes_filters(sig, 1) is False


def test_filter_rr_below_min(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    # SWING min R:R = 1.3. Signal med R:R = 0.5 blokkeres
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.08},
        last_ask={1: 1.081},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.signal_data = {"global_state": {}, "rules": {}}
    sig = {
        "id": "low-rr",
        "instrument": "EURUSD",
        "direction": "buy",
        "alert_level": 1.08,
        "stop": 1.07,
        "t1": 1.085,  # reward=0.005 risk=0.01 → 0.5
        "entry_zone": [1.08, 1.081],
        "horizon": "SWING",
    }
    assert engine._passes_filters(sig, 1) is False


def test_filter_rr_above_min_passes(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.08},
        last_ask={1: 1.0801},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.signal_data = {"global_state": {}, "rules": {}}
    sig = {
        "id": "good-rr",
        "instrument": "EURUSD",
        "direction": "buy",
        "alert_level": 1.08,
        "stop": 1.07,
        "t1": 1.115,  # reward=0.035 risk=0.01 → 3.5:1 (over SWING-floor 2.5)
        "entry_zone": [1.08, 1.081],
        "horizon": "SWING",
    }
    assert engine._passes_filters(sig, 1) is True


def test_filter_usda_blackout_blocks_agri(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(
        symbol_map={"Corn": 10},
        last_bid={10: 4.5},
        last_ask={10: 4.52},
        spread_history={10: deque([0.001] * 15, maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.signal_data = {
        "global_state": {"usda_blackout": {"Corn": {"report": "WASDE", "hours_away": 2}}},
        "rules": {},
    }
    sig = {
        "id": "x",
        "instrument": "Corn",
        "direction": "buy",
        "alert_level": 4.51,
        "stop": 4.4,
        "t1": 4.9,
        "entry_zone": [4.5, 4.52],
        "horizon": "SWING",
    }
    assert engine._passes_filters(sig, 10) is False


# ─────────────────────────────────────────────────────────────
# _check_confirmation
# ─────────────────────────────────────────────────────────────


def test_confirmation_body_threshold(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    # Sett opp indikatorer manuelt
    engine.ema9[1] = [1.0800, 1.0805]  # stigende
    engine.atr14[1] = [0.001]
    engine.atr14_5m[1] = 0.001  # 30% × 0.001 = 0.0003

    sig = {
        "id": "x",
        "instrument": "EURUSD",
        "direction": "buy",
        "entry_zone": [1.08, 1.081],
    }
    # Body = 0.0005 > 0.0003 (ok), wick-rejection ok, EMA-gradient ok
    candle = Candle(
        open=1.0802,
        high=1.0807,
        low=1.0800,
        close=1.0807,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    assert engine._check_confirmation(sig, 1, candle, min_score=2) is True


def test_confirmation_small_body_fails_strict(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """Body under terskel → score maks 2 → feiler ved strict min_score=3."""
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.ema9[1] = [1.0800, 1.0805]
    engine.atr14[1] = [0.001]
    engine.atr14_5m[1] = 0.010  # 30% × 0.010 = 0.003 → body må være større

    sig = {
        "id": "x",
        "instrument": "EURUSD",
        "direction": "buy",
        "entry_zone": [1.08, 1.081],
    }
    # Body = 0.0001 < 0.003 (fails body_ok). Wick + EMA ok. Score = 2.
    candle = Candle(
        open=1.0800,
        high=1.0802,
        low=1.0799,
        close=1.0801,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    # min_score=2 → passerer (score=2)
    assert engine._check_confirmation(sig, 1, candle, min_score=2) is True
    # strict_score=3 via "B"-karakter ville krevd alle tre. Vi tester
    # direkte at min_score=3 feiler.
    assert engine._check_confirmation(sig, 1, candle, min_score=3) is False


def test_confirmation_no_ema_returns_false(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    # Ingen EMA9-data
    sig = {
        "id": "x",
        "instrument": "EURUSD",
        "direction": "buy",
        "entry_zone": [1.08, 1.081],
    }
    candle = Candle(
        open=1.08,
        high=1.081,
        low=1.08,
        close=1.081,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    assert engine._check_confirmation(sig, 1, candle) is False


def test_confirmation_stats_persist_every_20(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    stats_path = tmp_path / "confirm_stats.json"
    engine = _make_engine(client, safety, config, active_states, stats_path=stats_path)
    engine.ema9[1] = [1.0800, 1.0805]
    engine.atr14[1] = [0.001]
    engine.atr14_5m[1] = 0.001

    sig = {"id": "x", "instrument": "EURUSD", "direction": "buy", "entry_zone": [1.08, 1.081]}
    candle = Candle(
        open=1.0802,
        high=1.0807,
        low=1.08,
        close=1.0807,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )

    for _ in range(20):
        engine._check_confirmation(sig, 1, candle, min_score=2)

    assert stats_path.exists()
    import json

    data = json.loads(stats_path.read_text())
    assert data["total"] == 20


# ─────────────────────────────────────────────────────────────
# Indikatorer
# ─────────────────────────────────────────────────────────────


def test_update_indicators_needs_14_candles_for_atr(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    # Legg inn 10 candles (under ATR-tak)
    buf = engine.candle_buffers[1]
    for i in range(10):
        buf.candles.append(
            Candle(
                open=1.0 + i * 0.001,
                high=1.001 + i * 0.001,
                low=1.0 + i * 0.001,
                close=1.0 + i * 0.001,
                volume=1,
                timestamp=datetime.now(timezone.utc),
            )
        )
    engine._update_indicators(1)
    assert len(engine.ema9[1]) == 10  # EMA trenger kun 2
    assert engine.atr14[1] == []  # ATR trenger 14


def test_update_indicators_ema_and_atr_computed(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    buf = engine.candle_buffers[1]
    for i in range(20):
        buf.candles.append(
            Candle(
                open=1.0 + i * 0.001,
                high=1.002 + i * 0.001,
                low=0.999 + i * 0.001,
                close=1.001 + i * 0.001,
                volume=1,
                timestamp=datetime.now(timezone.utc),
            )
        )
    engine._update_indicators(1)
    assert len(engine.ema9[1]) == 20
    assert len(engine.atr14[1]) > 0


def test_get_ema9_returns_none_if_not_ready(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_symbols_ready(client)
    assert engine.get_ema9(1, offset=0) is None
    # En verdi — offset=1 returnerer None
    engine.ema9[1] = [1.0]
    assert engine.get_ema9(1, offset=0) == 1.0
    assert engine.get_ema9(1, offset=1) is None


def test_get_normal_spread(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        spread_history={1: deque([0.001, 0.002, 0.003], maxlen=20)},
    )
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    assert engine.get_normal_spread(1) == pytest.approx(0.002)
    assert engine.get_normal_spread(999) == 0.0  # ukjent sid


# ─────────────────────────────────────────────────────────────
# on_signals / execute_trade-callback
# ─────────────────────────────────────────────────────────────


def test_on_signals_stores_data(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={})
    engine = _make_engine(client, safety, config, active_states, stats_path=tmp_path / "s.json")
    engine.on_signals({"signals": [], "generated": "x"})
    assert engine.signal_data == {"signals": [], "generated": "x"}


def test_execute_trade_callback_called_on_confirm(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    """Full-flyt-test: watchlist → in_zone → confirm → execute_trade-
    callback blir kalt én gang med (sig, state, candle)."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0800},
        last_ask={1: 1.0801},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    execute = MagicMock()
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        execute_trade=execute,
    )
    engine.on_symbols_ready(client)
    # Fyll indikatorer for confirm-test
    engine.ema9[1] = [1.0800, 1.0805]
    engine.atr14[1] = [0.001]
    engine.atr14_5m[1] = 0.001

    signal = {
        "id": "full",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0801,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.08, 1.081],
        "horizon": "SCALP",
        "horizon_config": {},
    }
    engine.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}

    candle = Candle(
        open=1.0802,
        high=1.0807,
        low=1.0800,
        close=1.0807,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._on_candle_closed(1, candle)
    execute.assert_called_once()
    # args: sig, state, candle
    call_sig, call_state, call_candle = execute.call_args.args
    assert call_sig["id"] == "full"
    assert call_state.signal_id == "full"
    assert call_candle is candle


def test_manage_open_positions_called_even_without_signals(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    manage = MagicMock()
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        manage_positions=manage,
    )
    engine.on_symbols_ready(client)
    # signal_data = None
    candle = Candle(
        open=1.08,
        high=1.081,
        low=1.08,
        close=1.081,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._on_candle_closed(1, candle)
    manage.assert_called_once_with(1, candle)


def test_server_frozen_still_manages_positions(
    safety: SafetyMonitor, config: ReloadableConfig, active_states: list, tmp_path: Path
) -> None:
    safety.server_frozen = True
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    manage = MagicMock()
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        manage_positions=manage,
    )
    engine.on_symbols_ready(client)
    engine.signal_data = {"signals": [], "global_state": {}, "rules": {}}
    candle = Candle(
        open=1.08,
        high=1.081,
        low=1.08,
        close=1.081,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._on_candle_closed(1, candle)
    manage.assert_called_once()


# ─────────────────────────────────────────────────────────────
# _execute_trade_impl — ordre-sending, gates, sizing
# ─────────────────────────────────────────────────────────────


def _make_state(
    *,
    signal_id: str = "sig-1",
    symbol_id: int = 1,
    instrument: str = "EURUSD",
    direction: str = "buy",
    stop: float = 1.0780,
    t1: float = 1.0850,
    phase: TradePhase = TradePhase.AWAITING_CONFIRMATION,
) -> TradeState:
    return TradeState(
        signal_id=signal_id,
        symbol_id=symbol_id,
        instrument=instrument,
        direction=direction,
        stop_price=stop,
        t1_price=t1,
        phase=phase,
    )


def _make_signal(
    *,
    sig_id: str = "sig-1",
    instrument: str = "EURUSD",
    direction: str = "buy",
    alert: float = 1.0800,
    stop: float = 1.0780,
    # 1.0860 (ikke 1.0850): fill-vakten krever R:R ≥ 2.5 målt fra fill
    # (ask 1.0801) — 1.0850 ga 2.33 og ble korrekt avvist.
    t1: float = 1.0860,
    horizon: str = "SWING",
    base_risk: int = 40,
    grade: str = "A",
) -> dict:
    return {
        "id": sig_id,
        "instrument": instrument,
        "direction": direction,
        "alert_level": alert,
        "stop": stop,
        "t1": t1,
        "horizon": horizon,
        "grade": grade,
        "horizon_config": {"sizing_base_risk_usd": base_risk},
    }


def _exec_engine(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    *,
    tmp_path: Path,
    client: MagicMock,
) -> EntryEngine:
    """Engine uten execute_trade-callback → default = _execute_trade_impl."""
    return EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=tmp_path / "trade_log.json",
    )


def test_execute_trade_sends_market_order(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0799},
        last_ask={1: 1.0801},
        account_balance=100_000.0,
    )
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    client.symbol_price_digits = {1: 5}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state()
    active_states.append(state)
    sig = _make_signal()
    candle = Candle(
        open=1.08,
        high=1.0805,
        low=1.0798,
        close=1.0801,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)

    # MARKET-ordre sendt med forventet parametre
    client.send_new_order.assert_called_once()
    kwargs = client.send_new_order.call_args.kwargs
    assert kwargs["symbol_id"] == 1
    assert kwargs["trade_side"] == "BUY"
    # Risikobasert: 1% × 100k = 1000 USD / (SL 0.0021 × 1000 enh/lot) =
    # 476.19 lot × lotSize 100000 = 47_619_000 (step 1000, rundet ned)
    assert kwargs["volume"] == 47_619_000
    assert kwargs["order_type"] == "MARKET"
    # SL/TP festes atomisk på MARKET-ordren via relative offset (cTrader
    # avviser absolutt SL/TP på MARKET). Posisjonen er beskyttet fra
    # fill-tidspunkt selv om boten kobles fra umiddelbart etter.
    # entry=1.0801 (ask), SL=1.0780 → diff=0.0021 / pip_size 1e-5 = 210
    # entry=1.0801, T1=1.0860 → diff=0.0059 / 1e-5 = 590
    assert kwargs["relative_stop_loss"] == 210
    assert kwargs["relative_take_profit"] == 590
    assert "stop_loss" not in kwargs
    assert "take_profit" not in kwargs
    # SWING-horisont har trail-active fra T1-hit, ikke fra entry →
    # ingen server-trail-flag ved order-send (engasjeres via amend
    # i ExitEngine etter T1).
    assert "trailing_stop_loss" not in kwargs
    # State oppdatert
    assert state.full_volume == 47_619_000
    assert state.entry_price == 1.0801  # ask for buy
    assert state.lots_used == 476.19
    assert state.risk_pct_used == 1.0
    assert state.horizon == "SWING"


def test_execute_trade_market_makro_enables_server_trailing(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """MAKRO har trail-active fra entry; server-side trailing skal
    aktiveres på ordre-send slik at SL ratchet'er videre selv om PC
    slås av rett etter fill."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0799},
        last_ask={1: 1.0801},
        account_balance=100_000.0,
    )
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    client.symbol_price_digits = {1: 5}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state()
    active_states.append(state)
    sig = _make_signal(horizon="MAKRO")
    candle = Candle(
        open=1.08,
        high=1.0805,
        low=1.0798,
        close=1.0801,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)

    kwargs = client.send_new_order.call_args.kwargs
    assert kwargs["order_type"] == "MARKET"
    # MARKET bruker relative offset (cTrader avviser absolutt på MARKET)
    assert kwargs["relative_stop_loss"] == 210  # entry 1.0801 − SL 1.0780 = 0.0021
    assert kwargs["trailing_stop_loss"] is True


def test_execute_trade_market_relative_sl_uses_fixed_100k_scale(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """relative_stop_loss skal bruke konstant 1/100000-skala uansett
    symbol-digits. Regresjons-test: tidligere brukte koden price_digits-
    avhengig pip_size, som ga riktig resultat for 5-digit FX men feil
    for 2/3-digit instrumenter (USDJPY, Gold osv) → cTrader avviste med
    'Relative stop loss has invalid precision' i live demo 2026-05-13.
    """
    # USDJPY-lignende 3-digit symbol: entry 157.854, SL 157.008 → diff
    # 0.846. Riktig relative = 0.846 × 100_000 = 84_600.
    client = _make_client_stub(
        symbol_map={"USDJPY": 7},
        last_bid={7: 157.853},
        last_ask={7: 157.854},
        account_balance=100_000.0,
    )
    client.symbol_info = {7: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    client.symbol_price_digits = {7: 3}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    # t1=160.0 (ikke 159.5): fill-vakten krever R:R ≥ 2.5 fra fill (ask
    # 157.854) — 159.5 ga 1.95 og ble korrekt avvist.
    state = _make_state(
        signal_id="usdjpy-1", symbol_id=7, instrument="USDJPY", stop=157.008, t1=160.000
    )
    active_states.append(state)
    sig = _make_signal(
        sig_id="usdjpy-1",
        instrument="USDJPY",
        alert=157.85,
        stop=157.008,
        t1=160.000,
        base_risk=40,
    )
    candle = Candle(
        open=157.85,
        high=157.86,
        low=157.84,
        close=157.854,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)

    kwargs = client.send_new_order.call_args.kwargs
    assert kwargs["order_type"] == "MARKET"
    # entry=157.854 (ask), SL=157.008 → diff=0.846 × 100_000 = 84_600
    assert kwargs["relative_stop_loss"] == 84_600
    # entry=157.854, T1=160.000 → diff=2.146 × 100_000 = 214_600
    assert kwargs["relative_take_profit"] == 214_600


def test_execute_trade_market_rounds_sl_to_tick_before_relative(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """SL fra signalet kan ha mer presisjon enn symbolets tick. For
    USDJPY (3-digit, tick=0.001) som får SL=157.29406 fra signalet, må
    bot avrunde til 157.294 før relative beregnes — ellers gir det
    51_494 som ikke er tick-multiplum, og cTrader avviser med
    "Relative stop loss has invalid precision" (live demo 2026-05-14
    01:15:01).
    """
    client = _make_client_stub(
        symbol_map={"USDJPY": 7},
        last_bid={7: 157.808},
        last_ask={7: 157.809},
        account_balance=100_000.0,
    )
    client.symbol_info = {7: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    client.symbol_price_digits = {7: 3}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state(
        signal_id="usdjpy-precise",
        symbol_id=7,
        instrument="USDJPY",
        stop=157.29406,  # 5 desimaler — over tick-presisjon
        t1=159.78400,
    )
    active_states.append(state)
    sig = _make_signal(
        sig_id="usdjpy-precise",
        instrument="USDJPY",
        alert=157.81,
        stop=157.29406,
        t1=159.78400,
        base_risk=40,
    )
    candle = Candle(
        open=157.81,
        high=157.82,
        low=157.80,
        close=157.809,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)

    kwargs = client.send_new_order.call_args.kwargs
    # SL avrundet til 157.294 → diff = 157.809 - 157.294 = 0.515
    # 0.515 × 100_000 = 51_500 (multiplum av 100 = tick-aligned for 3-digit)
    assert kwargs["relative_stop_loss"] == 51_500
    assert kwargs["relative_stop_loss"] % 100 == 0
    # T1 = 159.784 (allerede tick-aligned) → diff = 1.975 × 100_000 = 197_500
    assert kwargs["relative_take_profit"] == 197_500
    assert kwargs["relative_take_profit"] % 100 == 0


def test_execute_trade_sends_limit_order_when_rule_set(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    client = _make_client_stub(
        symbol_map={"GOLD": 2},
        last_bid={2: 2050.00},
        last_ask={2: 2050.50},
        account_balance=100_000.0,
    )
    client.symbol_info = {2: {"lot_size": 100, "min_volume": 1, "step_volume": 1}}
    client.symbol_price_digits = {2: 2}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state(signal_id="gold-1", symbol_id=2, instrument="GOLD", stop=2040.0, t1=2070.0)
    active_states.append(state)
    sig = _make_signal(
        sig_id="gold-1", instrument="GOLD", alert=2050.25, stop=2040.0, t1=2070.0, base_risk=40
    )
    engine.signal_data = {
        "signals": [],
        "global_state": {},
        "rules": {"use_limit_orders": True},
    }
    candle = Candle(
        open=2050.0,
        high=2050.5,
        low=2049.9,
        close=2050.3,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)

    kwargs = client.send_new_order.call_args.kwargs
    assert kwargs["order_type"] == "LIMIT"
    assert kwargs["limit_price"] == 2050.25
    assert kwargs["stop_loss"] == 2040.0
    assert kwargs["take_profit"] == 2070.0
    assert "expiration_ms" in kwargs


def test_execute_trade_uses_horizon_config_use_limit_orders_over_rules(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Per-signal `horizon_config.use_limit_orders` overstyrer global rules.

    Adapter setter SCALP=False, SWING/MAKRO=True i HORIZON_DEFAULTS — bot
    skal lese hcfg-flagget først så ulike horisonter får ulike order-typer
    i samme batch.
    """
    client = _make_client_stub(
        symbol_map={"GOLD": 2},
        last_bid={2: 2050.00},
        last_ask={2: 2050.50},
        account_balance=100_000.0,
    )
    client.symbol_info = {2: {"lot_size": 100, "min_volume": 1, "step_volume": 1}}
    client.symbol_price_digits = {2: 2}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    # t1=2080 (ikke 2070): MARKET-fill på ask 2050.5 må gi R:R ≥ 2.5 for
    # å passere fill-vakten (2070 ga 1.86). LIMIT-testen over beholder 2070
    # fordi LIMIT fylles på alert_level og hopper over vakten.
    state = _make_state(signal_id="gold-1", symbol_id=2, instrument="GOLD", stop=2040.0, t1=2080.0)
    active_states.append(state)
    sig = _make_signal(
        sig_id="gold-1", instrument="GOLD", alert=2050.25, stop=2040.0, t1=2080.0, base_risk=40
    )
    # hcfg sier MARKET (False), rules sier LIMIT (True) — hcfg vinner
    sig["horizon_config"]["use_limit_orders"] = False
    engine.signal_data = {
        "signals": [],
        "global_state": {},
        "rules": {"use_limit_orders": True},
    }
    candle = Candle(
        open=2050.0,
        high=2050.5,
        low=2049.9,
        close=2050.3,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)
    kwargs = client.send_new_order.call_args.kwargs
    assert kwargs["order_type"] == "MARKET", "hcfg.use_limit_orders=False skal trumpfe rules=True"


def test_execute_trade_blocks_on_zero_risk(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """entry_price == stop → risk_per_unit=0 → avvis + fjern state."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0800},
        last_ask={1: 1.0800},
    )
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state(stop=1.0800)
    active_states.append(state)
    sig = _make_signal(stop=1.0800)
    candle = Candle(
        open=1.08, high=1.081, low=1.079, close=1.08, volume=1, timestamp=datetime.now(timezone.utc)
    )
    engine._execute_trade_impl(sig, state, candle)
    client.send_new_order.assert_not_called()
    assert state not in active_states


def test_execute_trade_blocks_on_daily_loss(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Daily-loss over grense → ordre ikke sendt, state fjernet."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0799},
        last_ask={1: 1.0801},
        account_balance=100_000.0,
    )
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    safety.add_loss(10_000.0)  # Over pct=2% × 100k = 2000
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state()
    active_states.append(state)
    sig = _make_signal()
    candle = Candle(
        open=1.08, high=1.081, low=1.079, close=1.08, volume=1, timestamp=datetime.now(timezone.utc)
    )
    engine._execute_trade_impl(sig, state, candle)
    client.send_new_order.assert_not_called()
    assert state not in active_states


def test_execute_trade_blocks_oil_geo_warning_with_tight_sl(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Oil + geo-advarsel + SL smalere enn min_sl_pips × 0.01 → blokkert."""
    client = _make_client_stub(
        symbol_map={"OIL BRENT": 3},
        last_bid={3: 85.00},
        last_ask={3: 85.05},
        account_balance=100_000.0,
    )
    client.symbol_info = {3: {"lot_size": 100, "min_volume": 1, "step_volume": 1}}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state(
        signal_id="oil-1", symbol_id=3, instrument="OIL BRENT", stop=85.04
    )  # SL 1 cent = under 25×0.01 = 0.25
    active_states.append(state)
    sig = _make_signal(sig_id="oil-1", instrument="OIL BRENT", alert=85.05, stop=85.04, t1=85.40)
    engine.signal_data = {
        "signals": [],
        "global_state": {"oil_geo_warning": True},
        "rules": {},
    }
    candle = Candle(
        open=85.03,
        high=85.06,
        low=85.01,
        close=85.04,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)
    client.send_new_order.assert_not_called()


# ─────────────────────────────────────────────────────────────
# SL-vs-spread guard (NATGAS-bug 2026-05-14)
# ─────────────────────────────────────────────────────────────


def test_execute_trade_blocks_when_sl_inside_spread_swing(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """NATGAS-reproduksjon: SWING-trade med risk_per_unit < 2.0 × spread
    blokkeres så vi ikke åpner posisjon med SL inne i spread."""
    client = _make_client_stub(
        symbol_map={"NATGAS": 7},
        last_bid={7: 2.835},
        last_ask={7: 2.850},  # spread 0.015
        account_balance=100_000.0,
    )
    client.symbol_info = {7: {"lot_size": 100_000, "min_volume": 1, "step_volume": 1}}
    client.symbol_price_digits = {7: 3}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    # risk_per_unit = 2.850 - 2.82248 = 0.02752; 2.0 × 0.015 = 0.030 → blokkert
    state = _make_state(signal_id="ng-1", symbol_id=7, instrument="NATGAS", stop=2.82248)
    active_states.append(state)
    sig = _make_signal(
        sig_id="ng-1", instrument="NATGAS", alert=2.85, stop=2.82248, t1=3.211, horizon="SWING"
    )
    engine.signal_data = {"signals": [], "global_state": {}, "rules": {}}
    candle = Candle(
        open=2.85,
        high=2.852,
        low=2.848,
        close=2.85,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)
    client.send_new_order.assert_not_called()
    assert state not in active_states


def test_execute_trade_passes_when_sl_well_outside_spread(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Sanity check: når risk_per_unit >> spread, slipper trade gjennom
    den nye guarden (ingen regresjon på sunne trades)."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0799},
        last_ask={1: 1.0801},  # spread 0.0002
        account_balance=100_000.0,
    )
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    client.symbol_price_digits = {1: 5}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    # risk_per_unit = 1.0801 - 1.0780 = 0.0021; 10.5× spread → passerer
    state = _make_state()
    active_states.append(state)
    sig = _make_signal()
    engine.signal_data = {"signals": [], "global_state": {}, "rules": {}}
    candle = Candle(
        open=1.08,
        high=1.081,
        low=1.079,
        close=1.0801,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)
    client.send_new_order.assert_called_once()


def test_execute_trade_sl_spread_guard_uses_lower_mult_for_scalp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Per-horisont split: samme risk/spread blokkeres SWING (2.0×) men
    slipper gjennom SCALP (1.5×)."""
    # spread = 0.010, risk = 0.017 → 1.7× spread
    # SWING (2.0×) blokkerer; SCALP (1.5×) slipper gjennom.
    state_swing = _make_state(signal_id="ng-sw", symbol_id=7, instrument="NATGAS", stop=2.833)
    state_scalp = _make_state(signal_id="ng-sc", symbol_id=7, instrument="NATGAS", stop=2.833)

    def _fresh_client() -> MagicMock:
        c = _make_client_stub(
            symbol_map={"NATGAS": 7},
            last_bid={7: 2.840},
            last_ask={7: 2.850},
            account_balance=100_000.0,
        )
        c.symbol_info = {7: {"lot_size": 100_000, "min_volume": 1, "step_volume": 1}}
        c.symbol_price_digits = {7: 3}
        return c

    candle = Candle(
        open=2.85,
        high=2.852,
        low=2.848,
        close=2.85,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )

    # SWING — blokkert
    client_sw = _fresh_client()
    states_sw = [state_swing]
    eng_sw = _exec_engine(safety, config, states_sw, tmp_path=tmp_path, client=client_sw)
    eng_sw.signal_data = {"signals": [], "global_state": {}, "rules": {}}
    sig_sw = _make_signal(
        sig_id="ng-sw", instrument="NATGAS", alert=2.85, stop=2.833, t1=2.95, horizon="SWING"
    )
    eng_sw._execute_trade_impl(sig_sw, state_swing, candle)
    client_sw.send_new_order.assert_not_called()

    # SCALP — slipper gjennom (1.7 > 1.5)
    client_sc = _fresh_client()
    states_sc = [state_scalp]
    eng_sc = _exec_engine(safety, config, states_sc, tmp_path=tmp_path, client=client_sc)
    eng_sc.signal_data = {"signals": [], "global_state": {}, "rules": {}}
    sig_sc = _make_signal(
        sig_id="ng-sc", instrument="NATGAS", alert=2.85, stop=2.833, t1=2.90, horizon="SCALP"
    )
    eng_sc._execute_trade_impl(sig_sc, state_scalp, candle)
    client_sc.send_new_order.assert_called_once()


def test_execute_trade_skips_sl_spread_guard_for_oil_under_geo(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Oil + geo-warning → eksisterende oil-blokk fyrer (strengere 3.0×).
    Negativ branch-test: ny universell guard skal IKKE dobbel-blokkere
    eller endre oil-geo-flow."""
    client = _make_client_stub(
        symbol_map={"OIL BRENT": 3},
        last_bid={3: 85.00},
        last_ask={3: 85.05},
        account_balance=100_000.0,
    )
    client.symbol_info = {3: {"lot_size": 100, "min_volume": 1, "step_volume": 1}}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    # Tett SL: 85.04 → risk 0.01, under oil min_sl_pips 25×0.01=0.25
    state = _make_state(signal_id="oil-1", symbol_id=3, instrument="OIL BRENT", stop=85.04)
    active_states.append(state)
    sig = _make_signal(sig_id="oil-1", instrument="OIL BRENT", alert=85.05, stop=85.04, t1=85.40)
    engine.signal_data = {
        "signals": [],
        "global_state": {"oil_geo_warning": True},
        "rules": {},
    }
    candle = Candle(
        open=85.03,
        high=85.06,
        low=85.01,
        close=85.04,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)
    # Oil-blokk fyrer (med min_sl_pips først). Trade blokkert uansett —
    # poenget er at flow er uendret (ingen unntak fra eksisterende test).
    client.send_new_order.assert_not_called()


def test_execute_trade_sl_spread_guard_respects_rules_override(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """rules.sl_min_spread_mult overstyrer SpreadConfig-default. Lar
    signal-server justere terskelen uten bot-redeploy."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0799},
        last_ask={1: 1.0801},  # spread 0.0002
        account_balance=100_000.0,
    )
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    client.symbol_price_digits = {1: 5}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state()  # stop=1.0780 → risk=0.0021 = 10.5× spread
    active_states.append(state)
    sig = _make_signal()  # SWING, ville passert default 2.0×
    # Override til 50× → 50 × 0.0002 = 0.010 > risk 0.0021 → blokkert
    engine.signal_data = {
        "signals": [],
        "global_state": {},
        "rules": {"sl_min_spread_mult": 50.0},
    }
    candle = Candle(
        open=1.08,
        high=1.081,
        low=1.079,
        close=1.0801,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )
    engine._execute_trade_impl(sig, state, candle)
    client.send_new_order.assert_not_called()


def test_execute_trade_blocks_total_correlation_limit(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """max_total posisjoner aktive → ny ordre blokkert."""
    client = _make_client_stub(
        symbol_map={"EURUSD": 1, "USDJPY": 2},
        last_bid={1: 1.0799},
        last_ask={1: 1.0801},
        account_balance=100_000.0,
    )
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    # Fyll 6 IN_TRADE states (default max_total)
    for i in range(6):
        active_states.append(
            TradeState(
                signal_id=f"other-{i}",
                symbol_id=99 + i,
                instrument="USDJPY",
                phase=TradePhase.IN_TRADE,
                direction="buy",
            )
        )
    new_state = _make_state(signal_id="new-1")
    active_states.append(new_state)
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    sig = _make_signal(sig_id="new-1")
    engine.signal_data = {
        "signals": [],
        "global_state": {"correlation_config": {"max_total": 6}},
        "rules": {},
    }
    candle = Candle(
        open=1.08, high=1.081, low=1.079, close=1.08, volume=1, timestamp=datetime.now(timezone.utc)
    )
    engine._execute_trade_impl(sig, new_state, candle)
    client.send_new_order.assert_not_called()
    assert new_state not in active_states


def test_execute_trade_agri_size_halved_and_corn_blocked_out_of_session(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Corn utenfor session (f.eks. kl. 05:00 CET) → blokkert, og
    blokkeringen skjer FØR sizing (ingen [VOLUM]-linje — uke 38/2026 ga
    116 volum-linjer for 17 ordrer fordi Cotton ble sizet hvert kvarter
    om natten før session-gaten avviste den)."""
    from bedrock.bot import entry as entry_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 24, 5, 0, 0, tzinfo=tz)

    monkeypatch.setattr(entry_mod, "datetime", _FrozenDT)

    client = _make_client_stub(
        symbol_map={"Corn": 10},
        last_bid={10: 4.50},
        last_ask={10: 4.52},
        account_balance=100_000.0,
    )
    client.symbol_info = {10: {"lot_size": 5000, "min_volume": 100, "step_volume": 100}}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    state = _make_state(signal_id="corn-1", symbol_id=10, instrument="Corn", stop=4.40, t1=4.90)
    active_states.append(state)
    sig = _make_signal(
        sig_id="corn-1", instrument="Corn", alert=4.51, stop=4.40, t1=4.90, base_risk=40
    )
    candle = Candle(
        open=4.51, high=4.52, low=4.50, close=4.515, volume=1, timestamp=datetime.now(timezone.utc)
    )
    with caplog.at_level("INFO", logger="bedrock.bot.entry"):
        engine._execute_trade_impl(sig, state, candle)
    client.send_new_order.assert_not_called()
    msgs = [r.getMessage() for r in caplog.records]
    assert any("utenfor session" in m for m in msgs)
    assert not any("[VOLUM]" in m for m in msgs), "sizing skal ikke kjøre før agri-gatene"


def test_execute_trade_agri_in_session_sends_order(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corn innenfor session (14:00 CET) → ordre sendt med halv lot."""
    from bedrock.bot import entry as entry_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 24, 14, 0, 0, tzinfo=tz)

    monkeypatch.setattr(entry_mod, "datetime", _FrozenDT)

    client = _make_client_stub(
        symbol_map={"Corn": 10},
        last_bid={10: 4.50},
        last_ask={10: 4.52},
        spread_history={10: deque([0.01] * 15, maxlen=20)},
        account_balance=100_000.0,
    )
    client.symbol_info = {10: {"lot_size": 5000, "min_volume": 100, "step_volume": 100}}
    client.symbol_price_digits = {10: 2}
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    # Populate ATR14 for spreadfilter: må ikke være None, og spread/atr skal passere
    engine.atr14[10] = [0.10] * 15  # ATR14 = 0.10 → maks spread 0.04 > faktisk 0.02
    state = _make_state(signal_id="corn-ok", symbol_id=10, instrument="Corn", stop=4.40, t1=4.90)
    active_states.append(state)
    sig = _make_signal(
        sig_id="corn-ok", instrument="Corn", alert=4.51, stop=4.40, t1=4.90, base_risk=40
    )
    candle = Candle(
        open=4.51, high=4.52, low=4.50, close=4.515, volume=1, timestamp=datetime.now(timezone.utc)
    )
    engine._execute_trade_impl(sig, state, candle)
    client.send_new_order.assert_called_once()
    kwargs = client.send_new_order.call_args.kwargs
    # Corn = agri: risk 1% × 100k × agri_risk_factor 0.5 = 500 USD /
    # (SL 4.52-4.40=0.12 × 50 enh/lot) = 83.33 lot × 5000 = 416_666 → step 100
    assert kwargs["volume"] == 416_600


# ─────────────────────────────────────────────────────────────
# _is_monday_gap
# ─────────────────────────────────────────────────────────────


def test_monday_gap_blocks_when_gap_large(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bedrock.bot import entry as entry_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            # Mandag 2026-04-20 kl. 00:30 CET
            return datetime(2026, 4, 20, 0, 30, 0, tzinfo=tz)

    monkeypatch.setattr(entry_mod, "datetime", _FrozenDT)

    client = _make_client_stub(symbol_map={"EURUSD": 1}, last_bid={1: 1.100})
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    # H1 buffer med en "fredag"-close på 1.080 og ATR14_h1 = 0.005
    buf = CandleBuffer()
    buf.candles.append(
        Candle(
            open=1.080,
            high=1.081,
            low=1.079,
            close=1.080,
            volume=0,
            timestamp=datetime.now(timezone.utc),
        )
    )
    engine.h1_candle_buffers[1] = buf
    engine.atr14_h1[1] = [0.005] * 5  # ATR = 0.005
    # Gap = abs(1.100 - 1.080) = 0.020 > 2.0 × 0.005 = 0.010
    assert engine._is_monday_gap(1) is True


def test_monday_gap_false_outside_first_hour(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bedrock.bot import entry as entry_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            # Mandag kl. 02:00 → utenfor første time
            return datetime(2026, 4, 20, 2, 0, 0, tzinfo=tz)

    monkeypatch.setattr(entry_mod, "datetime", _FrozenDT)

    client = _make_client_stub(symbol_map={"EURUSD": 1}, last_bid={1: 1.100})
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    engine.atr14_h1[1] = [0.005]
    assert engine._is_monday_gap(1) is False


def test_monday_gap_false_when_not_monday(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bedrock.bot import entry as entry_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 21, 0, 30, 0, tzinfo=tz)  # Tirsdag

    monkeypatch.setattr(entry_mod, "datetime", _FrozenDT)

    client = _make_client_stub(symbol_map={"EURUSD": 1}, last_bid={1: 1.100})
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    engine.atr14_h1[1] = [0.005]
    assert engine._is_monday_gap(1) is False


# ─────────────────────────────────────────────────────────────
# _agri_session_ok
# ─────────────────────────────────────────────────────────────


def test_agri_session_ok_within_hours(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bedrock.bot import entry as entry_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 24, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(entry_mod, "datetime", _FrozenDT)

    client = _make_client_stub(symbol_map={"Corn": 10})
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    assert engine._agri_session_ok("Corn") is True


def test_agri_session_ok_outside_hours(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bedrock.bot import entry as entry_mod

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 4, 24, 4, 0, 0, tzinfo=tz)

    monkeypatch.setattr(entry_mod, "datetime", _FrozenDT)

    client = _make_client_stub(symbol_map={"Corn": 10})
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    assert engine._agri_session_ok("Corn") is False


def test_agri_session_unknown_instrument_allowed(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """Ukjent instrument → True (ikke blokkér)."""
    client = _make_client_stub(symbol_map={})
    engine = _exec_engine(safety, config, active_states, tmp_path=tmp_path, client=client)
    assert engine._agri_session_ok("UNKNOWN_THING") is True


# ─────────────────────────────────────────────────────────────
# _log_trade_opened
# ─────────────────────────────────────────────────────────────


def test_log_trade_opened_writes_json(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    import json

    client = _make_client_stub(symbol_map={"EURUSD": 1})
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    log_path = tmp_path / "signal_log.json"
    engine = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    state = TradeState(
        signal_id="trade-1",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        entry_price=1.0800,
        stop_price=1.0780,
        t1_price=1.0850,
        full_volume=2000,
        position_id=42,
        horizon="SWING",
        risk_pct_used=1.0,
    )
    engine._log_trade_opened(state)
    assert log_path.exists()
    data = json.loads(log_path.read_text())
    assert data["entries"][0]["signal"]["id"] == "trade-1"
    assert data["entries"][0]["signal"]["instrument"] == "EURUSD"
    assert data["entries"][0]["signal"]["direction"] == "BUY"
    assert data["entries"][0]["signal"]["lots"] == 0.02
    assert data["entries"][0]["signal"]["position_id"] == 42
    assert data["entries"][0]["closed_at"] is None


# ─────────────────────────────────────────────────────────────
# Loss-cooldown — blokk re-entry på samme signal_id etter tap
# ─────────────────────────────────────────────────────────────


def test_loss_cooldown_blocks_re_entry_on_same_signal_id(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Etter at et signal stengte i tap, samme signal_id (orchestrator
    setup_id) skal IKKE generere ny TradeState — uansett om markedet
    fortsatt er i entry_zone. Verner mot loss → re-entry-loop i
    sideways-marked."""
    log_path = tmp_path / "signal_log.json"
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0800},
        last_ask={1: 1.0802},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    engine.on_symbols_ready(client)
    # Simulér at signalet allerede har stengt i tap
    engine.record_lost_signal("eurusd-buy-1")
    signal = {
        "id": "eurusd-buy-1",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0801,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.0800, 1.0803],
        "horizon": "SCALP",
        "horizon_config": {},
    }
    engine.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=1.0801,
            high=1.0802,
            low=1.0800,
            close=1.0801,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert len(active_states) == 0  # cooldown blokkerte


def test_loss_cooldown_loaded_from_signal_log_at_startup(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Cooldown må overleve restart. Ved oppstart skal EntryEngine
    laste signal_ids med result='loss' som er innenfor TTL-vinduet
    fra signal_log.json."""
    log_path = tmp_path / "signal_log.json"
    now = datetime.now(timezone.utc)
    fresh = now.strftime("%Y-%m-%d %H:%M timezone.utc")
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {"result": "loss", "closed_at": fresh, "signal": {"id": "lost-1"}},
                    {"result": "win", "closed_at": fresh, "signal": {"id": "won-1"}},
                    {"result": "loss", "closed_at": fresh, "signal": {"id": "lost-2"}},
                    {"result": None, "signal": {"id": "open-1"}},
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    assert "lost-1" in engine._lost_signal_ids
    assert "lost-2" in engine._lost_signal_ids
    assert "won-1" not in engine._lost_signal_ids
    assert "open-1" not in engine._lost_signal_ids


def test_loss_cooldown_drops_entries_older_than_ttl(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Regresjons-vakt for commit 6acb609-bugen: tap eldre enn
    `loss_ttl_hours` skal IKKE lastes inn ved oppstart, ellers
    blacklister vi setups evig når orchestrator gjenfinner samme nivå.
    """
    config.cooldown.permanent_after_loss = False  # test TTL-modus eksplisitt
    log_path = tmp_path / "signal_log.json"
    now = datetime.now(timezone.utc)
    fresh = now.strftime("%Y-%m-%d %H:%M timezone.utc")
    # 16 dager gammelt = klart utenfor 72t default-TTL
    stale = (now - timedelta(days=16)).strftime("%Y-%m-%d %H:%M timezone.utc")
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {"result": "loss", "closed_at": fresh, "signal": {"id": "fresh-loss"}},
                    {"result": "loss", "closed_at": stale, "signal": {"id": "stale-loss"}},
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    assert "fresh-loss" in engine._lost_signal_ids
    assert "stale-loss" not in engine._lost_signal_ids


def test_loss_cooldown_expires_after_ttl_without_restart(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """TTL-utløp må gjelde også for in-memory entries (ikke bare ved
    load). Etter at TTL har passert, skal cooldown slippe taket og
    samme signal_id kunne åpne trade igjen — uten bot-restart."""
    config.cooldown.permanent_after_loss = False  # test TTL-modus eksplisitt
    log_path = tmp_path / "signal_log.json"
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0800},
        last_ask={1: 1.0802},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    engine.on_symbols_ready(client)
    # Plant et "tap" eldre enn TTL direkte i dict (simulerer at
    # `record_lost_signal` ble kalt for lenge siden).
    ttl_h = config.cooldown.loss_ttl_hours
    engine._lost_signal_ids["eurusd-buy-1"] = [
        LostLevel(
            lost_at=datetime.now(timezone.utc) - timedelta(hours=ttl_h + 1),
            entry_price=1.0801,
        )
    ]
    signal = {
        "id": "eurusd-buy-1",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0801,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.0800, 1.0803],
        "horizon": "SCALP",
        "horizon_config": {},
    }
    engine.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=1.0801,
            high=1.0802,
            low=1.0800,
            close=1.0801,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    # TTL utløpt → cooldown skal være ryddet og state opprettet
    assert len(active_states) == 1
    assert "eurusd-buy-1" not in engine._lost_signal_ids


def test_loss_cooldown_does_not_block_different_signal_id(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Ny signal_id (orchestrator har rotert setup_id) skal IKKE
    blokkeres selv om gammel signal_id er i tap-listen."""
    log_path = tmp_path / "signal_log.json"
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0800},
        last_ask={1: 1.0802},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    engine.on_symbols_ready(client)
    engine.record_lost_signal("old-setup-id")
    signal = {
        "id": "new-setup-id",  # rotert av orchestrator
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0801,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.0800, 1.0803],
        "horizon": "SCALP",
        "horizon_config": {},
    }
    engine.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=1.0801,
            high=1.0802,
            low=1.0800,
            close=1.0801,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert len(active_states) == 1
    assert active_states[0].signal_id == "new-setup-id"


def test_conflict_gate_blocks_opposite_direction_on_same_slot(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Hvis BUY allerede er IN_TRADE på (instrument, horizon), nytt
    SELL-signal på samme slot skal blokkeres. Orchestrator sin
    direction-conflict-resolver demoter svakere side per batch, men
    på tvers av tidsepoker kan begge sider være åpne — bot må
    forhindre netting-posisjoner med dobbel kommisjon."""
    log_path = tmp_path / "signal_log.json"
    client = _make_client_stub(
        symbol_map={"OIL_WTI": 1},
        last_bid={1: 105.0},
        last_ask={1: 105.02},
        spread_history={1: deque([0.02] * 15, maxlen=20)},
    )
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    engine.on_symbols_ready(client)
    # Eksisterende BUY-posisjon (åpnet på et tidligere tidspunkt)
    active_states.append(
        TradeState(
            signal_id="oil-buy-old",
            symbol_id=1,
            instrument="OIL_WTI",
            direction="buy",
            entry_price=107.0,
            stop_price=106.0,
            t1_price=110.0,
            full_volume=2000,
            remaining_volume=2000,
            position_id=99,
            phase=TradePhase.IN_TRADE,
            horizon="SWING",
        )
    )
    sell_signal = {
        "id": "oil-sell-new",
        "instrument": "OIL_WTI",
        "direction": "sell",
        "status": "watchlist",
        "alert_level": 105.0,
        "stop": 106.5,
        "t1": 100.0,
        "entry_zone": [104.9, 105.1],
        "horizon": "SWING",
        "horizon_config": {},
    }
    engine.signal_data = {"signals": [sell_signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=105.0,
            high=105.05,
            low=104.95,
            close=105.0,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    # Kun den eksisterende BUY-staten skal være i listen
    assert len(active_states) == 1
    assert active_states[0].signal_id == "oil-buy-old"


def test_conflict_gate_allows_same_direction_different_horizon(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """KONFLIKT-gaten (motsatt retning) skal ikke slå inn på samme
    retning. Samme-retning-taket settes til 2 her så bare KONFLIKT-
    logikken testes; default-taket (1) dekkes av
    test_different_horizon_same_instrument_direction_gated_by_config."""
    config.entry_guard.max_same_direction_per_instrument = 2
    log_path = tmp_path / "signal_log.json"
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0800},
        last_ask={1: 1.0802},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    engine.on_symbols_ready(client)
    active_states.append(
        TradeState(
            signal_id="eur-scalp-buy",
            symbol_id=1,
            instrument="EURUSD",
            direction="buy",
            entry_price=1.08,
            stop_price=1.078,
            t1_price=1.09,
            full_volume=2000,
            remaining_volume=2000,
            position_id=42,
            phase=TradePhase.IN_TRADE,
            horizon="SCALP",
        )
    )
    swing_signal = {
        "id": "eur-swing-buy",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0801,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.0800, 1.0803],
        "horizon": "SWING",
        "horizon_config": {},
    }
    engine.signal_data = {"signals": [swing_signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=1.0801,
            high=1.0802,
            low=1.0800,
            close=1.0801,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    # SCALP-BUY + SWING-BUY = 2 states (ulike horisonter)
    assert len(active_states) == 2


def test_conflict_gate_blocks_opposite_direction_across_horizons(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Asymmetri-prinsipp: per instrument tillates KUN én retning av gangen,
    uansett horisont. Åpen SWING-BUY skal blokkere ny MAKRO-SELL på samme
    instrument — å ha begge åpne samtidig er motstridende makro-syn og gir
    netto null-eksponering med dobbel kommisjon."""
    log_path = tmp_path / "signal_log.json"
    client = _make_client_stub(
        symbol_map={"OIL_WTI": 1},
        last_bid={1: 105.0},
        last_ask={1: 105.02},
        spread_history={1: deque([0.02] * 15, maxlen=20)},
    )
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    engine.on_symbols_ready(client)
    active_states.append(
        TradeState(
            signal_id="oil-swing-buy",
            symbol_id=1,
            instrument="OIL_WTI",
            direction="buy",
            entry_price=107.0,
            stop_price=106.0,
            t1_price=110.0,
            full_volume=2000,
            remaining_volume=2000,
            position_id=99,
            phase=TradePhase.IN_TRADE,
            horizon="SWING",
        )
    )
    makro_sell_signal = {
        "id": "oil-makro-sell",
        "instrument": "OIL_WTI",
        "direction": "sell",
        "status": "watchlist",
        "alert_level": 105.0,
        "stop": 106.5,
        "t1": 100.0,
        "entry_zone": [104.9, 105.1],
        "horizon": "MAKRO",
        "horizon_config": {},
    }
    engine.signal_data = {"signals": [makro_sell_signal], "global_state": {}, "rules": {}}
    engine._on_candle_closed(
        1,
        Candle(
            open=105.0,
            high=105.05,
            low=104.95,
            close=105.0,
            volume=1,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    # Kun den eksisterende SWING-BUY-staten skal stå — MAKRO-SELL blokkert
    assert len(active_states) == 1
    assert active_states[0].signal_id == "oil-swing-buy"


def test_log_trade_closed_records_loss_signal_id_to_entry_engine(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """ExitEngine._log_trade_closed skal kalle entry.record_lost_signal
    ved loss-resultat, slik at re-entry blokkeres umiddelbart uten å
    vente på neste log-reload."""
    from bedrock.bot.exit import ExitEngine

    log_path = tmp_path / "signal_log.json"
    # Forhåndsskriv åpen entry som _log_trade_closed kan oppdatere
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "result": None,
                        "signal": {
                            "id": "lost-now",
                            "instrument": "EURUSD",
                            "direction": "BUY",
                            "entry": 1.08,
                            "stop": 1.075,
                            "t1": None,
                            "position_id": 99,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.07},
        last_ask={1: 1.07},
    )
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    entry = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    state = TradeState(
        signal_id="lost-now",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        entry_price=1.08,
        stop_price=1.075,
        t1_price=0.0,
        full_volume=2000,
        remaining_volume=2000,
        position_id=99,
        phase=TradePhase.IN_TRADE,
        horizon="SCALP",
    )
    ex._log_trade_closed(state, "SL-BREACH", close_price=1.07)
    assert "lost-now" in entry._lost_signal_ids


def test_loss_cooldown_permanent_after_loss_ignores_ttl(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list[TradeState],
    tmp_path: Path,
) -> None:
    """permanent_after_loss=True (default): tap eldre enn TTL (men yngre
    enn loss_level_max_age_days) lastes ved oppstart, og cooldown
    utløper ikke med TTL for den id-en."""
    assert config.cooldown.permanent_after_loss is True
    log_path = tmp_path / "signal_log.json"
    old = (
        datetime.now(timezone.utc) - timedelta(hours=config.cooldown.loss_ttl_hours * 10)
    ).strftime("%Y-%m-%d %H:%M timezone.utc")
    assert config.cooldown.loss_ttl_hours * 10 < config.cooldown.loss_level_max_age_days * 24
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "timestamp": old,
                        "closed_at": old,
                        "result": "loss",
                        "exit_reason": "SL",
                        "signal": {"id": "old-loser", "instrument": "EURUSD"},
                    }
                ]
            }
        )
    )
    client = _make_client_stub(symbol_map={"EURUSD": 1})
    engine = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    assert "old-loser" in engine._lost_signal_ids
    assert engine._is_in_loss_cooldown("old-loser") is not None
    assert "old-loser" in engine._lost_signal_ids


# ─────────────────────────────────────────────────────────────
# Re-entry-pause — tidsbasert per (instrument, retning) etter enhver exit
# ─────────────────────────────────────────────────────────────


def _reentry_signal(sig_id: str = "eurusd-buy-swing", direction: str = "buy") -> dict:
    return {
        "id": sig_id,
        "instrument": "EURUSD",
        "direction": direction,
        "status": "watchlist",
        "alert_level": 1.0801,
        "atr": 0.0080,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.0800, 1.0803],
        "horizon": "SWING",
        "horizon_config": {},
    }


def _reentry_engine(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> EntryEngine:
    client = _make_client_stub(
        symbol_map={"EURUSD": 1},
        last_bid={1: 1.0800},
        last_ask={1: 1.0802},
        spread_history={1: deque([0.00002] * 15, maxlen=20)},
    )
    engine = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=tmp_path / "signal_log.json",
    )
    engine.on_symbols_ready(client)
    return engine


def _reentry_candle() -> Candle:
    return Candle(
        open=1.0801,
        high=1.0802,
        low=1.0800,
        close=1.0801,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )


def test_reentry_pause_blocks_same_instrument_direction_after_win(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Gitt en exit (uansett resultat) i EURUSD buy for 2 t siden, skal et
    nytt buy-signal i sonen IKKE åpne bekreftelsesvindu — også på en annen
    signal_id/horisont enn den som ble lukket."""
    assert config.cooldown.reentry_pause_hours == 24
    engine = _reentry_engine(safety, config, active_states, tmp_path)
    engine.record_exit("EURUSD", "buy", datetime.now(timezone.utc) - timedelta(hours=2))
    engine.signal_data = {"signals": [_reentry_signal()], "global_state": {}, "rules": {}}
    engine._on_candle_closed(1, _reentry_candle())
    assert len(active_states) == 0


def test_reentry_pause_expires_and_allows_entry(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Etter at pausen er utløpt skal samme signal slippe gjennom."""
    engine = _reentry_engine(safety, config, active_states, tmp_path)
    engine.record_exit("EURUSD", "buy", datetime.now(timezone.utc) - timedelta(hours=25))
    engine.signal_data = {"signals": [_reentry_signal()], "global_state": {}, "rules": {}}
    engine._on_candle_closed(1, _reentry_candle())
    assert len(active_states) == 1
    assert ("EURUSD", "buy") not in engine._last_exit_at  # ryddet ved utløp


def test_reentry_pause_does_not_block_opposite_direction(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Pausen er per retning: exit i buy blokkerer ikke et sell-signal."""
    engine = _reentry_engine(safety, config, active_states, tmp_path)
    engine.record_exit("EURUSD", "buy")
    sig = _reentry_signal("eurusd-sell-swing", "sell")
    sig["stop"], sig["t1"] = 1.0850, 1.0700
    engine.signal_data = {"signals": [sig], "global_state": {}, "rules": {}}
    engine._on_candle_closed(1, _reentry_candle())
    assert len(active_states) == 1


def test_reentry_pause_disabled_with_zero_hours(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """reentry_pause_hours=0 slår pausen av."""
    config.cooldown.reentry_pause_hours = 0
    engine = _reentry_engine(safety, config, active_states, tmp_path)
    engine.record_exit("EURUSD", "buy")
    engine.signal_data = {"signals": [_reentry_signal()], "global_state": {}, "rules": {}}
    engine._on_candle_closed(1, _reentry_candle())
    assert len(active_states) == 1


def test_reentry_pause_loaded_from_signal_log_at_startup(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """Pausen må overleve restart: ferske lukkinger (vinn og tap) lastes,
    eldre enn pausen og åpne entries lastes ikke. Loggens BUY/SELL og
    instrumentnavn normaliseres."""
    now = datetime.now(timezone.utc)
    fmt = "%Y-%m-%d %H:%M timezone.utc"
    fresh = (now - timedelta(hours=3)).strftime(fmt)
    old = (now - timedelta(hours=30)).strftime(fmt)
    (tmp_path / "signal_log.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "result": "win",
                        "closed_at": fresh,
                        "signal": {"id": "a", "instrument": "EURUSD", "direction": "BUY"},
                    },
                    {
                        "result": "loss",
                        "closed_at": fresh,
                        "signal": {"id": "b", "instrument": "Gold", "direction": "SELL"},
                    },
                    {
                        "result": "loss",
                        "closed_at": old,
                        "signal": {"id": "c", "instrument": "SILVER", "direction": "SELL"},
                    },
                    {
                        "result": None,
                        "closed_at": None,
                        "signal": {"id": "d", "instrument": "US100", "direction": "BUY"},
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    engine = _reentry_engine(safety, config, active_states, tmp_path)
    assert set(engine._last_exit_at) == {("EURUSD", "buy"), ("GOLD", "sell")}
    assert engine._reentry_pause_blocking("gold", "SELL") is not None


def test_record_exit_keeps_latest_timestamp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """En senere registrering med eldre tidspunkt (ekte lukketid patchet
    inn etter lost-close) skal ikke forkorte en pause som løper."""
    engine = _reentry_engine(safety, config, active_states, tmp_path)
    newer = datetime.now(timezone.utc)
    engine.record_exit("EURUSD", "buy", newer)
    engine.record_exit("EURUSD", "buy", newer - timedelta(hours=10))
    assert engine._last_exit_at[("EURUSD", "buy")] == newer


def test_exit_engine_records_exit_for_reentry_pause_on_win(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    active_states: list,
    tmp_path: Path,
) -> None:
    """ExitEngine._log_trade_closed skal starte re-entry-pausen også når
    traden lukkes i pluss (ingen loss-cooldown registreres da)."""
    from bedrock.bot.exit import ExitEngine

    log_path = tmp_path / "signal_log.json"
    log_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "result": None,
                        "signal": {
                            "id": "won-now",
                            "instrument": "EURUSD",
                            "direction": "BUY",
                            "entry": 1.08,
                            "stop": 1.075,
                            "t1": None,
                            "position_id": 77,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    client = _make_client_stub(symbol_map={"EURUSD": 1}, last_bid={1: 1.09}, last_ask={1: 1.09})
    client.symbol_info = {1: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    entry = _make_engine(
        client,
        safety,
        config,
        active_states,
        stats_path=tmp_path / "s.json",
        trade_log_path=log_path,
    )
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    state = TradeState(
        signal_id="won-now",
        symbol_id=1,
        instrument="EURUSD",
        direction="buy",
        entry_price=1.08,
        stop_price=1.075,
        t1_price=0.0,
        full_volume=2000,
        remaining_volume=2000,
        position_id=77,
        phase=TradePhase.IN_TRADE,
        horizon="SWING",
    )
    ex._log_trade_closed(state, "TRAIL", close_price=1.09)
    assert "won-now" not in entry._lost_signal_ids
    assert entry._reentry_pause_blocking("EURUSD", "buy") is not None
