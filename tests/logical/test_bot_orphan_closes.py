"""Logiske tester: megleren lukket en posisjon mens boten var nede (trinn 2, del B2).

Gitt at megleren stengte en posisjon mens bot-prosessen var nede, forvent
at boten etter oppstart kjenner resultatet: loggen har meglerens tall, og
sikkerhetsnettene (loss-cooldown, re-entry-pause, daglig tap) gjelder for
neste signal — regnet fra tidspunktet megleren faktisk lukket.

Ekte EntryEngine og ExitEngine, falsk megler. Klokka står på tirsdag
2026-12-22 21:32 UTC i både entry- og exit-laget.
"""
# pyright: reportAttributeAccessIssue=false
# (ctrader-open-api har ingen type-stubs; proto-klassene lages ved import.)

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAReconcileRes
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOADeal, ProtoOAPosition

from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.entry import EntryEngine
from bedrock.bot.exit import ExitEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState

NOW = datetime(2026, 12, 22, 21, 32, tzinfo=timezone.utc)
TS = "%Y-%m-%d %H:%M timezone.utc"
BUY, SELL = 1, 2
EURUSD, GOLD = 1, 2
USDNOK_SID = 99
BALANCE = 100_000.0  # 2 % daglig tapsgrense = 2 000 NOK


# ─────────────────────────────────────────────────────────────
# Oppsett
# ─────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    from bedrock.bot import entry as entry_mod
    from bedrock.bot import exit as exit_mod

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(exit_mod, "datetime", _Frozen)
    monkeypatch.setattr(entry_mod, "datetime", _Frozen)


@pytest.fixture
def safety(tmp_path: Path) -> SafetyMonitor:
    return SafetyMonitor(state_path=tmp_path / "daily.json")


@pytest.fixture
def config() -> ReloadableConfig:
    return BotConfig().reloadable  # NOK-konto, 24 t re-entry-pause, 2 % daglig tap


class FakeDeals:
    """Megleren: svarer på deal-oppslag for én posisjon i et tidsvindu."""

    def __init__(self, deals: Iterable[Any]) -> None:
        self.deals = list(deals)
        self.calls: list[tuple[int, int, int]] = []
        self._pending: deque[tuple[int, int, int, Callable[[int, list[Any] | None], None]]] = (
            deque()
        )

    def request(
        self,
        position_id: int,
        from_ms: int,
        to_ms: int,
        on_result: Callable[[int, list[Any] | None], None],
    ) -> None:
        self.calls.append((position_id, from_ms, to_ms))
        self._pending.append((position_id, from_ms, to_ms, on_result))

    def run(self) -> None:
        for _ in range(500):
            if not self._pending:
                return
            position_id, from_ms, to_ms, on_result = self._pending.popleft()
            on_result(
                position_id,
                [
                    d
                    for d in self.deals
                    if d.positionId == position_id and from_ms <= d.executionTimestamp <= to_ms
                ],
            )
        raise AssertionError("deal-oppslagene stopper ikke")


@dataclass
class Bot:
    client: MagicMock
    broker: FakeDeals
    entry: EntryEngine
    ex: ExitEngine
    states: list[TradeState]


def _start_bot(
    tmp_path: Path, safety: SafetyMonitor, config: ReloadableConfig, deals: Iterable[Any]
) -> Bot:
    """Start en ny bot-prosess mot loggen på disk og en megler med `deals`."""
    client = MagicMock()
    client.symbol_map = {"EURUSD": EURUSD, "GOLD": GOLD}
    client.symbol_price_digits = {EURUSD: 5, GOLD: 2}
    client.symbol_digits = {EURUSD: 5, GOLD: 2}
    client.symbol_pip = {}
    client.symbol_info = {
        EURUSD: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000},
        GOLD: {"lot_size": 100, "min_volume": 1, "step_volume": 1},
    }
    client.last_bid = {EURUSD: 1.0800, GOLD: 4000.20, USDNOK_SID: 10.0}
    client.last_ask = {EURUSD: 1.0802, GOLD: 4000.60}
    client.spread_history = {
        EURUSD: deque([0.00002] * 15, maxlen=20),
        GOLD: deque([0.4] * 15, maxlen=20),
    }
    client.price_feed_sids = {"USDNOK": USDNOK_SID}
    client.account_balance = BALANCE
    broker = FakeDeals(deals)
    client.request_position_deals = broker.request
    states: list[TradeState] = []
    log_path = tmp_path / "signal_log.json"
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=states,
        execute_trade=MagicMock(),
        stats_path=tmp_path / "stats.json",
        trade_log_path=log_path,
    )
    entry.on_symbols_ready(client)
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=states,
        entry=entry,
        trade_log_path=log_path,
    )
    entry.set_manage_open_positions(ex.manage_open_positions)
    return Bot(client, broker, entry, ex, states)


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _open_line(
    position_id: int,
    *,
    opened: datetime,
    signal_id: str = "eur-buy-swing",
    entry: float = 1.0800,
    stop: float = 1.0750,
    t1: float = 1.0900,
) -> dict[str, Any]:
    return {
        "timestamp": opened.strftime(TS),
        "closed_at": None,
        "result": None,
        "exit_reason": None,
        "signal": {
            "id": signal_id,
            "instrument": "EURUSD",
            "direction": "BUY",
            "entry": entry,
            "stop": stop,
            "t1": t1,
            "position_id": position_id,
            "lots": 1.0,
            "risk_pct": 0.5,
            "horizon": "SWING",
            "atr": 0.008,
        },
    }


def _write_log(tmp_path: Path, *lines: dict[str, Any]) -> None:
    data = {"entries": list(lines), "last_updated": "2026-12-22 04:05 timezone.utc"}
    (tmp_path / "signal_log.json").write_text(json.dumps(data, indent=2), encoding="utf-8")


def _logged(tmp_path: Path, position_id: int) -> dict[str, Any]:
    entries = json.loads((tmp_path / "signal_log.json").read_text(encoding="utf-8"))["entries"]
    hits = [e for e in entries if e["signal"].get("position_id") == position_id]
    assert len(hits) == 1, f"forventet én linje for pos {position_id}, fant {len(hits)}"
    return hits[0]


def _deal(deal_id: int, position_id: int, when: datetime, *, price: float, side: int) -> Any:
    d = ProtoOADeal()
    d.dealId = deal_id
    d.orderId = deal_id
    d.positionId = position_id
    d.volume = 100_000
    d.filledVolume = 100_000
    d.symbolId = EURUSD
    d.createTimestamp = _ms(when)
    d.executionTimestamp = _ms(when)
    d.executionPrice = price
    d.tradeSide = side
    d.dealStatus = 2  # FILLED
    return d


def _broker_history(
    position_id: int,
    *,
    opened: datetime,
    closed: datetime,
    close_price: float,
    net: float,
    entry: float = 1.0800,
) -> list[Any]:
    """Åpnings-deal og én closing-deal, slik megleren har dem."""
    opening = _deal(position_id * 10, position_id, opened, price=entry, side=BUY)
    closing = _deal(position_id * 10 + 1, position_id, closed, price=close_price, side=SELL)
    cpd = closing.closePositionDetail
    cpd.entryPrice = entry
    cpd.grossProfit = round(net * 100)
    cpd.swap = 0
    cpd.commission = 0
    cpd.balance = 10_000_000
    cpd.closedVolume = 100_000
    cpd.moneyDigits = 2
    return [opening, closing]


def _reconcile(*positions: Any) -> Any:
    res = ProtoOAReconcileRes()
    res.ctidTraderAccountId = 1
    for p in positions:
        res.position.append(p)
    return res


def _eur_buy_signal() -> dict[str, Any]:
    """Samme slot som den lukkede posisjonen, og fortsatt i entry-sonen."""
    return {
        "id": "eur-buy-swing",
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0801,
        "atr": 0.0080,
        "stop": 1.0750,
        "t1": 1.0900,
        "entry_zone": [1.0800, 1.0803],
        "horizon": "SWING",
        "horizon_config": {},
    }


def _gold_buy_signal() -> dict[str, Any]:
    return {
        "id": "gold-buy-swing",
        "instrument": "GOLD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 4000.5,
        "atr": 60.0,
        "stop": 3950.0,
        "t1": 4150.0,
        "entry_zone": [4000.0, 4001.0],
        "horizon": "SWING",
        "horizon_config": {},
    }


def _candle_closes(bot: Bot, symbol_id: int, signal: dict[str, Any]) -> None:
    """Neste 15-minutters candle lukker med signalet i entry-sonen."""
    price = bot.client.last_ask[symbol_id]
    bot.entry.signal_data = {"signals": [signal], "global_state": {}, "rules": {}}
    bot.entry._on_candle_closed(
        symbol_id,
        Candle(open=price, high=price, low=price, close=price, volume=1, timestamp=NOW),
    )


def _waiting_for_confirmation(bot: Bot) -> list[str]:
    return [s.signal_id for s in bot.states if s.phase == TradePhase.AWAITING_CONFIRMATION]


# ─────────────────────────────────────────────────────────────
# Tap mens boten var nede
# ─────────────────────────────────────────────────────────────


def test_loss_taken_while_bot_was_down_blocks_reentry_on_same_level(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Gitt at megleren stoppet ut EURUSD BUY for tre dager siden mens
    boten var nede, forvent at loggen har det ekte tapet og at samme signal
    på samme nivå ikke tas igjen etter oppstart."""
    opened, closed = NOW - timedelta(days=5), NOW - timedelta(days=3)
    _write_log(tmp_path, _open_line(501, opened=opened))
    bot = _start_bot(
        tmp_path,
        safety,
        config,
        _broker_history(501, opened=opened, closed=closed, close_price=1.0749, net=-900.00),
    )

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    line = _logged(tmp_path, 501)
    assert (line["result"], line["exit_reason"]) == ("loss", "SL")
    assert line["closed_at"] == closed.strftime(TS)
    assert line["pnl"]["pnl_usd"] == pytest.approx(-900.00)
    assert line["pnl"]["pnl_real"] is True

    _candle_closes(bot, EURUSD, _eur_buy_signal())
    assert _waiting_for_confirmation(bot) == []
    # Tapet er tre dager gammelt: det hører ikke til dagens teller.
    assert safety.daily_loss == 0.0


def test_nothing_is_guessed_when_broker_has_no_closing_deal(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Gitt samme åpne linje, men megleren har ingen closing-deal for
    posisjonen: forvent at linja står åpen og at ingenting bokføres — ikke
    resultat, ikke tap, ikke cooldown. Boten gjetter aldri."""
    opened = NOW - timedelta(days=5)
    _write_log(tmp_path, _open_line(501, opened=opened))
    before = (tmp_path / "signal_log.json").read_bytes()
    bot = _start_bot(tmp_path, safety, config, [])

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert (tmp_path / "signal_log.json").read_bytes() == before
    assert safety.daily_loss == 0.0
    _candle_closes(bot, EURUSD, _eur_buy_signal())
    assert _waiting_for_confirmation(bot) == ["eur-buy-swing"]


# ─────────────────────────────────────────────────────────────
# Re-entry-pausen regnes fra da megleren lukket
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("closed_hours_ago", "new_entry_allowed"),
    [(2, False), (23, False), (30, True)],
)
def test_reentry_pause_runs_from_brokers_close_time(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    closed_hours_ago: int,
    new_entry_allowed: bool,
) -> None:
    """Gitt at megleren tok gevinst på T1 mens boten var nede, forvent at
    24-timers-pausen for EURUSD BUY regnes fra da megleren lukket — ikke
    fra da boten startet, og ikke «aldri»."""
    assert config.cooldown.reentry_pause_hours == 24
    opened = NOW - timedelta(days=4)
    closed = NOW - timedelta(hours=closed_hours_ago)
    _write_log(tmp_path, _open_line(502, opened=opened))
    bot = _start_bot(
        tmp_path,
        safety,
        config,
        _broker_history(502, opened=opened, closed=closed, close_price=1.0900, net=1500.00),
    )

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    line = _logged(tmp_path, 502)
    assert (line["result"], line["exit_reason"]) == ("win", "TP")
    assert line["pnl"]["pnl_usd"] == pytest.approx(1500.00)

    _candle_closes(bot, EURUSD, _eur_buy_signal())
    assert (_waiting_for_confirmation(bot) == ["eur-buy-swing"]) is new_entry_allowed


# ─────────────────────────────────────────────────────────────
# Daglig tap: dagen megleren lukket
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("closed", "trading_locked"),
    [
        (datetime(2026, 12, 22, 18, 32, tzinfo=timezone.utc), True),  # i dag
        (datetime(2026, 12, 21, 23, 50, tzinfo=timezone.utc), False),  # i går
    ],
)
def test_loss_over_daily_limit_locks_trading_only_on_the_day_broker_took_it(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    closed: datetime,
    trading_locked: bool,
) -> None:
    """Gitt et tap på 2 500 NOK (over grensen på 2 000) som megleren tok
    mens boten var nede: forvent at et signal i et ANNET instrument
    avvises når tapet er fra i dag, og slipper til når tapet er fra i går."""
    opened = NOW - timedelta(days=4)
    _write_log(tmp_path, _open_line(503, opened=opened))
    bot = _start_bot(
        tmp_path,
        safety,
        config,
        _broker_history(503, opened=opened, closed=closed, close_price=1.0749, net=-2500.00),
    )

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert _logged(tmp_path, 503)["pnl"]["pnl_usd"] == pytest.approx(-2500.00)
    assert safety.daily_loss_exceeded(BALANCE, config.daily_loss) is trading_locked

    _candle_closes(bot, GOLD, _gold_buy_signal())
    assert (_waiting_for_confirmation(bot) == []) is trading_locked


@pytest.mark.parametrize(
    ("closed", "locked_after_real_deal"),
    [
        (datetime(2026, 12, 22, 18, 32, tzinfo=timezone.utc), True),  # i dag
        (datetime(2026, 12, 21, 23, 50, tzinfo=timezone.utc), False),  # i går
    ],
)
def test_estimate_for_position_lost_while_running_is_withdrawn_when_broker_closed_yesterday(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    closed: datetime,
    locked_after_real_deal: bool,
) -> None:
    """Gitt at en posisjon boten styrer forsvinner hos megler mens prosessen
    lever (forbindelsen var nede): estimatet på −3 000 NOK legges på dagens
    teller med det samme og låser handelen. Forvent at låsen står når den
    ekte dealen (−2 500) er fra i dag, og at den slippes når megleren
    faktisk lukket i går."""
    opened = NOW - timedelta(days=2)
    _write_log(tmp_path, _open_line(504, opened=opened))
    bot = _start_bot(
        tmp_path,
        safety,
        config,
        _broker_history(504, opened=opened, closed=closed, close_price=1.0750, net=-2500.00),
    )
    bot.states.append(
        TradeState(
            signal_id="eur-buy-swing",
            position_id=504,
            phase=TradePhase.IN_TRADE,
            entry_price=1.0800,
            stop_price=1.0750,
            t1_price=1.0900,
            full_volume=10_000_000,
            remaining_volume=10_000_000,
            direction="buy",
            instrument="EURUSD",
            symbol_id=EURUSD,
        )
    )
    bot.client.last_bid[EURUSD] = 1.0770  # kursen når boten oppdager det

    bot.ex.on_reconcile(_reconcile())

    assert _logged(tmp_path, 504)["exit_reason"] == "lost-close"
    assert safety.daily_loss == pytest.approx(3000.00)
    _candle_closes(bot, GOLD, _gold_buy_signal())
    assert _waiting_for_confirmation(bot) == []  # estimatet låser inntil fasiten kommer

    bot.broker.run()

    line = _logged(tmp_path, 504)
    assert (line["result"], line["exit_reason"]) == ("loss", "SL")
    assert line["closed_at"] == closed.strftime(TS)
    assert line["pnl"]["pnl_usd"] == pytest.approx(-2500.00)
    assert safety.daily_loss == pytest.approx(2500.00 if locked_after_real_deal else 0.0)
    _candle_closes(bot, GOLD, _gold_buy_signal())
    assert (_waiting_for_confirmation(bot) == []) is locked_after_real_deal


# ─────────────────────────────────────────────────────────────
# Gjenbrukt signal-id: to posisjoner, to regnskap
# ─────────────────────────────────────────────────────────────


def _server_close_event(position_id: int, label: str, *, net: float, price: float) -> MagicMock:
    """Execution-event slik cTrader sender det når megleren lukker hele
    posisjonen (positionStatus = CLOSED)."""
    event = MagicMock()
    event.executionType = 3  # ORDER_FILLED
    event.HasField = lambda fld: fld in {"deal", "position"}
    event.deal = MagicMock()
    event.deal.HasField = lambda fld: fld == "closePositionDetail"
    event.deal.dealId = 9000 + position_id
    event.deal.positionId = position_id
    event.deal.dealStatus = 2
    event.deal.moneyDigits = 2
    event.deal.commission = 0
    event.deal.executionPrice = price
    event.deal.closePositionDetail.grossProfit = round(net * 100)
    event.deal.closePositionDetail.swap = 0
    event.deal.closePositionDetail.commission = 0
    event.deal.closePositionDetail.closedVolume = 100_000
    event.position = MagicMock()
    event.position.positionId = position_id
    event.position.positionStatus = 2
    event.position.HasField = lambda fld: fld == "tradeData"
    event.position.tradeData.label = label
    return event


def test_reused_signal_id_keeps_old_and_new_position_on_separate_lines(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Signal-id er fast per instrument, retning og horisont. Gitt en
    gammel linje megleren lukket mens boten var nede, og en ny posisjon i
    samme slot som står åpen hos megler: forvent to linjer med hvert sitt
    resultat, og at summen i loggen er summen hos megleren."""
    old_opened, old_closed = NOW - timedelta(days=40), NOW - timedelta(days=30)
    _write_log(tmp_path, _open_line(100, opened=old_opened, entry=1.0500, stop=1.0450, t1=1.0700))
    bot = _start_bot(
        tmp_path,
        safety,
        config,
        _broker_history(
            100, opened=old_opened, closed=old_closed, close_price=1.0700, net=1960.00, entry=1.05
        ),
    )
    live = ProtoOAPosition()
    live.positionId = 200
    live.tradeData.symbolId = EURUSD
    live.tradeData.volume = 100_000
    live.tradeData.tradeSide = BUY
    live.tradeData.label = "SE-eur-buy-swing"
    live.positionStatus = 1
    live.swap = 0
    live.price = 1.0800
    live.stopLoss = 1.0750
    live.takeProfit = 1.0900

    bot.ex.on_reconcile(_reconcile(live))
    bot.broker.run()

    old = _logged(tmp_path, 100)
    assert (old["result"], old["pnl"]["pnl_usd"]) == ("win", pytest.approx(1960.00))
    assert _logged(tmp_path, 200)["result"] is None
    assert [s.position_id for s in bot.states] == [200]

    # Megleren stopper ut den nye posisjonen mens boten lever.
    bot.ex.on_execution(_server_close_event(200, "SE-eur-buy-swing", net=-412.50, price=1.0750))

    new = _logged(tmp_path, 200)
    assert (new["result"], new["exit_reason"]) == ("loss", "SL")
    assert new["pnl"]["pnl_usd"] == pytest.approx(-412.50)
    assert _logged(tmp_path, 100) == old
    assert bot.states == []
    entries = json.loads((tmp_path / "signal_log.json").read_text(encoding="utf-8"))["entries"]
    assert sum(e["pnl"]["pnl_usd"] for e in entries) == pytest.approx(1960.00 - 412.50)
