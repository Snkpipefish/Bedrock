"""Logiske tester: vaktene som teller plasser må se ordre som er sendt.

Bakgrunn (gjennomgangen 2026-12-22, del A): `entry_guard.
max_same_direction_per_instrument: 1` ble bare sjekket da bekreftelses-
vinduet ble opprettet (ALERT). Ble to horisonter på samme instrument og
retning bekreftet på samme 15m-candle, gikk begge ordrene ut — 14
dobbeltposisjoner 5. sep–9. des 2026, sist SPX500 SELL SCALP+SWING
9. des kl. 16:00:00,450 og ,451. Samme rotårsak gjaldt de fire
tellevaktene (agri maks samtidige, agri undergruppe, korrelasjon per
gruppe og horisont, totaltaket): de talte bare `IN_TRADE`, og en
MARKET-ordre blir `IN_TRADE` først når fill-meldingen kommer ca. ett
sekund senere.

Testene kjører hele veien fra lukket candle til `send_new_order` mot en
falsk megler-klient. Ingen fill kommer mellom bekreftelsene — nettopp
det som skjer når flere candles lukkes i samme sekund.
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bedrock.bot.config import AgriSessionTime, BotConfig, ReloadableConfig
from bedrock.bot.entry import EntryEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState

PIP = 0.0001
PRICE = 1.0800  # alle test-instrumenter handles på samme nivå — enklere geometri

# horisont → (stopp-avstand, T1-avstand, halv sonebredde) i pips. Alle
# horisonter deler entry-nivå, som i ekte signaler: samtidig ALERT er
# normaltilfellet. MAKRO har ingen T1 (trailing fra entry).
_GEOMETRY: dict[str, tuple[int, int, int]] = {
    "SCALP": (15, 30, 3),
    "SWING": (40, 110, 5),
    "MAKRO": (80, 0, 10),
}


# ─────────────────────────────────────────────────────────────
# Oppsett
# ─────────────────────────────────────────────────────────────


def _client(*instruments: str, bid: float = PRICE) -> MagicMock:
    """Falsk megler: ett symbol per instrument, ordre fanges i `send_new_order`."""
    symbol_map = {name: i + 1 for i, name in enumerate(instruments)}
    sids = list(symbol_map.values())
    stub = MagicMock()
    stub.symbol_map = symbol_map
    stub.last_bid = dict.fromkeys(sids, bid)
    stub.last_ask = dict.fromkeys(sids, bid + PIP)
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
    cfg.sizing.account_currency = "USD"  # quote→konto-kurs 1.0 uten USDNOK-feed
    # Agri-session hele døgnet: testene skal ikke avhenge av klokka.
    for name in list(cfg.agri.session_times_cet):
        cfg.agri.session_times_cet[name] = AgriSessionTime(start="00:00", end="23:59")
    return cfg


def _engine(
    client: MagicMock, config: ReloadableConfig, states: list[TradeState], tmp_path: Path
) -> EntryEngine:
    """EntryEngine med ekte `_execute_trade_impl` og fallende EMA9 (selger-bias)."""
    eng = EntryEngine(
        client=client,
        safety=SafetyMonitor(state_path=tmp_path / "daily.json"),
        config=config,
        active_states=states,
        manage_open_positions=MagicMock(),
        stats_path=tmp_path / "confirmation_stats.json",
        trade_log_path=tmp_path / "signal_log.json",
    )
    eng.on_symbols_ready(client)
    for sid in client.symbol_map.values():
        eng.ema9[sid] = [PRICE + 5 * PIP, PRICE + 3 * PIP]
        eng.atr14[sid] = [10 * PIP]
    return eng


def _sig(instrument: str, horizon: str, *, group: str = "fx", t1_pips: int | None = None) -> dict:
    """Sell-signal på PRICE med horisontens geometri."""
    stop_pips, default_t1, half_pips = _GEOMETRY[horizon]
    t1 = default_t1 if t1_pips is None else t1_pips
    return {
        "id": f"{instrument}-sell-{horizon}".lower().replace(" ", ""),
        "instrument": instrument,
        "direction": "sell",
        "horizon": horizon,
        "status": "watchlist",
        "alert_level": PRICE,
        "entry_zone": [PRICE - half_pips * PIP, PRICE + half_pips * PIP],
        "stop": PRICE + stop_pips * PIP,
        "t1": PRICE - t1 * PIP if t1 else 0.0,
        "atr": 100 * PIP,
        "correlation_group": group,
        "horizon_config": {"use_limit_orders": False},
    }


def _batch(*signals: dict, max_per_group: int = 2, max_total: int = 20) -> dict:
    """Signal-batch slik serveren sender den (grenser som i drift: 2 / 20)."""
    return {
        "signals": list(signals),
        "global_state": {
            "correlation_config": {"max_per_group": max_per_group, "max_total": max_total}
        },
        "rules": {"stop_multiplier": 3.0},
        "signals_generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _doji() -> Candle:
    """Candle i sonen uten bekreftelse (1/3: bare EMA-poenget) → kun ALERT."""
    return Candle(
        open=PRICE,
        high=PRICE + 1 * PIP,
        low=PRICE - 3 * PIP,
        close=PRICE,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )


def _rejection() -> Candle:
    """Avvisning fra sonen (3/3 for sell) → bekreftelse."""
    return Candle(
        open=PRICE + 3 * PIP,
        high=PRICE + 4 * PIP,
        low=PRICE - 2 * PIP,
        close=PRICE - 1 * PIP,
        volume=1,
        timestamp=datetime.now(timezone.utc),
    )


def _close_candle(eng: EntryEngine, client: MagicMock, candle: Candle) -> None:
    """Lukk samme 15m-candle for alle symboler, uten fill imellom."""
    for sid in client.symbol_map.values():
        eng._on_candle_closed(sid, candle)


def _sent(client: MagicMock) -> list[str]:
    """Signal-id-ene det er sendt ordre for, i rekkefølge."""
    return [call.kwargs["comment"] for call in client.send_new_order.call_args_list]


def _lines(caplog: pytest.LogCaptureFixture, tag: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if tag in r.getMessage()]


def _open_position(instrument: str, horizon: str, symbol_id: int, group: str = "fx") -> TradeState:
    """En posisjon som allerede er fylt (IN_TRADE) før testen starter."""
    return TradeState(
        signal_id=f"{instrument}-sell-{horizon}-open".lower().replace(" ", ""),
        instrument=instrument,
        symbol_id=symbol_id,
        direction="sell",
        horizon=horizon,
        correlation_group=group,
        phase=TradePhase.IN_TRADE,
        position_id=1000 + symbol_id,
        entry_price=PRICE,
    )


def _fill(state: TradeState, position_id: int) -> None:
    """Det `ExitEngine.on_execution` gjør når fill-meldingen kommer."""
    state.phase = TradePhase.IN_TRADE
    state.position_id = position_id


# ─────────────────────────────────────────────────────────────
# Samme instrument og retning, flere horisonter
# ─────────────────────────────────────────────────────────────


def test_two_horizons_confirmed_on_same_candle_send_one_order(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """SPX500 9. des 2026: SCALP og SWING fikk ALERT 15:45 og ble begge
    bekreftet 16:00 → to ordre med 1 ms mellomrom. Forventet: én ordre,
    til SWING (først i `same_direction_priority`), og SCALP stoppet med
    én [SAMME-RETNING]-linje."""
    states: list[TradeState] = []
    client = _client("SPX500")
    eng = _engine(client, config, states, tmp_path)
    # Feed-rekkefølgen er alfabetisk: scalp før swing.
    eng.signal_data = _batch(
        _sig("SPX500", "SCALP", group="indices"), _sig("SPX500", "SWING", group="indices")
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        assert len(_lines(caplog, "[ALERT]")) == 2
        assert len(states) == 2
        client.send_new_order.assert_not_called()

        _close_candle(eng, client, _rejection())

    assert len(_lines(caplog, "[BEKREFTET]")) == 2
    assert _sent(client) == ["spx500-sell-swing"]
    blocked = _lines(caplog, "[SAMME-RETNING]")
    assert len(blocked) == 1
    assert "spx500-sell-scalp" in blocked[0]
    assert "ved ordresending" in blocked[0]
    assert "spx500-sell-swing/SWING" in blocked[0]  # hvilken state som sperrer
    # Taperen er fjernet; vinneren står igjen med ordren ute.
    assert [s.signal_id for s in states] == ["spx500-sell-swing"]
    assert states[0].order_sent is True


def test_three_horizons_confirmed_on_same_candle_send_one_order(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """GBPUSD 25. nov 2026 18:00: MAKRO, SCALP og SWING bekreftet samtidig.
    Forventet: én ordre (SWING) og én [SAMME-RETNING]-linje per tapende ben."""
    states: list[TradeState] = []
    client = _client("GBPUSD")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("GBPUSD", "MAKRO"), _sig("GBPUSD", "SCALP"), _sig("GBPUSD", "SWING")
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        assert len(states) == 3
        _close_candle(eng, client, _rejection())

    assert len(_lines(caplog, "[BEKREFTET]")) == 3
    assert _sent(client) == ["gbpusd-sell-swing"]
    blocked = _lines(caplog, "[SAMME-RETNING]")
    assert len(blocked) == 2
    assert {line.split()[1] for line in blocked} == {"gbpusd-sell-scalp", "gbpusd-sell-makro"}
    assert [s.signal_id for s in states] == ["gbpusd-sell-swing"]


@pytest.mark.parametrize(
    "feed_order",
    [
        ("MAKRO", "SCALP", "SWING"),  # slik feeden kommer i dag (alfabetisk)
        ("SWING", "SCALP", "MAKRO"),
        ("SCALP", "MAKRO", "SWING"),
    ],
)
def test_same_candle_winner_does_not_depend_on_feed_order(
    config: ReloadableConfig, tmp_path: Path, feed_order: tuple[str, ...]
) -> None:
    """Standard prioritet er SWING, SCALP, MAKRO — uansett rekkefølge i feeden."""
    states: list[TradeState] = []
    client = _client("AUDUSD")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(*(_sig("AUDUSD", h) for h in feed_order))

    _close_candle(eng, client, _doji())
    _close_candle(eng, client, _rejection())

    assert _sent(client) == ["audusd-sell-swing"]


@pytest.mark.parametrize(
    ("priority", "winner"),
    [
        (["SWING", "SCALP", "MAKRO"], "SWING"),
        (["MAKRO", "SWING", "SCALP"], "MAKRO"),
        (["SCALP", "MAKRO", "SWING"], "SCALP"),
        (["SCALP"], "SCALP"),  # resten sist, i feed-rekkefølge
        ([], "MAKRO"),  # tom liste = feed-rekkefølge (makro, scalp, swing)
    ],
)
def test_same_candle_winner_follows_configured_priority(
    config: ReloadableConfig, tmp_path: Path, priority: list[str], winner: str
) -> None:
    """`entry_guard.same_direction_priority` avgjør hvem som får ordren."""
    config.entry_guard.same_direction_priority = priority
    states: list[TradeState] = []
    client = _client("AUDUSD")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("AUDUSD", "MAKRO"), _sig("AUDUSD", "SCALP"), _sig("AUDUSD", "SWING")
    )

    _close_candle(eng, client, _doji())
    _close_candle(eng, client, _rejection())

    assert _sent(client) == [f"audusd-sell-{winner}".lower()]


def test_alert_and_confirmation_on_same_candle_follow_priority(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Prioriteten gjelder også når vinduene åpnes og bekreftes på SAMME
    candle (SILVER 7. des 2026 19:30: SCALP sto først i feeden og fikk
    ordren, SWING ble stoppet ved ALERT). Forventet: SWING behandles
    først og får ordren; SCALP stoppes ved ALERT og får ikke noe vindu."""
    states: list[TradeState] = []
    client = _client("SILVER")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("SILVER", "SCALP", group="metals"), _sig("SILVER", "SWING", group="metals")
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _rejection())

    assert _sent(client) == ["silver-sell-swing"]
    assert [m.split()[1] for m in _lines(caplog, "[ALERT]")] == ["silver-sell-swing"]
    blocked = _lines(caplog, "[SAMME-RETNING]")
    assert len(blocked) == 1
    assert "silver-sell-scalp" in blocked[0] and "ved ordresending" not in blocked[0]
    assert [s.signal_id for s in states] == ["silver-sell-swing"]


def test_first_leg_failing_fill_guard_on_alert_candle_lets_next_leg_trade(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Samme candle for ALERT og bekreftelse, men SWING faller på fill-vakten
    (OIL BRENT 9. nov 2026 16:15: R:R ved fill 2,41 < 2,5). SCALP skal da
    få ordren som før."""
    states: list[TradeState] = []
    client = _client("OIL BRENT", bid=PRICE - 2 * PIP)
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("OIL BRENT", "SCALP", group="energy"),
        _sig("OIL BRENT", "SWING", group="energy", t1_pips=102),
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _rejection())

    fill_guard = _lines(caplog, "[FILL-GUARD]")
    assert len(fill_guard) == 1 and "oilbrent-sell-swing" in fill_guard[0]
    assert _sent(client) == ["oilbrent-sell-scalp"]
    assert _lines(caplog, "[SAMME-RETNING]") == []


def test_single_signal_is_sent_as_before(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Staten sperrer ikke seg selv: ett signal alene gir én ordre."""
    states: list[TradeState] = []
    client = _client("GOLD")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(_sig("GOLD", "SWING", group="metals"))

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())

    assert _sent(client) == ["gold-sell-swing"]
    assert _lines(caplog, "[SAMME-RETNING]") == []
    assert states[0].order_sent is True


def test_first_leg_rejected_by_fill_guard_lets_second_leg_through(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """SWING står først, men faller på fill-vakten (R:R ved fill 2,38 < 2,5).
    Plassen skal frigjøres, så SCALP får ordren (GOLD 11. des 2026 speilvendt)."""
    states: list[TradeState] = []
    # Pris 2 pips under nivået: SWING-risk 42, gevinst 100 → 2,38. SCALP 17/28 → 1,65.
    client = _client("GOLD", bid=PRICE - 2 * PIP)
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("GOLD", "SCALP", group="metals"),
        _sig("GOLD", "SWING", group="metals", t1_pips=102),  # planlagt R:R 2,55
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        assert len(states) == 2
        _close_candle(eng, client, _rejection())

    fill_guard = _lines(caplog, "[FILL-GUARD]")
    assert len(fill_guard) == 1 and "gold-sell-swing" in fill_guard[0]
    assert _sent(client) == ["gold-sell-scalp"]
    assert _lines(caplog, "[SAMME-RETNING]") == []
    assert [s.signal_id for s in states] == ["gold-sell-scalp"]


def test_first_leg_rejected_by_correlation_lets_second_leg_through(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """fx/SWING er full (2/2), fx/MAKRO har plass: SWING-benet avvises av
    korrelasjonsvakten og MAKRO-benet skal slippe gjennom."""
    client = _client("EURUSD", "GBPUSD", "AUDUSD")
    states = [_open_position("GBPUSD", "SWING", 2), _open_position("AUDUSD", "SWING", 3)]
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(_sig("EURUSD", "MAKRO"), _sig("EURUSD", "SWING"))

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())

    corr = _lines(caplog, "[KORRELASJON]")
    assert len(corr) == 1 and "eurusd-sell-swing" in corr[0] and "2/2 i fx/SWING" in corr[0]
    assert _sent(client) == ["eurusd-sell-makro"]
    assert _lines(caplog, "[SAMME-RETNING]") == []


def test_unexpected_error_in_first_leg_does_not_stop_the_candle_round(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Første ben velter på en uventet feil etter at plassen er reservert
    (her: megler-klienten kaster mens ordren bygges). Runden skal gå
    videre: plassen frigjøres, neste ben får ordren, og posisjonsstyringen
    kjører for candlen. Før gikk feilen rett ut av candle-løkka."""
    states: list[TradeState] = []
    client = _client("SPX500")
    client.send_new_order.side_effect = [ValueError("Value out of range"), MagicMock()]
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("SPX500", "SCALP", group="indices"), _sig("SPX500", "SWING", group="indices")
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())

    # Begge forsøkt i prioritert rekkefølge; bare det andre kallet gikk gjennom.
    assert _sent(client) == ["spx500-sell-swing", "spx500-sell-scalp"]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "spx500-sell-swing" in errors[0].getMessage() and errors[0].exc_info is not None
    assert _lines(caplog, "[SAMME-RETNING]") == []
    assert [s.signal_id for s in states] == ["spx500-sell-scalp"]
    assert states[0].order_sent is True
    manage = eng._manage_open_positions
    assert isinstance(manage, MagicMock) and manage.call_count == 2  # én gang per candle


def test_blocked_leg_stays_blocked_and_quiet_after_fill(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Etter at SWING er fylt skal SCALP fortsatt holdes ute på de neste
    candlene — uten ny ordre og uten å gjenta [SAMME-RETNING]-linja."""
    states: list[TradeState] = []
    client = _client("SPX500")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("SPX500", "SCALP", group="indices"), _sig("SPX500", "SWING", group="indices")
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())
        _fill(next(s for s in states if s.horizon == "SWING"), position_id=17770379)
        _close_candle(eng, client, _rejection())
        _close_candle(eng, client, _rejection())

    assert _sent(client) == ["spx500-sell-swing"]
    assert len(_lines(caplog, "[SAMME-RETNING]")) == 1
    assert [s.signal_id for s in states] == ["spx500-sell-swing"]


def test_window_confirmed_on_later_candle_is_blocked_by_filled_other_horizon(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Hullet gjaldt ikke bare samme candle: to vinduer åpnes samtidig,
    SWING bekreftes og fylles først, MAKRO bekreftes to candles senere.
    ALERT-sjekken var passert før SWING fantes, så MAKRO-ordren gikk ut.
    Forventet: MAKRO stoppes ved ordresending av den åpne SWING-posisjonen."""
    states: list[TradeState] = []
    client = _client("EURUSD")
    eng = _engine(client, config, states, tmp_path)
    swing, makro = _sig("EURUSD", "SWING"), _sig("EURUSD", "MAKRO")
    makro["horizon_config"]["confirmation_min_score"] = 3  # SWING nøyer seg med 2/3
    eng.signal_data = _batch(makro, swing)

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        assert len(states) == 2
        eng.ema9[1] = [PRICE, PRICE + 3 * PIP]  # stigende EMA: 2/3 → bare SWING bekreftes
        _close_candle(eng, client, _rejection())
        assert _sent(client) == ["eurusd-sell-swing"]
        _fill(next(s for s in states if s.horizon == "SWING"), position_id=42)
        _close_candle(eng, client, _rejection())  # MAKRO fortsatt 2/3: venter
        assert {s.horizon for s in states} == {"SWING", "MAKRO"}
        eng.ema9[1] = [PRICE + 5 * PIP, PRICE + 3 * PIP]  # fallende EMA: 3/3 → MAKRO bekreftes
        _close_candle(eng, client, _rejection())

    assert _sent(client) == ["eurusd-sell-swing"]
    blocked = _lines(caplog, "[SAMME-RETNING]")
    assert len(blocked) == 1
    assert "eurusd-sell-makro" in blocked[0] and "ved ordresending" in blocked[0]
    assert [s.signal_id for s in states] == ["eurusd-sell-swing"]
    assert states[0].phase == TradePhase.IN_TRADE


def test_awaiting_state_on_other_horizon_does_not_block_alert(
    config: ReloadableConfig, tmp_path: Path
) -> None:
    """En state som bare venter på bekreftelse skal ikke sperre de andre
    horisontene allerede ved ALERT (den kan bli stående ubekreftet i
    6–24 candles). Taket håndheves når ordren sendes."""
    states: list[TradeState] = []
    client = _client("SILVER")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(_sig("SILVER", "MAKRO", group="metals"))
    _close_candle(eng, client, _doji())
    assert [s.horizon for s in states] == ["MAKRO"]

    eng.signal_data = _batch(
        _sig("SILVER", "MAKRO", group="metals"), _sig("SILVER", "SWING", group="metals")
    )
    _close_candle(eng, client, _doji())

    assert {s.horizon for s in states} == {"MAKRO", "SWING"}
    client.send_new_order.assert_not_called()


def test_max_same_direction_zero_disables_check_at_order_send(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """0 = av, også ved ordresending (samme betydning som ved ALERT)."""
    config.entry_guard.max_same_direction_per_instrument = 0
    states: list[TradeState] = []
    client = _client("SPX500")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("SPX500", "SCALP", group="indices"), _sig("SPX500", "SWING", group="indices")
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())

    assert sorted(_sent(client)) == ["spx500-sell-scalp", "spx500-sell-swing"]
    assert _lines(caplog, "[SAMME-RETNING]") == []


# ─────────────────────────────────────────────────────────────
# Re-entry-pause mellom ALERT og bekreftelse
# ─────────────────────────────────────────────────────────────


def test_exit_between_alert_and_confirmation_blocks_order(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Pausen etter en exit skal også gjelde et vindu som alt var åpent:
    lukkes en posisjon i samme instrument og retning mellom ALERT og
    bekreftelse, sendes ingen ordre."""
    assert config.cooldown.reentry_pause_hours == 24
    states: list[TradeState] = []
    client = _client("EURUSD")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(_sig("EURUSD", "SCALP"))

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        assert len(states) == 1
        eng.record_exit("EURUSD", "sell")  # ExitEngine ved enhver full lukking
        _close_candle(eng, client, _rejection())

    assert len(_lines(caplog, "[BEKREFTET]")) == 1
    client.send_new_order.assert_not_called()
    pause = _lines(caplog, "[RE-ENTRY-PAUSE]")
    assert len(pause) == 1
    assert "eurusd-sell-scalp" in pause[0] and "ved ordresending" in pause[0]
    assert states == []

    # Neste candle: pausen løper fortsatt. Ikke noe nytt vindu, ingen ordre
    # og ingen ny logglinje for samme signal.
    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _rejection())
    assert states == []
    client.send_new_order.assert_not_called()
    assert len(_lines(caplog, "[ALERT]")) == 1
    assert len(_lines(caplog, "[RE-ENTRY-PAUSE]")) == 1


def test_other_horizon_cannot_enter_right_after_first_leg_closes(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Hele forløpet: SWING og MAKRO venter. SWING bekreftes, fylles og
    stoppes ut; MAKRO-vinduet er fortsatt åpent og bekreftes etterpå.
    Uten pause-sjekk ved ordresending gikk MAKRO rett inn etter exiten."""
    states: list[TradeState] = []
    client = _client("EURUSD")
    eng = _engine(client, config, states, tmp_path)
    swing, makro = _sig("EURUSD", "SWING"), _sig("EURUSD", "MAKRO")
    # MAKRO krever 3/3 og en fallende EMA; SWING nøyer seg med 2/3.
    makro["horizon_config"]["confirmation_min_score"] = 3
    eng.signal_data = _batch(makro, swing)

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        assert len(states) == 2
        eng.ema9[1] = [PRICE, PRICE + 3 * PIP]  # stigende EMA: 2/3 → bare SWING bekreftes
        _close_candle(eng, client, _rejection())
        assert _sent(client) == ["eurusd-sell-swing"]
        swing_state = next(s for s in states if s.horizon == "SWING")
        _fill(swing_state, position_id=42)
        # Stoppet ut: ExitEngine fjerner staten og registrerer exiten.
        states.remove(swing_state)
        eng.record_exit("EURUSD", "sell")
        eng.ema9[1] = [PRICE + 5 * PIP, PRICE + 3 * PIP]  # nå 3/3 → MAKRO bekreftes
        _close_candle(eng, client, _rejection())

    assert _sent(client) == ["eurusd-sell-swing"]
    pause = _lines(caplog, "[RE-ENTRY-PAUSE]")
    at_order_send = [line for line in pause if "ved ordresending" in line]
    assert len(at_order_send) == 1 and "eurusd-sell-makro" in at_order_send[0]
    # SWING-signalet selv stoppes som før av pausen når det prøver nytt vindu.
    assert [line.split()[1] for line in pause if line not in at_order_send] == ["eurusd-sell-swing"]
    assert states == []


def test_reentry_pause_zero_does_not_block_at_order_send(
    config: ReloadableConfig, tmp_path: Path
) -> None:
    """reentry_pause_hours=0 slår pausen av, også ved ordresending."""
    config.cooldown.reentry_pause_hours = 0
    states: list[TradeState] = []
    client = _client("EURUSD")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(_sig("EURUSD", "SCALP"))

    _close_candle(eng, client, _doji())
    eng.record_exit("EURUSD", "sell")
    _close_candle(eng, client, _rejection())

    assert _sent(client) == ["eurusd-sell-scalp"]


# ─────────────────────────────────────────────────────────────
# Tellevaktene: to bekreftelser på samme candle, én ledig plass
# ─────────────────────────────────────────────────────────────


def test_correlation_group_counts_order_sent_on_same_candle(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """fx/SWING har 1 av 2 plasser opptatt. EURUSD og GBPUSD SWING
    bekreftes på samme candle → bare den første får ordre."""
    client = _client("EURUSD", "GBPUSD", "AUDUSD")
    states = [_open_position("AUDUSD", "SWING", 3)]
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(_sig("EURUSD", "SWING"), _sig("GBPUSD", "SWING"), max_per_group=2)

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())

    assert len(_lines(caplog, "[BEKREFTET]")) == 2
    assert _sent(client) == ["eurusd-sell-swing"]
    corr = _lines(caplog, "[KORRELASJON]")
    assert len(corr) == 1
    assert "gbpusd-sell-swing" in corr[0] and "2/2 i fx/SWING" in corr[0]


def test_total_cap_counts_order_sent_on_same_candle(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Totaltaket er 3 og 2 posisjoner er åpne. To bekreftelser i ulike
    grupper på samme candle → bare den første får ordre."""
    client = _client("EURUSD", "GOLD", "SPX500", "OIL WTI")
    states = [
        _open_position("SPX500", "SCALP", 3, group="indices"),
        _open_position("OIL WTI", "MAKRO", 4, group="energy"),
    ]
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("EURUSD", "SWING"), _sig("GOLD", "SWING", group="metals"), max_total=3
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())

    assert len(_lines(caplog, "[BEKREFTET]")) == 2
    assert _sent(client) == ["eurusd-sell-swing"]
    total = _lines(caplog, "total posisjoner aktive")
    assert len(total) == 1
    assert "gold-sell-swing" in total[0] and "3/3 total" in total[0]


def test_agri_max_concurrent_counts_order_sent_on_same_candle(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Maks 2 agri-posisjoner og Cotton er åpen. Corn (grains) og Coffee
    (softs) bekreftes på samme candle → bare den første får ordre."""
    assert config.agri.max_concurrent == 2
    client = _client("Corn", "Coffee", "Cotton")
    states = [_open_position("Cotton", "SWING", 3, group="softs")]
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("Corn", "SWING", group="grains"), _sig("Coffee", "MAKRO", group="softs")
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())

    assert len(_lines(caplog, "[BEKREFTET]")) == 2
    assert _sent(client) == ["corn-sell-swing"]
    agri = _lines(caplog, "[AGRI]")
    assert len(agri) == 1
    assert "coffee-sell-makro" in agri[0] and "2/2 agri-posisjoner aktive" in agri[0]


def test_agri_subgroup_counts_order_sent_on_same_candle(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Maks 1 per undergruppe. Corn og Wheat (begge grains) bekreftes på
    samme candle → bare den første får ordre."""
    assert config.agri.max_per_subgroup == 1
    states: list[TradeState] = []
    client = _client("Corn", "Wheat")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(
        _sig("Corn", "SWING", group="grains"), _sig("Wheat", "SWING", group="grains")
    )

    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        _close_candle(eng, client, _doji())
        _close_candle(eng, client, _rejection())

    assert len(_lines(caplog, "[BEKREFTET]")) == 2
    assert _sent(client) == ["corn-sell-swing"]
    agri = _lines(caplog, "[AGRI]")
    assert len(agri) == 1
    assert "wheat-sell-swing" in agri[0] and "subgroup 'grains' full (1/1)" in agri[0]


def test_counting_guards_allow_two_orders_when_two_slots_are_free(
    config: ReloadableConfig, tmp_path: Path
) -> None:
    """Kontroll: vaktene skal ikke bli strengere enn grensene sier. Med to
    ledige plasser i fx/SWING går begge ordrene ut på samme candle."""
    states: list[TradeState] = []
    client = _client("EURUSD", "GBPUSD")
    eng = _engine(client, config, states, tmp_path)
    eng.signal_data = _batch(_sig("EURUSD", "SWING"), _sig("GBPUSD", "SWING"), max_per_group=2)

    _close_candle(eng, client, _doji())
    _close_candle(eng, client, _rejection())

    assert _sent(client) == ["eurusd-sell-swing", "gbpusd-sell-swing"]
