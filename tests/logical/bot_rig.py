"""Rigg for logiske bot-tester: ekte EntryEngine og ExitEngine mot en liten
megler som holder én posisjon med volum, stopp, mål og handler.

Nivåene under gjelder et kjøp. `Bot.level` speiler dem rundt entry når
megleren er satt opp med et salg. En omstart er nye objekter mot samme logg
på disk (`Bot.restart`).
"""

# pyright: reportAttributeAccessIssue=false
# (ctrader-open-api har ingen type-stubs; proto-klassene lages ved import.)

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAExecutionEvent,
    ProtoOAReconcileRes,
    ProtoOASpotEvent,
    ProtoOATrailingSLChangedEvent,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOADeal, ProtoOAExecutionType

from bedrock.bot.config import CandlesConfig, ReloadableConfig
from bedrock.bot.ctrader_client import M15_PERIOD
from bedrock.bot.entry import EntryEngine
from bedrock.bot.exit import ExitEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState

SID = 1
PIP = 0.0001
POSITION_ID = 4711
VOLUME = 8000  # 80 enheter; T1 selger 4000, og resten kan deles igjen
ENTRY, STOP, T1 = 1.0800, 1.0700, 1.0900
ATR = 10 * PIP
SWING_TRAIL = 3.5  # exit_trail_atr_mult for fx/SWING i signalene
FALLBACK_TRAIL = 2.5  # reserveverdien for fx i bot.yaml
FIRST_QUARTER = 30_000_000  # minutter siden 1970
SENT = object()


class Broker:
    """Megleren: én posisjon med volum, stopp, mål og handler.

    Felt som mangler i en stoppendring fjernes, og en stopp kursen alt har
    passert, avvises. Med trailing følger stoppen kursen i den avstanden den
    hadde da den ble sendt, og går aldri tilbake.
    """

    def __init__(self, direction: str = "buy") -> None:
        self.direction = direction
        self.bid = ENTRY
        self.volume = 0
        self.stop = self.target = 0.0
        self.trailing = False
        self.denies_trailing = False  # svar nei selv om den er på; det har skjedd
        self.distance = 0.0
        self.deals: list[Any] = []
        self.events: deque[Any] = deque()
        self.sales: list[int] = []  # volum per lukking boten har bedt om
        self.amends: list[dict[str, Any]] = []
        self.refuse_amends = False
        self.lock_while_selling = False  # avvis dem bare mens et salg er underveis
        self.selling = False
        # Avstemmingen boten har bestilt (sekunder fram). Klienten lar høyst én vente.
        self.checks: deque[float] = deque(maxlen=1)
        self.quote_age = 0.0
        self._lookups: deque[Callable[[], None]] = deque()

    @property
    def ask(self) -> float:
        return self.bid + PIP

    @property
    def exit_price(self) -> float:
        """Kursen posisjonen lukkes på: bid for et kjøp, ask for et salg."""
        return self.bid if self.direction == "buy" else self.ask

    def has_passed(self, stop: float) -> bool:
        if self.direction == "buy":
            return self.exit_price <= stop
        return 0 < stop <= self.exit_price

    # ── kall fra boten ──────────────────────────────────────────
    def close_position(self, *, position_id: int, volume: int) -> object:
        self.sales.append(volume)
        self.selling = True
        self.sell(volume)
        return SENT

    def amend_sl_tp(
        self,
        *,
        position_id: int,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trailing_stop_loss: bool | None = None,
    ) -> object:
        self.amends.append(
            {"stop": stop_loss, "target": take_profit, "trailing": trailing_stop_loss}
        )
        locked = self.lock_while_selling and self.selling
        if self.refuse_amends or locked or self.has_passed(stop_loss or 0.0):
            code = "POSITION_LOCKED" if locked else "TRADING_BAD_STOPS"
            self.events.append(SimpleNamespace(errorCode=code, description="avvist"))
            return SENT
        self.stop, self.target = stop_loss or 0.0, take_profit or 0.0
        self.trailing = bool(trailing_stop_loss)
        self.distance = abs(self.exit_price - self.stop)
        return SENT

    def request_position_deals(
        self, position_id: int, from_ms: int, to_ms: int, on_result: Callable[..., None]
    ) -> None:
        self._lookups.append(
            lambda: on_result(
                position_id, [d for d in self.deals if from_ms <= d.executionTimestamp <= to_ms]
            )
        )

    # ── det megleren gjør ───────────────────────────────────────
    def move(self, bid: float) -> None:
        """Kursen flytter seg, og trailingen følger etter."""
        self.bid = bid
        if not self.trailing:
            return
        if self.direction == "buy":
            stop = max(self.stop, round(self.exit_price - self.distance, 5))
        else:
            stop = min(self.stop, round(self.exit_price + self.distance, 5))
        if stop != self.stop:
            self.stop = stop
            event = ProtoOATrailingSLChangedEvent()
            event.ctidTraderAccountId = event.orderId = 1
            event.positionId, event.stopPrice = POSITION_ID, stop
            event.utcLastUpdateTimestamp = 0
            self.events.append(event)

    def open(self, label: str) -> None:
        self.volume, self.label = VOLUME, label
        self.events.append(self._event(self._deal(VOLUME, ENTRY)))

    def sell(self, volume: int, price: float | None = None) -> None:
        """Lukk `volume` av posisjonen: boten, brukeren eller stoppen."""
        price = self.exit_price if price is None else price
        gain = price - ENTRY if self.direction == "buy" else ENTRY - price
        self.volume -= volume
        self.events.append(self._event(self._deal(volume, price, profit=gain * volume / 100)))

    def answer_lookups(self) -> None:
        while self._lookups:
            self._lookups.popleft()()

    def reconcile(self) -> Any:
        res = ProtoOAReconcileRes()
        res.ctidTraderAccountId = 1
        if self.volume:
            self._position(res.position.add())
        return res

    @property
    def result(self) -> float:
        """Fasiten: summen av alle closing-deals."""
        closing = [d for d in self.deals if d.HasField("closePositionDetail")]
        return sum(d.closePositionDetail.grossProfit for d in closing) / 100

    def _position(self, pos: Any) -> None:
        pos.positionId = POSITION_ID
        pos.positionStatus = 1 if self.volume else 2
        pos.swap = 0
        pos.price = ENTRY
        pos.stopLoss, pos.takeProfit = self.stop, self.target
        pos.trailingStopLoss = self.trailing and not self.denies_trailing
        pos.tradeData.symbolId = SID
        pos.tradeData.volume = self.volume
        pos.tradeData.tradeSide = 1 if self.direction == "buy" else 2
        pos.tradeData.label = self.label

    def _deal(self, volume: int, price: float, *, profit: float | None = None) -> Any:
        deal = ProtoOADeal()
        deal.dealId = deal.orderId = len(self.deals) + 1
        deal.positionId, deal.symbolId = POSITION_ID, SID
        deal.volume = deal.filledVolume = volume
        deal.createTimestamp = deal.executionTimestamp = int(
            datetime.now(timezone.utc).timestamp() * 1000
        )
        deal.executionPrice = price
        deal.tradeSide = 1 if (profit is None) == (self.direction == "buy") else 2
        deal.dealStatus = deal.moneyDigits = 2
        if profit is not None:
            detail = deal.closePositionDetail
            detail.entryPrice = ENTRY
            detail.grossProfit = round(profit * 100)
            detail.swap = detail.commission = detail.balance = 0
            detail.closedVolume, detail.moneyDigits = volume, 2
        self.deals.append(deal)
        return deal

    def _event(self, deal: Any) -> Any:
        event = ProtoOAExecutionEvent()
        event.ctidTraderAccountId = 1
        event.executionType = ProtoOAExecutionType.ORDER_FILLED
        event.deal.CopyFrom(deal)
        self._position(event.position)
        return event


class Bot:
    """Én bot-prosess. `restart()` gir den neste, med tomt minne."""

    def __init__(
        self,
        broker: Broker,
        config: ReloadableConfig,
        folder: Path,
        candles: CandlesConfig | None = None,
    ) -> None:
        self.broker, self.config, self.folder = broker, config, folder
        self.candles = candles or CandlesConfig()
        self.quarter = FIRST_QUARTER  # candlen som pågår (`play_candle`)
        self.states: list[TradeState] = []
        client = MagicMock()
        client.symbol_map = {"EURUSD": SID}
        client.symbol_digits = client.symbol_price_digits = {SID: 5}
        client.symbol_info = {SID: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
        client.last_bid, client.last_ask = {SID: broker.bid}, {SID: broker.ask}
        client.spread_history = {SID: deque([PIP] * 15, maxlen=20)}
        client.price_feed_sids = {}
        client.account_balance = 100_000.0
        client.close_position = broker.close_position
        client.amend_sl_tp = broker.amend_sl_tp
        client.request_position_deals = broker.request_position_deals
        client.send_reconcile_in = broker.checks.append
        client.quote_age_sec = lambda _symbol_id: broker.quote_age
        self.client = client
        log_path = folder / "signal_log.json"
        safety = SafetyMonitor(state_path=folder / "daily.json")
        self.safety = safety
        self.entry = EntryEngine(
            client=client,
            safety=safety,
            config=config,
            active_states=self.states,
            stats_path=folder / "stats.json",
            trade_log_path=log_path,
            candles=self.candles,
        )
        self.exit = ExitEngine(
            client=client,
            safety=safety,
            config=config,
            active_states=self.states,
            entry=self.entry,
            trade_log_path=log_path,
            candles=self.candles,
        )
        # Riggen går på den ekte klokka. Uten dette strammes stoppen for helga
        # når testene kjøres fredag kveld.
        self.exit._weekend_action = lambda: {  # type: ignore[method-assign]
            "close_scalp": False,
            "tighten_sl": False,
        }
        self.entry.set_manage_open_positions(self.exit.manage_open_positions)
        self.entry.on_symbols_ready(client)
        self.entry.ema9[SID] = [ENTRY]
        self.set_atr(ATR)

    def restart(self) -> Bot:
        """Prosessen dør og starter igjen; første avstemming tar over."""
        self.broker.events.clear()
        self.broker.checks.clear()
        self.broker.selling = False
        fresh = Bot(self.broker, self.config, self.folder, self.candles)
        fresh.reconcile()
        return fresh

    def log_in_again(self) -> None:
        """Forbindelsen er tilbake etter et brudd. Meldingene fra imens er
        tapt, og candlene og ATR må lastes på nytt."""
        self.broker.events.clear()
        self.broker.checks.clear()
        self.entry.on_symbols_ready(self.client)

    def set_atr(self, atr: float) -> None:
        """Samme ATR på 15 minutter (SCALP) og på 1 time (SWING)."""
        self.entry.atr14[SID] = self.entry.atr14_h1[SID] = [atr]

    def reconcile(self) -> None:
        self.exit.on_reconcile(self.broker.reconcile())
        self.broker.answer_lookups()

    def level(self, price: float) -> float:
        """Nivået `price` for et kjøp, speilet rundt entry for et salg."""
        return price if self.broker.direction == "buy" else 2 * ENTRY - price

    def stop_behind(self, price: float, distance: float) -> float:
        """Stoppen som står `distance` bak kursen posisjonen lukkes på når bid
        er på nivået `price`. For et salg er den kursen ask."""
        if self.broker.direction == "buy":
            return price - distance
        return self.level(price) + PIP + distance

    def open(self, horizon: str = "SWING") -> TradeState:
        """Ordren fylles: stopp og mål festes, og linja i loggen skrives."""
        direction = self.broker.direction
        state = TradeState(
            signal_id=f"eurusd-{direction}-{horizon}".lower(),
            entry_price=ENTRY,
            stop_price=self.level(STOP),
            t1_price=self.level(T1) if horizon != "MAKRO" else 0.0,
            full_volume=VOLUME,
            direction=direction,
            instrument="EURUSD",
            symbol_id=SID,
            horizon=horizon,
            horizon_config={"exit_trail_atr_mult": {"fx": SWING_TRAIL, "gold": 4.0}},
            trail_active=horizon == "MAKRO",
            atr_d1=80 * PIP,
        )
        self.states.append(state)
        self.broker.stop, self.broker.target = state.stop_price, state.t1_price
        self.broker.trailing = horizon == "MAKRO"
        self.broker.distance = abs(self.broker.exit_price - self.broker.stop)
        self.broker.open(f"SE-{state.signal_id}")
        self.receive()
        assert state.phase == TradePhase.IN_TRADE
        return state

    def receive(self) -> None:
        """Meldingene megleren har sendt kommer fram."""
        while self.broker.events:
            event = self.broker.events.popleft()
            if isinstance(event, SimpleNamespace):
                self.exit.on_order_error(event)
            elif isinstance(event, ProtoOATrailingSLChangedEvent):
                self.exit.on_trailing_sl_changed(event)
            else:
                self.exit.on_execution(event)
        self.broker.selling = False

    def wait(self) -> list[float]:
        """Sekundene går, og avstemmingene boten har bestilt kommer. Gir
        ventetiden før hver; en bot som aldri slutter å spørre, stopper testen."""
        waits: list[float] = []
        while self.broker.checks:
            waits.append(self.broker.checks.popleft())
            self.reconcile()
            self.receive()
            assert len(waits) < 20
        return waits

    def quote(self, bid: float) -> None:
        self.broker.move(bid)
        self.client.last_bid[SID], self.client.last_ask[SID] = bid, self.broker.ask

    def candle(self, close: float, *, bid: float | None = None) -> None:
        """Neste candle lukker på `close`, og svarene fra megler kommer.
        `bid` er kursen nå når den er en annen: live-candles har close = low."""
        self.quote(close if bid is None else bid)
        self.receive()
        self.exit.check_stops(SID)
        self.exit.manage_open_positions(
            SID,
            Candle(
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1,
                timestamp=datetime.now(timezone.utc),
            ),
        )
        self.receive()

    def price_message(self, seen: list[float], quarter: int) -> None:
        """Meldingen når candlen har vært innom `seen`. Den siste er kursen nå.
        Baren har bunn og topp så langt, men ikke close."""
        self.quote(seen[-1])
        broker = self.broker
        assert not (broker.stop and broker.has_passed(broker.stop)), "megleren ville lukket selv"
        self.receive()
        event = ProtoOASpotEvent()
        event.ctidTraderAccountId, event.symbolId = 1, SID
        event.bid, event.ask = round(broker.bid * 1e5), round(broker.ask * 1e5)
        bar = event.trendbar.add()
        bar.volume, bar.period, bar.utcTimestampInMinutes = 1, M15_PERIOD, quarter
        bar.low = round(min(seen) * 1e5)
        bar.deltaHigh = round((max(seen) - min(seen)) * 1e5)
        self.entry.on_spot(event)
        self.exit.check_stops(SID)
        self.receive()

    def prices(self, start: float, *pips: float) -> list[float]:
        """Kursene `pips` forbi nivået `start`, speilet for et salg."""
        return [round(self.level(start + distance * PIP), 5) for distance in pips]

    def play_candle(self, start: float, *pips: float) -> None:
        """En candle som går innom `pips` forbi `start` i rekkefølge. Den lukker
        når første kurs i neste kvarter kommer, og den er lik den siste."""
        path = self.prices(start, *pips)
        for i in range(len(path)):
            self.price_message(path[: i + 1], self.quarter)
        self.quarter += 15
        self.price_message(path[-1:], self.quarter)

    def lose_the_stop(self) -> None:
        """Megleren mangler stoppen, og tar ikke imot en ny. Boten vet det ikke."""
        self.broker.stop, self.broker.trailing, self.broker.refuse_amends = 0.0, False, True

    @property
    def state(self) -> TradeState:
        (state,) = self.states
        return state

    def line(self) -> dict[str, Any]:
        text = (self.folder / "signal_log.json").read_text(encoding="utf-8")
        (line,) = json.loads(text)["entries"]
        return line

    def rewrite_line(self, change: Callable[[dict[str, Any]], object]) -> None:
        line = self.line()
        change(line)
        (self.folder / "signal_log.json").write_text(
            json.dumps({"entries": [line]}), encoding="utf-8"
        )


def take_t1(bot: Bot) -> None:
    """Posisjonen åpnes, og candlen lukker 5 pips forbi T1."""
    bot.open()
    bot.candle(bot.level(T1 + 5 * PIP))
    assert bot.broker.sales == [VOLUME // 2]
