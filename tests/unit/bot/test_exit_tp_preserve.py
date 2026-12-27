"""Tester for del B1 (trinn 2): take-profit beholdes når stoppen endres før T1.

Feilen: `CtraderClient.amend_sl_tp` setter bare feltene som er oppgitt, og
megleren fjerner take-profit når feltet mangler. Helge-strammingen (P2.5) og
trail før T1 (SCALP-timeout, P5a) sendte bare ny SL, så posisjonen sto uten
TP hos megler (GBPUSD SWING #17734498, 4. og 11. des 2026: 52 timer).

Regelen som testes:
- Før T1 (T1 kjent og ikke nådd): TP = T1 rundet til symbolets desimaler
  følger med hver stoppendring.
- Etter T1, ved break-even og når T1 er ukjent: ingen TP (som før).
- Har candlen nådd T1, eller ligger TP på eller bak siste kurs: ingen TP.
  Megleren kan ikke ha en slik TP, og avviser den hele amenden, blir heller
  ikke stoppen strammet.
- MAKRO: ingen amend fra exit-løkka (trailes av megler, har ingen T1).
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.entry import EntryEngine
from bedrock.bot.exit import ExitEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState

SID = 1


# ─────────────────────────────────────────────────────────────
# Fixtures og hjelpere
# ─────────────────────────────────────────────────────────────


def _client_stub(
    *,
    instrument: str = "EURUSD",
    digits: int = 5,
    bid: float | None = None,
    ask: float | None = None,
) -> MagicMock:
    stub = MagicMock()
    stub.symbol_map = {instrument: SID}
    stub.last_bid = {SID: bid} if bid is not None else {}
    stub.last_ask = {SID: ask} if ask is not None else {}
    stub.symbol_info = {SID: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
    stub.symbol_price_digits = {SID: digits}
    stub.symbol_digits = {SID: digits}
    stub.spread_history = {SID: deque(maxlen=20)}
    stub.price_feed_sids = {}
    stub.account_balance = 100_000.0
    return stub


@pytest.fixture
def safety(tmp_path: Path) -> SafetyMonitor:
    return SafetyMonitor(state_path=tmp_path / "daily.json")


@pytest.fixture
def config() -> ReloadableConfig:
    return BotConfig().reloadable


def _freeze(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    """Frys klokka i `bot.exit` (veggtid tolkes i den tidssonen koden ber om)."""
    from bedrock.bot import exit as exit_mod

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return moment.replace(tzinfo=tz)

    monkeypatch.setattr(exit_mod, "datetime", _Frozen)


@pytest.fixture(autouse=True)
def _thursday_noon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Standard: torsdag kl. 12, så helge-vinduet ikke slår inn utilsiktet."""
    _freeze(monkeypatch, datetime(2026, 12, 3, 12, 0))


def _friday(monkeypatch: pytest.MonkeyPatch, hour: int, minute: int = 30) -> None:
    """Fredag 4. des 2026 (kl. 19 strammer SL; fra kl. 20 lukkes også SCALP)."""
    _freeze(monkeypatch, datetime(2026, 12, 4, hour, minute))


def _engines(
    client: MagicMock,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    states: list[TradeState],
    tmp_path: Path,
) -> tuple[EntryEngine, ExitEngine]:
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=states,
        stats_path=tmp_path / "stats.json",
        trade_log_path=tmp_path / "signal_log.json",
    )
    entry.on_symbols_ready(client)
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=states,
        entry=entry,
        trade_log_path=tmp_path / "signal_log.json",
    )
    entry.set_manage_open_positions(ex.manage_open_positions)
    return entry, ex


def _state(**kw: Any) -> TradeState:
    base: dict[str, Any] = {
        "signal_id": "sig-1",
        "symbol_id": SID,
        "instrument": "EURUSD",
        "direction": "buy",
        "entry_price": 1.0800,
        "stop_price": 1.0780,
        "t1_price": 1.0850,
        "full_volume": 2000,
        "remaining_volume": 2000,
        "position_id": 42,
        "phase": TradePhase.IN_TRADE,
        "horizon": "SWING",
    }
    base.update(kw)
    return TradeState(**base)


def _candle(close: float) -> Candle:
    return Candle(
        open=close,
        high=close,
        low=close,
        close=close,
        volume=1,
        timestamp=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
    )


def _amends(client: MagicMock) -> list[dict[str, Any]]:
    """Argumentene til hvert amend-kall, i rekkefølgen de ble sendt."""
    return [dict(c.kwargs) for c in client.amend_sl_tp.call_args_list]


def _log_lines(caplog: pytest.LogCaptureFixture, tag: str) -> list[logging.LogRecord]:
    """Logglinjene fra exit-laget som starter med `tag` (f.eks. "[WEEKEND]")."""
    return [
        r for r in caplog.records if r.name == "bedrock.bot.exit" and r.getMessage().startswith(tag)
    ]


# ─────────────────────────────────────────────────────────────
# Helge-stramming (P2.5) før T1
# ─────────────────────────────────────────────────────────────


def test_weekend_tighten_swing_before_t1_sends_tp_with_new_sl(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """GBPUSD SWING #17734498, fredag 4. des 2026 kl. 22:30 (journalen):
    `[WEEKEND] 505b7c62d30c SL strammet: 1.31823 → 1.31306
    (1.5×ATR(D1)=0.00948)`. Amenden skal ha med TP=1.28000, og logglinja
    skal si det (kontrollen på demo leses derfra)."""
    _friday(monkeypatch, 22)
    client = _client_stub(instrument="GBPUSD", digits=5, bid=1.29884, ask=1.29892)
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    state = _state(
        signal_id="505b7c62d30c",
        instrument="GBPUSD",
        direction="sell",
        entry_price=1.31043,
        stop_price=1.31823,
        t1_price=1.28,
        position_id=17734498,
        atr_d1=0.00948,
    )
    states.append(state)

    # 1.29884 + 1.5 × 0.00948 = 1.31306 (strammere enn 1.31823)
    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        ex.manage_open_positions(SID, _candle(1.29884))

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["position_id"] == 17734498
    assert amends[0]["stop_loss"] == 1.31306
    assert amends[0]["take_profit"] == 1.28
    # SWING før T1 har ikke server-trailing — amenden skal ikke slå den på.
    assert amends[0].get("trailing_stop_loss") is None
    assert state.stop_price == 1.31306
    assert state.t1_price == 1.28
    assert state.t1_price_reached is False
    client.close_position.assert_not_called()
    lines = _log_lines(caplog, "[WEEKEND]")
    assert [r.getMessage() for r in lines] == [
        "[WEEKEND] 505b7c62d30c SL strammet: 1.31823 → 1.31306 (1.5×ATR(D1)=0.00948), "
        "sendt med TP=1.28000"
    ]
    assert lines[0].levelno == logging.INFO


def test_weekend_tighten_buy_rounds_tp_to_symbol_digits(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """T1 fra signalet kan ha flere desimaler enn symbolet tillater —
    megler avviser da hele amenden (INVALID_REQUEST). Logglinja skal vise
    den avrundede verdien som ble sendt, og botens egen T1 skal stå urørt
    (P3 og fremgang regnes fra den)."""
    _friday(monkeypatch, 19)
    client = _client_stub(digits=5)
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    state = _state(stop_price=1.0700, t1_price=1.0987654321, atr_d1=0.0100)
    states.append(state)

    # 1.0900 − 1.5 × 0.0100 = 1.0750 (strammere enn 1.0700)
    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        ex.manage_open_positions(SID, _candle(1.0900))

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 1.075
    assert amends[0]["take_profit"] == 1.09877
    assert state.t1_price == 1.0987654321
    lines = _log_lines(caplog, "[WEEKEND]")
    assert len(lines) == 1
    assert lines[0].getMessage().endswith(", sendt med TP=1.09877")


@pytest.mark.parametrize("t1_reached", [True, False])
def test_weekend_tighten_without_known_t1_sends_no_tp(
    t1_reached: bool,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Uten kjent T1 (0) finnes ingen TP å beholde. `t1_reached=True` er
    formen reconcile gir en posisjon der megler ikke har TP."""
    _friday(monkeypatch, 19)
    client = _client_stub(instrument="GBPUSD", digits=5)
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    state = _state(
        instrument="GBPUSD",
        direction="sell",
        entry_price=1.31043,
        stop_price=1.31823,
        t1_price=0.0,
        atr_d1=0.00948,
    )
    state.t1_price_reached = t1_reached
    state.t1_hit = t1_reached
    states.append(state)

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        ex.manage_open_positions(SID, _candle(1.29884))

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 1.31306
    assert amends[0].get("take_profit") is None
    lines = _log_lines(caplog, "[WEEKEND]")
    assert len(lines) == 1
    assert lines[0].getMessage().endswith(", sendt uten TP")


def test_weekend_tighten_after_t1_sends_no_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Etter T1 går resten med BE + trail uten TP. Verken helge-amenden
    eller trail-amenden i samme runde skal legge T1 på igjen."""
    _friday(monkeypatch, 19)
    client = _client_stub(digits=5)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14_h1[SID] = [0.0010] * 20
    state = _state(entry_price=1.0800, stop_price=1.0810, t1_price=1.1000, atr_d1=0.0100)
    state.t1_price_reached = True
    state.t1_hit = True
    state.trail_active = True
    states.append(state)

    # Helg: 1.1050 − 1.5 × 0.0100 = 1.0900. Trail: 1.1050 − 2.5 × 0.0010 = 1.1025.
    ex.manage_open_positions(SID, _candle(1.1050))

    amends = _amends(client)
    assert [a["stop_loss"] for a in amends] == [1.09, 1.1025]
    assert all(a.get("take_profit") is None for a in amends)
    assert amends[1]["trailing_stop_loss"] is True


# ─────────────────────────────────────────────────────────────
# Helge-stramming når T1 ligger på eller bak kursen
# ─────────────────────────────────────────────────────────────


def test_weekend_tighten_sends_only_sl_when_bid_is_past_t1(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Kjøp der megleren har mistet TP (f.eks. fjernet for hånd) og kursen
    står over T1. Live-candles har close = low, så candlen kan lukke UNDER
    T1 (T1-grenen kjører ikke) mens siste bid står OVER. En TP=T1 ligger da
    bak kursen: megleren kan ikke ha den, og avviser den hele amenden, blir
    heller ikke stoppen strammet. Amenden skal derfor gå med bare ny SL."""
    _friday(monkeypatch, 19, 0)
    client = _client_stub(digits=5, bid=1.1004, ask=1.10048)
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    state = _state(entry_price=1.0800, stop_price=1.0700, t1_price=1.1000, atr_d1=0.0100)
    states.append(state)

    # Candlen: low 1.0995 (= close i live-candles), siste bid 1.1004.
    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        ex.manage_open_positions(SID, _candle(1.0995))

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 1.0845  # 1.0995 − 1.5 × 0.0100
    assert amends[0].get("take_profit") is None
    assert amends[0].get("trailing_stop_loss") is None
    assert state.stop_price == 1.0845
    # Boten husker fortsatt T1 og tar den når en candle lukker forbi.
    assert state.t1_price == 1.1000
    assert state.t1_price_reached is False
    client.close_position.assert_not_called()
    lines = _log_lines(caplog, "[WEEKEND]")
    assert len(lines) == 1
    assert lines[0].getMessage().endswith(", sendt uten TP")


def test_weekend_tighten_sell_sends_only_sl_when_ask_is_past_t1(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Speilbildet for salg: TP på et salg fylles når ASK når T1. Forrige
    candle lukket over T1, men første kurs i neste candle står under."""
    _friday(monkeypatch, 19, 0)
    client = _client_stub(digits=5, bid=1.0797, ask=1.0799)
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    state = _state(
        direction="sell", entry_price=1.1000, stop_price=1.1100, t1_price=1.0800, atr_d1=0.0100
    )
    states.append(state)

    ex.manage_open_positions(SID, _candle(1.0805))

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 1.0955  # 1.0805 + 1.5 × 0.0100
    assert amends[0].get("take_profit") is None
    assert state.t1_price_reached is False
    client.close_position.assert_not_called()


def test_weekend_tighten_on_candle_that_reaches_t1_sends_only_sl(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Helge-strammingen (P2.5) kjører før T1-grenen (P3). Lukker candlen
    på eller forbi T1, står kursen på T1 når helge-amenden sendes, og P3
    tar T1 i samme runde. Helge-amenden skal da gå uten TP. Her uten
    ATR(1H/15m), så verken BE (ikke bedre enn helge-stoppen) eller trail
    sender noe etterpå: helge-amenden er det eneste megleren får."""
    _friday(monkeypatch, 19)
    client = _client_stub(digits=5)
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    state = _state(entry_price=1.0800, stop_price=1.0700, t1_price=1.1000, atr_d1=0.0100)
    states.append(state)

    ex.manage_open_positions(SID, _candle(1.1001))

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 1.0851  # 1.1001 − 1.5 × 0.0100
    assert amends[0].get("take_profit") is None
    assert state.t1_price_reached is True
    client.close_position.assert_called_once_with(position_id=42, volume=1000)


def test_weekend_amend_not_sent_is_logged_as_warning(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`amend_sl_tp` svarer None når kallet ikke gikk ut (klienten er ikke
    klar eller kontoen er ikke innlogget). Journalen skal da ikke si «SL
    strammet», og boten skal huske den gamle stoppen så neste candle
    prøver igjen."""
    _friday(monkeypatch, 19)
    client = _client_stub(instrument="GBPUSD", digits=5)
    client.amend_sl_tp.return_value = None
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    state = _state(
        signal_id="505b7c62d30c",
        instrument="GBPUSD",
        direction="sell",
        entry_price=1.31043,
        stop_price=1.31823,
        t1_price=1.28,
        position_id=17734498,
        atr_d1=0.00948,
    )
    states.append(state)

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        ex.manage_open_positions(SID, _candle(1.29024))

    assert len(_amends(client)) == 1
    lines = _log_lines(caplog, "[WEEKEND]")
    assert len(lines) == 1
    assert lines[0].levelno == logging.WARNING
    message = lines[0].getMessage()
    assert "IKKE sendt" in message
    assert "SL strammet" not in message
    # Linja skal si hva megleren fortsatt har og hva boten prøvde å sette.
    assert "1.31823" in message
    assert "1.30446" in message
    assert state.stop_price == 1.31823


# ─────────────────────────────────────────────────────────────
# Trail før T1 (SCALP-timeout, P5a) og etter T1
# ─────────────────────────────────────────────────────────────


def test_scalp_timeout_trail_before_t1_sends_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Timeout med progress over terskelen starter trail FØR T1. Amenden
    skal ha ny SL, server-trailing og TP = T1, og `[TRAIL]`-linja skal
    si hvilken TP som følger med."""
    client = _client_stub(digits=5, bid=1.0840, ask=1.08408)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14[SID] = [0.0010] * 20
    state = _state(horizon="SCALP")
    state.candles_since_entry = 31  # +1 i løkka = 32 = expiry
    state.expiry_candles = 32
    states.append(state)

    # progress = (1.0840 − 1.0800) / (1.0850 − 1.0800) = 0.8 > 0.5
    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        ex.manage_open_positions(SID, _candle(1.0840))

    assert state.trail_active is True
    assert state.t1_price_reached is False
    amends = _amends(client)
    assert len(amends) == 1
    # fx trail_atr 2.5 × 2/3 × ATR 0.0010 → 1.0840 − 0.00167 = 1.08233
    assert amends[0]["stop_loss"] == 1.08233
    assert amends[0]["trailing_stop_loss"] is True
    assert amends[0]["take_profit"] == 1.085
    client.close_position.assert_not_called()
    lines = _log_lines(caplog, "[TIMEOUT]") + _log_lines(caplog, "[TRAIL]")
    assert [r.getMessage() for r in lines] == [
        "[TIMEOUT] sig-1 — progress=80% > 50%. Aktiverer trailing, gir mer tid.",
        "[TRAIL] sig-1 — stopp 1.08233 sendt til megler med trailing, med TP=1.08500 "
        "(avstand 0.00167, ønsket 0.00167).",
    ]


def test_scalp_timeout_trail_following_candles_keep_sending_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Etter timeout trailes posisjonen på hver candle til T1 nås. Hver
    eneste amend i den fasen skal ha med TP — ellers fjerner megleren den
    igjen på neste candle."""
    client = _client_stub(digits=5)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14[SID] = [0.0010] * 20
    state = _state(horizon="SCALP")
    state.candles_since_entry = 31
    state.expiry_candles = 32
    states.append(state)

    ex.manage_open_positions(SID, _candle(1.0840))
    first_candle = len(_amends(client))
    ex.manage_open_positions(SID, _candle(1.0842))

    amends = _amends(client)
    assert first_candle >= 1  # timeout-candlen
    assert len(amends) > first_candle  # og candlen etter
    assert all(a["take_profit"] == 1.085 for a in amends)
    assert all(a["trailing_stop_loss"] is True for a in amends)
    assert state.t1_price_reached is False
    assert state in states


def test_scalp_timeout_trail_sends_no_tp_when_bid_is_past_t1(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Samme vakt som i helge-strammingen: candlen lukker under T1 (close =
    low), men siste bid står på eller over T1. TP=T1 ligger da bak kursen,
    og trail-amenden skal gå med bare SL og trailing (som før rettingen),
    så megleren i hvert fall får stoppen."""
    client = _client_stub(digits=5, bid=1.0852, ask=1.08528)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14[SID] = [0.0010] * 20
    state = _state(horizon="SCALP")
    state.candles_since_entry = 31
    state.expiry_candles = 32
    states.append(state)

    # progress = (1.0845 − 1.0800) / 0.0050 = 0.9 > 0.5, close < T1 1.0850
    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        ex.manage_open_positions(SID, _candle(1.0845))

    assert state.t1_price_reached is False
    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 1.08283  # 1.0845 − 2.5 × 2/3 × 0.0010
    assert amends[0]["trailing_stop_loss"] is True
    assert amends[0].get("take_profit") is None
    client.close_position.assert_not_called()
    lines = _log_lines(caplog, "[TRAIL]")
    assert len(lines) == 1
    assert "med trailing, uten TP" in lines[0].getMessage()


def test_reconciled_scalp_with_known_t1_timeout_trail_sends_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Posisjon overtatt ved reconcile med TP hos megler (kjent T1, ikke
    nådd): trail før T1 skal beholde TP-en megleren hadde."""
    client = _client_stub(instrument="OIL BRENT", digits=2)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14[SID] = [0.50] * 20
    state = _state(
        instrument="OIL BRENT",
        direction="sell",
        horizon="SCALP",
        entry_price=93.17,
        stop_price=94.34,
        t1_price=91.35,
        position_id=17670201,
    )
    state.reconciled = True
    state.reconciled_sl = 94.34
    state.reconciled_tp = 91.35
    state.candles_since_entry = 31
    state.expiry_candles = 32
    states.append(state)

    # progress = (93.17 − 92.00) / (93.17 − 91.35) = 0.64 > 0.5
    ex.manage_open_positions(SID, _candle(92.00))

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["trailing_stop_loss"] is True
    assert amends[0]["take_profit"] == 91.35
    assert amends[0]["stop_loss"] < 94.34


def test_trail_after_t1_sends_no_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """P3.5 etter T1: trail-amenden skal fortsatt være uten TP, selv om
    staten husker T1-nivået."""
    client = _client_stub(digits=5)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14_h1[SID] = [0.0010] * 20
    state = _state(horizon="SWING", stop_price=1.0797)
    state.t1_price_reached = True
    state.t1_hit = True
    state.trail_active = True
    states.append(state)

    ex.manage_open_positions(SID, _candle(1.0860))

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 1.0835  # 1.0860 − 2.5 × 0.0010
    assert amends[0]["trailing_stop_loss"] is True
    assert amends[0].get("take_profit") is None


def test_t1_hit_break_even_and_trail_send_no_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """P3: T1 nådd → delsalg + BE + trail. Ingen av amendene skal ha TP.
    Fellen: `_set_break_even` kalles FØR `t1_price_reached` settes — TP=T1
    på BE-amenden ville fått megleren til å lukke resten med en gang."""
    client = _client_stub(digits=5, bid=1.0850, ask=1.0852)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14[SID] = [0.0010] * 20
    state = _state(horizon="SCALP")
    states.append(state)

    ex.manage_open_positions(SID, _candle(1.0851))  # ≥ T1 1.0850

    assert state.t1_price_reached is True
    client.close_position.assert_called_once_with(position_id=42, volume=1000)
    amends = _amends(client)
    assert len(amends) == 2  # BE, deretter trail
    assert amends[0]["stop_loss"] == 1.0797  # entry − (spread 0.0002 + 0.10 × ATR)
    assert amends[1]["stop_loss"] == 1.0825  # bid 1.0850 − 2.5 × 0.0010
    assert all(a["trailing_stop_loss"] is True for a in amends)
    assert all(a.get("take_profit") is None for a in amends)


def test_set_break_even_sends_no_tp_even_before_t1_flag_is_set(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Direkte på BE-funksjonen, i tilstanden den faktisk kalles i:
    T1 kjent og `t1_price_reached` fortsatt False."""
    client = _client_stub(digits=5, bid=1.0850, ask=1.0852)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14[SID] = [0.0010] * 20
    state = _state(horizon="SCALP")
    assert state.t1_price_reached is False

    ex._set_break_even(state, SID)

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 1.0797
    assert amends[0]["trailing_stop_loss"] is True
    assert amends[0].get("take_profit") is None


# ─────────────────────────────────────────────────────────────
# Reconcilet posisjon med ukjent TP
# ─────────────────────────────────────────────────────────────


def test_reconciled_position_with_unknown_tp_sends_no_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconcile uten TP hos megler og uten T1 i loggen gir
    `t1_price_reached=True`, `t1_price=0` og nød-trail. Verken helge-
    stramming eller trail skal finne på en TP."""
    _friday(monkeypatch, 19)
    client = _client_stub(digits=5)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14_h1[SID] = [0.0010] * 20
    state = _state(entry_price=1.0800, stop_price=1.0700, t1_price=0.0, atr_d1=0.0100)
    state.reconciled = True
    state.reconciled_sl = 1.0700
    state.t1_price_reached = True
    state.t1_hit = True
    state.trail_active = True
    states.append(state)

    ex.manage_open_positions(SID, _candle(1.0900))

    amends = _amends(client)
    assert [a["stop_loss"] for a in amends] == [1.075, 1.0875]  # helg, så trail
    assert all(a.get("take_profit") is None for a in amends)


# ─────────────────────────────────────────────────────────────
# MAKRO: ingen endring
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("hour", [12, 19, 21])
def test_makro_gets_no_amend_from_exit_loop(
    hour: int,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MAKRO trailes av megler og har ingen T1: verken helge-stramming
    eller bot-trail skal sende amend — uansett klokkeslett fredag."""
    _friday(monkeypatch, hour)
    client = _client_stub(digits=5)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14_h1[SID] = [0.0010] * 20
    entry.atr14[SID] = [0.0010] * 20
    state = _state(horizon="MAKRO", stop_price=1.0650, t1_price=0.0, atr_d1=0.0100)
    state.t1_price_reached = True
    state.t1_hit = True
    state.trail_active = True
    states.append(state)

    ex.manage_open_positions(SID, _candle(1.0900))

    client.amend_sl_tp.assert_not_called()
    client.close_position.assert_not_called()
    assert state.stop_price == 1.0650
    assert state in states


# ─────────────────────────────────────────────────────────────
# Hjelperen: avrunding og når den svarer None
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("digits", "t1", "expected"),
    [
        (5, 1.28, 1.28),  # GBPUSD 505b7c62d30c
        (5, 0.65598, 0.65598),  # AUDUSD
        (5, 1.0987654321, 1.09877),  # FX med for mange desimaler
        (3, 157.29406, 157.294),  # USDJPY
        (3, 43.91555, 43.916),  # SILVER 7. des: T1=43.91555 → TP=43.916
        (2, 3881.8913, 3881.89),  # GOLD
        (2, 91.35, 91.35),  # OIL BRENT
        (1, 7204.84, 7204.8),  # SPX500
        (1, 27509.3, 27509.3),  # US100
        (0, 9512.4, 9512.0),  # Cocoa/COPPER
    ],
)
def test_tp_for_sl_amend_rounds_to_symbol_price_digits(
    digits: int,
    t1: float,
    expected: float,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Samme avrunding som fill-amenden: `round(t1, symbol_price_digits)`."""
    client = _client_stub(digits=digits)
    _, ex = _engines(client, safety, config, [], tmp_path)
    state = _state(t1_price=t1)

    tp = ex._tp_for_sl_amend(state, t1 * 0.99)  # kjøp, candle-close godt under T1

    assert tp == expected
    assert tp == round(t1, digits)
    assert state.t1_price == t1  # hjelperen skal ikke skrive tilbake til staten


def test_update_trail_before_t1_rounds_tp_on_two_digit_symbol(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Gjennom trail-amenden: både SL og TP rundet til 2 desimaler."""
    client = _client_stub(instrument="GOLD", digits=2)
    entry, ex = _engines(client, safety, config, [], tmp_path)
    entry.atr14[SID] = [4.0] * 20
    state = _state(
        instrument="GOLD",
        direction="sell",
        horizon="SCALP",
        entry_price=3709.22,
        stop_price=3758.18,
        t1_price=3549.9449,
    )

    ex._update_trail(state, 3650.0, SID, mult=2.0)

    amends = _amends(client)
    assert len(amends) == 1
    assert amends[0]["stop_loss"] == 3658.0
    assert amends[0]["take_profit"] == 3549.94
    assert amends[0]["trailing_stop_loss"] is True


@pytest.mark.parametrize(
    ("t1", "reached"),
    [
        (0.0, False),  # T1 mangler
        (0.0, True),  # reconcile uten TP
        (-1.0, False),  # ugyldig
        (None, False),  # signal uten t1 (MAKRO har tp=None)
        (float("nan"), False),
        (float("inf"), False),
        (1.0850, True),  # T1 nådd — resten går med trail
    ],
)
def test_tp_for_sl_amend_none_when_t1_unknown_or_reached(
    t1: float | None,
    reached: bool,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Ingen TP å sende → None (feltet utelates, som før). Skal aldri
    kaste: hjelperen kjører i candle-løkka."""
    client = _client_stub(digits=5)
    _, ex = _engines(client, safety, config, [], tmp_path)
    state = _state()
    state.t1_price = t1  # type: ignore[assignment]
    state.t1_price_reached = reached

    assert ex._tp_for_sl_amend(state, 1.0810) is None


_BUY = {"direction": "buy", "entry_price": 1.0800, "stop_price": 1.0780, "t1_price": 1.0850}
_SELL = {"direction": "sell", "entry_price": 1.0800, "stop_price": 1.0820, "t1_price": 1.0750}


@pytest.mark.parametrize(
    ("position", "close", "expected"),
    [
        (_BUY, 1.08499, 1.085),  # under T1 → TP følger med
        (_BUY, 1.0850, None),  # på T1 → P3 tar T1 i samme runde
        (_BUY, 1.0851, None),
        (_SELL, 1.07501, 1.075),
        (_SELL, 1.0750, None),
        (_SELL, 1.0749, None),
    ],
)
def test_tp_for_sl_amend_none_when_candle_close_has_reached_t1(
    position: dict[str, Any],
    close: float,
    expected: float | None,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Samme sammenligning som T1-grenen (P3) gjør på candle-close. Har
    candlen nådd T1, står kursen på T1 og resten skal gå uten TP."""
    client = _client_stub(digits=5)  # ingen kurs kjent: bare candle-close teller
    _, ex = _engines(client, safety, config, [], tmp_path)
    state = _state(**position)

    assert ex._tp_for_sl_amend(state, close) == expected
    assert state.t1_price_reached is False  # hjelperen endrer ikke staten


def test_tp_for_sl_amend_compares_candle_close_with_unrounded_t1(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """P3 sammenligner close med botens T1 slik den står (urundet). Gjør
    hjelperen noe annet, kan den svare «nådd» på en candle der P3 ikke
    tar T1, eller omvendt."""
    client = _client_stub(digits=5)
    _, ex = _engines(client, safety, config, [], tmp_path)
    state = _state(t1_price=1.0850044)  # rundes NED til 1.08500

    # close 1.08500 er under botens T1 → P3 tar ikke T1 → TP skal følge med
    assert ex._tp_for_sl_amend(state, 1.08500) == 1.085
    assert ex._tp_for_sl_amend(state, 1.08501) is None


@pytest.mark.parametrize(
    ("position", "close", "bid", "ask", "expected"),
    [
        # Kjøp: TP er en salgsordre og fylles på BID.
        (_BUY, 1.0840, 1.08499, 1.08507, 1.085),  # TP over bid → gyldig
        (_BUY, 1.0840, 1.0850, 1.08508, None),  # TP på bid
        (_BUY, 1.0840, 1.0853, 1.08538, None),  # TP bak bid
        (_BUY, 1.0840, None, 1.0860, 1.085),  # bid ukjent → kan ikke avgjøres, send
        (_BUY, 1.0840, 0.0, 0.0, 1.085),
        (_BUY, 1.0840, float("nan"), float("nan"), 1.085),
        # Salg: TP er en kjøpsordre og fylles på ASK.
        (_SELL, 1.0760, 1.0749, 1.07501, 1.075),  # TP under ask → gyldig (bid teller ikke)
        (_SELL, 1.0760, 1.0749, 1.0750, None),  # TP på ask
        (_SELL, 1.0760, 1.0745, 1.0746, None),  # TP bak ask
        (_SELL, 1.0760, 1.0740, None, 1.075),  # ask ukjent
        (_SELL, 1.0760, 0.0, 0.0, 1.075),
    ],
)
def test_tp_for_sl_amend_none_when_tp_is_at_or_behind_last_quote(
    position: dict[str, Any],
    close: float,
    bid: float | None,
    ask: float | None,
    expected: float | None,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """En TP på eller bak siste kurs kan megleren ikke ha: den avviser
    amenden (og da blir heller ikke stoppen satt) eller lukker hele
    posisjonen med en gang. Uten kjent kurs sendes TP som ellers."""
    client = _client_stub(digits=5, bid=bid, ask=ask)
    _, ex = _engines(client, safety, config, [], tmp_path)
    state = _state(**position)

    assert ex._tp_for_sl_amend(state, close) == expected


def test_tp_for_sl_amend_compares_quote_with_rounded_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Det er den avrundede verdien megleren får og kontrollerer mot
    kursen. T1 1.0850044 sendes som 1.08500, og med bid 1.08500 ligger
    den PÅ kursen selv om botens urundede T1 er over."""
    client = _client_stub(digits=5, bid=1.08500, ask=1.08508)
    _, ex = _engines(client, safety, config, [], tmp_path)
    state = _state(t1_price=1.0850044)

    assert ex._tp_for_sl_amend(state, 1.0840) is None
    client.last_bid[SID] = 1.08499
    assert ex._tp_for_sl_amend(state, 1.0840) == 1.085


def test_tp_for_sl_amend_tolerates_client_without_quotes(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """Kursen leses defensivt (hjelperen kjører i candle-løkka): gir
    `last_bid`/`last_ask` noe annet enn et tall, regnes kursen som ukjent
    og TP sendes som ellers. Skal aldri kaste."""
    client = _client_stub(digits=5)
    _, ex = _engines(client, safety, config, [], tmp_path)
    client.last_bid = MagicMock()
    client.last_ask = MagicMock()

    assert ex._tp_for_sl_amend(_state(**_BUY), 1.0840) == 1.085
    assert ex._tp_for_sl_amend(_state(**_SELL), 1.0760) == 1.075
    client.last_bid = {SID: None}
    client.last_ask = {SID: None}
    assert ex._tp_for_sl_amend(_state(**_BUY), 1.0840) == 1.085
    assert ex._tp_for_sl_amend(_state(**_SELL), 1.0760) == 1.075
