"""Logisk test (del B1): megler-TP overlever stoppendringer før T1.

Megleren modelleres slik journalen viser at cTrader oppfører seg: et
amend-kall erstatter hele vernet på posisjonen, så et felt som ikke sendes
blir fjernet (GBPUSD SWING #17734498: `[WEEKEND] SL strammet` 4. og 11. des
2026 → neste `[RECONCILE] Tok over ... T1=ukjent`).

Gitt en posisjon med SL og TP hos megler:
- helge-stramming før T1 → megler har fortsatt TP, og en restart tar over
  posisjonen med T1 kjent (ingen `[RECONCILE-TP]`-reparasjon)
- posisjon som er OVERTATT ved restart og så helge-strammet (forløpet
  11. des) → megler har fortsatt TP
- SCALP-timeout som starter trail før T1 → megler har fortsatt TP
- T1 nådd → megler har ikke lenger TP (resten går med BE + trail)

Gitt en posisjon der megleren har mistet TP og kursen står forbi T1:
- megleren avviser en amend der TP ligger på eller bak kursen, og da blir
  heller ikke stoppen satt. Boten skal derfor sende bare ny SL, så
  helge-stoppen faktisk kommer fram til megler.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.entry import EntryEngine
from bedrock.bot.exit import ExitEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState

SID = 1


# ─────────────────────────────────────────────────────────────
# Megler-modell
# ─────────────────────────────────────────────────────────────


@dataclass
class BrokerPosition:
    position_id: int
    label: str
    side: str  # "buy" | "sell"
    volume: int
    price: float
    stop_loss: float = 0.0
    take_profit: float = 0.0
    trailing: bool = False


class _Sent:
    """Det `CtraderClient.amend_sl_tp` gir tilbake når kallet gikk ut (en
    Deferred). None betyr «ikke sendt». Et avslag fra megler kommer senere
    som et eget feilsvar, så også et avvist kall er «sendt»."""


class FakeBroker:
    """Ett amend-kall erstatter hele vernet: utelatt felt = fjernet.

    Med `bid`/`ask` satt avvises en amend der TP ligger på eller bak
    kursen — atomisk, så verken SL eller TP endres. (At megleren avviser
    en slik TP er en antakelse; den er ikke prøvd mot megler.)
    """

    def __init__(self) -> None:
        self.positions: dict[int, BrokerPosition] = {}
        self.amend_count = 0
        self.rejected = 0
        self.bid: float | None = None
        self.ask: float | None = None

    def _tp_behind_market(self, pos: BrokerPosition, take_profit: float) -> bool:
        if pos.side == "buy":
            return self.bid is not None and take_profit <= self.bid
        return self.ask is not None and take_profit >= self.ask

    def amend_sl_tp(
        self,
        *,
        position_id: int,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trailing_stop_loss: bool | None = None,
    ) -> _Sent:
        pos = self.positions[position_id]
        assert stop_loss is not None and stop_loss > 0, "amend uten SL ville fjernet stoppen"
        if take_profit is not None and self._tp_behind_market(pos, take_profit):
            self.rejected += 1
            return _Sent()
        pos.stop_loss = stop_loss
        pos.take_profit = take_profit if take_profit is not None else 0.0
        pos.trailing = bool(trailing_stop_loss)
        self.amend_count += 1
        return _Sent()

    def close_position(self, *, position_id: int, volume: int) -> _Sent:
        pos = self.positions[position_id]
        pos.volume -= volume
        if pos.volume <= 0:
            del self.positions[position_id]
        return _Sent()

    def reconcile_response(self) -> MagicMock:
        """ProtoOAReconcileRes slik `ExitEngine.on_reconcile` leser den."""
        res = MagicMock()
        res.position = []
        for bp in self.positions.values():
            pos = MagicMock()
            pos.positionId = bp.position_id
            pos.HasField = lambda fld: fld == "tradeData"
            pos.tradeData.label = bp.label
            pos.tradeData.symbolId = SID
            pos.tradeData.tradeSide = 2 if bp.side == "sell" else 1
            pos.tradeData.volume = bp.volume
            pos.stopLoss = bp.stop_loss
            pos.takeProfit = bp.take_profit
            pos.price = bp.price
            res.position.append(pos)
        return res


def _client_for(
    broker: FakeBroker,
    *,
    instrument: str,
    digits: int,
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
    stub.amend_sl_tp.side_effect = broker.amend_sl_tp
    stub.close_position.side_effect = broker.close_position
    return stub


def _set_quote(broker: FakeBroker, client: MagicMock, bid: float, ask: float) -> None:
    """Siste kurs, lik hos megleren og i botens klient."""
    broker.bid, broker.ask = bid, ask
    client.last_bid[SID] = bid
    client.last_ask[SID] = ask


# ─────────────────────────────────────────────────────────────
# Fixtures og hjelpere
# ─────────────────────────────────────────────────────────────


@pytest.fixture
def safety(tmp_path: Path) -> SafetyMonitor:
    return SafetyMonitor(state_path=tmp_path / "daily.json")


@pytest.fixture
def config() -> ReloadableConfig:
    return BotConfig().reloadable


def _freeze(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    from bedrock.bot import exit as exit_mod

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return moment.replace(tzinfo=tz)

    monkeypatch.setattr(exit_mod, "datetime", _Frozen)


@pytest.fixture(autouse=True)
def _thursday_noon(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze(monkeypatch, datetime(2026, 12, 3, 12, 0))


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


def _open_position(
    broker: FakeBroker,
    *,
    signal_id: str,
    instrument: str,
    direction: str,
    horizon: str,
    entry_price: float,
    stop: float,
    t1: float,
    position_id: int,
    volume: int = 2000,
    atr_d1: float = 0.0,
) -> TradeState:
    """Posisjon slik den står etter fill: SL og TP hos megler, state i boten."""
    broker.positions[position_id] = BrokerPosition(
        position_id=position_id,
        label=f"SE-{signal_id}",
        side=direction,
        volume=volume,
        price=entry_price,
        stop_loss=stop,
        take_profit=t1,
    )
    return TradeState(
        signal_id=signal_id,
        symbol_id=SID,
        instrument=instrument,
        direction=direction,
        entry_price=entry_price,
        stop_price=stop,
        t1_price=t1,
        full_volume=volume,
        remaining_volume=volume,
        position_id=position_id,
        phase=TradePhase.IN_TRADE,
        horizon=horizon,
        atr_d1=atr_d1,
    )


def _candle(close: float) -> Candle:
    return Candle(
        open=close,
        high=close,
        low=close,
        close=close,
        volume=1,
        timestamp=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
    )


def _write_open_log(path: Path, state: TradeState, *, atr: float) -> None:
    path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "timestamp": "2026-11-25 17:00 timezone.utc",
                        "closed_at": None,
                        "result": None,
                        "exit_reason": None,
                        "signal": {
                            "id": state.signal_id,
                            "instrument": state.instrument,
                            "direction": state.direction.upper(),
                            "entry": state.entry_price,
                            "stop": state.stop_price,
                            "t1": state.t1_price,
                            "position_id": state.position_id,
                            "horizon": state.horizon,
                            "volume": state.full_volume,
                            "atr": atr,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


# ─────────────────────────────────────────────────────────────
# Scenarier
# ─────────────────────────────────────────────────────────────


def test_swing_keeps_broker_tp_through_weekend_tighten_and_restart(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GBPUSD SWING #17734498 slik journalen viser den 4.–5. des 2026:
    to helge-stramminger fredag kveld, deretter restart lørdag. Megleren
    skal ha TP=1.28000 hele veien, og restarten skal ta over med T1 kjent
    (før rettingen: `Tok over ... T1=ukjent` og en `[RECONCILE-TP]`-amend)."""
    broker = FakeBroker()
    client = _client_for(broker, instrument="GBPUSD", digits=5)
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    state = _open_position(
        broker,
        signal_id="505b7c62d30c",
        instrument="GBPUSD",
        direction="sell",
        horizon="SWING",
        entry_price=1.31043,
        stop=1.31823,
        t1=1.28,
        position_id=17734498,
        atr_d1=0.00948,
    )
    states.append(state)
    _write_open_log(tmp_path / "signal_log.json", state, atr=0.00948)
    at_broker = broker.positions[17734498]

    # Fredag 22:30: SL 1.31823 → 1.31306
    _freeze(monkeypatch, datetime(2026, 12, 4, 22, 30))
    _set_quote(broker, client, 1.29884, 1.29892)
    ex.manage_open_positions(SID, _candle(1.29884))
    assert at_broker.stop_loss == 1.31306
    assert at_broker.take_profit == 1.28

    # Fredag 22:45: SL 1.31306 → 1.31275
    _freeze(monkeypatch, datetime(2026, 12, 4, 22, 45))
    _set_quote(broker, client, 1.29853, 1.29861)
    ex.manage_open_positions(SID, _candle(1.29853))
    assert at_broker.stop_loss == 1.31275
    assert at_broker.take_profit == 1.28
    amends_before_restart = broker.amend_count
    assert amends_before_restart == 2
    assert broker.rejected == 0

    # Lørdag 19:53: ny prosess, tom state — reconcile tar over fra megler.
    _freeze(monkeypatch, datetime(2026, 12, 5, 19, 53))
    restarted: list[TradeState] = []
    _, ex2 = _engines(client, safety, config, restarted, tmp_path)
    ex2.on_reconcile(broker.reconcile_response())

    assert len(restarted) == 1
    taken_over = restarted[0]
    assert taken_over.position_id == 17734498
    assert taken_over.stop_price == 1.31275
    assert taken_over.t1_price == 1.28
    assert taken_over.t1_price_reached is False
    # Megleren hadde TP, så ingen reparasjons-amend var nødvendig.
    assert broker.amend_count == amends_before_restart


@pytest.mark.parametrize("tp_at_broker", [1.28, 0.0])
def test_swing_taken_over_at_restart_keeps_broker_tp_through_weekend_tighten(
    tp_at_broker: float,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GBPUSD SWING #17734498 slik journalen viser den 5.–11. des 2026:
    posisjonen ble OVERTATT ved restart lørdag 5. des, og helge-strammet
    fredag 11. des kl. 19:00 (SL 1.31275 → 1.30446). Det er normaltilstanden
    for en SWING — boten restarter daglig. Megleren skal ha TP=1.28000
    også etter den strammingen.

    `tp_at_broker=0.0` er det som faktisk skjedde 5. des (megleren hadde
    mistet TP, og reconcile la den på igjen fra loggen). `1.28` er det
    samme forløpet når megleren har TP ved restarten."""
    broker = FakeBroker()
    client = _client_for(broker, instrument="GBPUSD", digits=5)
    opened = _open_position(
        broker,
        signal_id="505b7c62d30c",
        instrument="GBPUSD",
        direction="sell",
        horizon="SWING",
        entry_price=1.31043,
        stop=1.31275,
        t1=1.28,
        position_id=17734498,
        atr_d1=0.00948,
    )
    _write_open_log(tmp_path / "signal_log.json", opened, atr=0.00948)
    at_broker = broker.positions[17734498]
    at_broker.take_profit = tp_at_broker

    # Lørdag 5. des 19:53: ny prosess, tom state — reconcile tar over.
    _freeze(monkeypatch, datetime(2026, 12, 5, 19, 53))
    states: list[TradeState] = []
    _, ex = _engines(client, safety, config, states, tmp_path)
    ex.on_reconcile(broker.reconcile_response())

    assert len(states) == 1
    taken_over = states[0]
    assert taken_over.reconciled is True
    assert taken_over.t1_price == 1.28
    assert taken_over.t1_price_reached is False
    assert at_broker.take_profit == 1.28

    # Fredag 11. des 19:00: helge-stramming på den overtatte posisjonen.
    _freeze(monkeypatch, datetime(2026, 12, 11, 19, 0))
    _set_quote(broker, client, 1.29024, 1.29032)
    ex.manage_open_positions(SID, _candle(1.29024))

    assert at_broker.stop_loss == 1.30446
    assert at_broker.take_profit == 1.28
    assert broker.rejected == 0


def test_scalp_timeout_trail_keeps_broker_tp_until_t1(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """SCALP som går i timeout med god fremgang får trail før T1. Megleren
    skal da ha ny SL, server-trailing OG den opprinnelige TP-en."""
    broker = FakeBroker()
    client = _client_for(broker, instrument="EURUSD", digits=5)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14[SID] = [0.0010] * 20
    state = _open_position(
        broker,
        signal_id="scalp-1",
        instrument="EURUSD",
        direction="buy",
        horizon="SCALP",
        entry_price=1.0800,
        stop=1.0780,
        t1=1.0850,
        position_id=42,
    )
    state.candles_since_entry = 31  # neste candle = expiry (32)
    state.expiry_candles = 32
    states.append(state)
    at_broker = broker.positions[42]

    ex.manage_open_positions(SID, _candle(1.0840))  # progress 0.8 → trail
    assert state.trail_active is True
    assert at_broker.stop_loss == 1.08233
    assert at_broker.trailing is True
    assert at_broker.take_profit == 1.085

    ex.manage_open_positions(SID, _candle(1.0842))  # fortsatt før T1
    assert at_broker.stop_loss == 1.08253
    assert at_broker.trailing is True
    assert at_broker.take_profit == 1.085
    assert at_broker.volume == 2000


def test_t1_hit_leaves_rest_without_broker_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
) -> None:
    """T1 nådd: halve posisjonen selges, resten går med BE + trail UTEN TP.
    Sto T1 igjen som TP, ville megleren lukket resten med en gang."""
    broker = FakeBroker()
    client = _client_for(broker, instrument="EURUSD", digits=5, bid=1.0850, ask=1.0852)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14[SID] = [0.0010] * 20
    state = _open_position(
        broker,
        signal_id="scalp-2",
        instrument="EURUSD",
        direction="buy",
        horizon="SCALP",
        entry_price=1.0800,
        stop=1.0780,
        t1=1.0850,
        position_id=43,
    )
    states.append(state)
    at_broker = broker.positions[43]

    ex.manage_open_positions(SID, _candle(1.0851))

    assert state.t1_price_reached is True
    assert at_broker.volume == 1000
    assert at_broker.take_profit == 0.0
    assert at_broker.trailing is True
    assert at_broker.stop_loss == 1.0825  # trail (bid 1.0850 − 2.5 × ATR) er strammere enn BE


def test_t1_reached_on_friday_evening_candle_ends_without_broker_tp(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Helge-stramming og T1 på samme candle (salg: bid-close har nådd T1,
    ask ikke — server-TP er ikke fylt). Etter runden skal resten stå uten
    TP og med server-trailing, uansett hva helge-amenden hadde med."""
    _freeze(monkeypatch, datetime(2026, 12, 4, 19, 30))
    broker = FakeBroker()
    client = _client_for(broker, instrument="EURUSD", digits=5, bid=1.0799, ask=1.0801)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    entry.atr14_h1[SID] = [0.0010] * 20
    state = _open_position(
        broker,
        signal_id="swing-1",
        instrument="EURUSD",
        direction="sell",
        horizon="SWING",
        entry_price=1.1000,
        stop=1.1100,
        t1=1.0800,
        position_id=44,
        atr_d1=0.0100,
    )
    states.append(state)
    at_broker = broker.positions[44]

    ex.manage_open_positions(SID, _candle(1.0799))

    assert state.t1_price_reached is True
    assert at_broker.volume == 1000
    assert at_broker.take_profit == 0.0
    assert at_broker.trailing is True
    # Trail (ask 1.0801 + 2.5 × 0.0010) er strammere enn helge-SL 1.0799 + 1.5 × 0.0100.
    assert at_broker.stop_loss == 1.0826


@dataclass(frozen=True)
class _PastT1:
    """Fredagskveld der megleren har mistet TP og kursen står forbi T1."""

    direction: str
    entry_price: float
    stop: float
    t1: float
    close: float  # candle-close boten får (live-candles: close = low)
    bid: float  # siste kurs når candlen lukker
    ask: float
    intraday_atr: float | None  # ATR(1H/15m); None = ikke regnet ennå
    weekend_sl: float  # close ∓ 1.5 × ATR(D1) 0.0100
    sl_at_broker: float  # stoppen megleren skal ha etter runden
    t1_taken: bool  # T1-grenen (P3) kjører i samme runde


_PAST_T1_CASES = {
    # Candlen lukker forbi T1. T1-grenen tar halve, og trailen strammer videre.
    "candle_forbi_t1": _PastT1(
        "buy", 1.0800, 1.0700, 1.1000, 1.1001, 1.1001, 1.1003, 0.0010, 1.0851, 1.0976, True
    ),
    # Samme, men uten ATR(1H/15m): BE er ikke bedre enn helge-stoppen og trail
    # sender ingenting. Helge-amenden er da det eneste megleren får.
    "candle_forbi_t1_uten_atr": _PastT1(
        "buy", 1.0800, 1.0700, 1.1000, 1.1001, 1.1001, 1.1003, None, 1.0851, 1.0851, True
    ),
    # Live-candle: low (= close) 1.0995 er under T1, siste bid 1.1004 er over.
    # T1-grenen kjører ikke, så ingenting retter opp en avvist helge-amend.
    "bid_forbi_t1_close_under": _PastT1(
        "buy", 1.0800, 1.0700, 1.1000, 1.0995, 1.1004, 1.1006, 0.0010, 1.0845, 1.0845, False
    ),
    # Salg: candlen lukket over T1, første kurs i neste candle står under.
    "salg_ask_forbi_t1": _PastT1(
        "sell", 1.1000, 1.1100, 1.0800, 1.0805, 1.0797, 1.0799, 0.0010, 1.0955, 1.0955, False
    ),
}


@pytest.mark.parametrize("case", _PAST_T1_CASES.values(), ids=_PAST_T1_CASES.keys())
def test_weekend_tighten_reaches_broker_when_price_is_past_t1_and_broker_has_no_tp(
    case: _PastT1,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TP er borte hos megler (f.eks. fjernet for hånd) mens boten husker
    T1, og kursen står forbi T1 fredag kveld. En TP=T1 på helge-amenden
    ville ligget bak kursen: megleren avviser da hele kallet, og stoppen
    blir stående på det gamle, videre nivået gjennom helgen. Boten skal
    derfor sende bare ny SL (som før TP-rettingen), og megleren skal ha
    helge-stoppen eller noe strammere når runden er ferdig."""
    _freeze(monkeypatch, datetime(2026, 12, 4, 19, 30))
    broker = FakeBroker()
    client = _client_for(broker, instrument="EURUSD", digits=5)
    _set_quote(broker, client, case.bid, case.ask)
    states: list[TradeState] = []
    entry, ex = _engines(client, safety, config, states, tmp_path)
    if case.intraday_atr is not None:
        entry.atr14[SID] = [case.intraday_atr] * 20
        entry.atr14_h1[SID] = [case.intraday_atr] * 20
    state = _open_position(
        broker,
        signal_id="swing-2",
        instrument="EURUSD",
        direction=case.direction,
        horizon="SWING",
        entry_price=case.entry_price,
        stop=case.stop,
        t1=case.t1,
        position_id=45,
        atr_d1=0.0100,
    )
    states.append(state)
    at_broker = broker.positions[45]
    at_broker.take_profit = 0.0  # TP mangler hos megler

    ex.manage_open_positions(SID, _candle(case.close))

    assert broker.rejected == 0  # ingen amend med TP på eller bak kursen
    assert at_broker.stop_loss == case.sl_at_broker
    if case.direction == "buy":
        assert at_broker.stop_loss >= case.weekend_sl > case.stop
        assert state.stop_price >= case.weekend_sl
    else:
        assert at_broker.stop_loss <= case.weekend_sl < case.stop
        assert state.stop_price <= case.weekend_sl
    assert at_broker.take_profit == 0.0
    assert state.t1_price_reached is case.t1_taken
    assert at_broker.volume == (1000 if case.t1_taken else 2000)
    # Boten husker T1 selv om megleren ikke har den: tas ikke T1 nå, tar
    # T1-grenen den på en senere candle som lukker forbi.
    assert state.t1_price == case.t1
