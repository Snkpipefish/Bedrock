"""Logiske tester: resten etter T1 skal overleve at boten starter på nytt.

Bakgrunn (desember 2026): ved T1 selger boten halve posisjonen, fjerner målet
og lar resten gå med trailing. Alt dette sto bare i minnet. Etter en omstart
så posisjonen ut som en som hadde mistet målet sitt: boten la T1 på igjen,
solgte halve resten én gang til, og T1-salget manglet i resultatet.

Megleren sier ikke fra om at T1 er tatt. Posisjonen har bare mindre volum, og
målet kan både være borte og stå igjen: 22. desember 2026 solgte boten halve
SILVER #17806440, men stopp-endringene i samme sekund slo ikke inn.

Ekte EntryEngine og ExitEngine mot en liten megler som holder volum, stopp,
mål og handler. En omstart er nye objekter mot samme logg på disk.
"""

# pyright: reportAttributeAccessIssue=false
# (ctrader-open-api har ingen type-stubs; proto-klassene lages ved import.)

from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAExecutionEvent,
    ProtoOAReconcileRes,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOADeal, ProtoOAExecutionType

from bedrock.bot.config import BotConfig, ReloadableConfig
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
SENT = object()


class Broker:
    """Megleren: én posisjon med volum, stopp, mål og handler."""

    def __init__(self) -> None:
        self.bid = ENTRY
        self.volume = 0
        self.stop = self.target = 0.0
        self.trailing = False
        self.deals: list[Any] = []
        self.events: deque[Any] = deque()
        self.sales: list[int] = []  # volum per lukking boten har bedt om
        self.amends: list[dict[str, Any]] = []
        self.refuse_amends = False
        self._lookups: deque[Callable[[], None]] = deque()

    # ── kall fra boten ──────────────────────────────────────────
    def close_position(self, *, position_id: int, volume: int) -> object:
        self.sales.append(volume)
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
        if not self.refuse_amends:  # felt som mangler, fjernes hos megler
            self.stop, self.target = stop_loss or 0.0, take_profit or 0.0
            self.trailing = bool(trailing_stop_loss)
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
    def open(self, label: str) -> None:
        self.volume, self.label = VOLUME, label
        self.events.append(self._event(self._deal(VOLUME, ENTRY)))

    def sell(self, volume: int, price: float | None = None) -> None:
        """Lukk `volume` av kjøpsposisjonen: boten, brukeren eller stoppen."""
        price = self.bid if price is None else price
        self.volume -= volume
        deal = self._deal(volume, price, profit=(price - ENTRY) * volume / 100)
        self.events.append(self._event(deal))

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
        pos.trailingStopLoss = self.trailing
        pos.tradeData.symbolId = SID
        pos.tradeData.volume = self.volume
        pos.tradeData.tradeSide = 1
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
        deal.tradeSide = 1 if profit is None else 2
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

    def __init__(self, broker: Broker, config: ReloadableConfig, folder: Path) -> None:
        self.broker, self.config, self.folder = broker, config, folder
        self.states: list[TradeState] = []
        client = MagicMock()
        client.symbol_map = {"EURUSD": SID}
        client.symbol_digits = client.symbol_price_digits = {SID: 5}
        client.symbol_info = {SID: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
        client.last_bid, client.last_ask = {SID: broker.bid}, {SID: broker.bid + PIP}
        client.spread_history = {SID: deque([PIP] * 15, maxlen=20)}
        client.price_feed_sids = {}
        client.account_balance = 100_000.0
        client.close_position = broker.close_position
        client.amend_sl_tp = broker.amend_sl_tp
        client.request_position_deals = broker.request_position_deals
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
        )
        self.exit = ExitEngine(
            client=client,
            safety=safety,
            config=config,
            active_states=self.states,
            entry=self.entry,
            trade_log_path=log_path,
        )
        self.entry.set_manage_open_positions(self.exit.manage_open_positions)
        self.entry.on_symbols_ready(client)
        self.entry.ema9[SID] = [ENTRY]
        self.entry.atr14[SID] = [ATR]

    def restart(self) -> Bot:
        """Prosessen dør og starter igjen; første avstemming tar over."""
        self.broker.events.clear()
        fresh = Bot(self.broker, self.config, self.folder)
        fresh.reconcile()
        return fresh

    def reconcile(self) -> None:
        self.exit.on_reconcile(self.broker.reconcile())
        self.broker.answer_lookups()

    def buy(self, horizon: str = "SWING") -> TradeState:
        """Ordren fylles: stopp og mål festes, og linja i loggen skrives."""
        state = TradeState(
            signal_id=f"eurusd-buy-{horizon}".lower(),
            entry_price=ENTRY,
            stop_price=STOP,
            t1_price=T1 if horizon != "MAKRO" else 0.0,
            full_volume=VOLUME,
            direction="buy",
            instrument="EURUSD",
            symbol_id=SID,
            horizon=horizon,
            horizon_config={"exit_trail_atr_mult": {"fx": SWING_TRAIL, "gold": 4.0}},
            trail_active=horizon == "MAKRO",
            atr_d1=80 * PIP,
        )
        self.states.append(state)
        self.broker.stop, self.broker.target = STOP, state.t1_price
        self.broker.trailing = horizon == "MAKRO"
        self.broker.open(f"SE-{state.signal_id}")
        self.receive()
        assert state.phase == TradePhase.IN_TRADE
        return state

    def receive(self) -> None:
        """Meldingene megleren har sendt kommer fram."""
        while self.broker.events:
            self.exit.on_execution(self.broker.events.popleft())

    def candle(self, close: float) -> None:
        """Neste candle lukker på `close`, og svarene fra megler kommer."""
        self.broker.bid = close
        self.client.last_bid[SID], self.client.last_ask[SID] = close, close + PIP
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


@pytest.fixture
def config() -> ReloadableConfig:
    cfg = BotConfig().reloadable
    cfg.sizing.account_currency = "USD"  # estimat og fasit i samme valuta
    return cfg


@pytest.fixture
def bot(config: ReloadableConfig, tmp_path: Path) -> Bot:
    return Bot(Broker(), config, tmp_path)


def _take_t1(bot: Bot) -> None:
    bot.buy()
    bot.candle(T1 + 5 * PIP)
    assert bot.broker.sales == [VOLUME // 2]


# ─────────────────────────────────────────────────────────────
# Resten går videre som før omstarten
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("target_left", [False, True], ids=["mål-fjernet", "mål-står-igjen"])
def test_rest_after_t1_is_neither_sold_again_nor_given_a_target(
    bot: Bot, target_left: bool
) -> None:
    """T1 er tatt, og boten starter på nytt med kursen fortsatt over T1.
    Forventet: ingen flere salg, og resten står uten mål, med trailing. Det
    gjelder også når megleren aldri fjernet målet."""
    bot.broker.refuse_amends = target_left
    _take_t1(bot)
    bot.broker.refuse_amends = False
    assert (bot.broker.target > 0) is target_left

    fresh = bot.restart()
    fresh.candle(T1 + 8 * PIP)
    fresh.candle(T1 + 9 * PIP)

    assert fresh.broker.sales == [VOLUME // 2]
    assert fresh.broker.volume == VOLUME // 2
    assert (fresh.broker.target, fresh.broker.trailing) == (0.0, True)
    assert all(a["target"] is None for a in fresh.broker.amends)


def test_takeover_after_t1_does_not_touch_the_brokers_stop(bot: Bot) -> None:
    """Megleren trailer resten mens boten er nede. Forventet: overtakelsen
    sender ingen stoppendring. En endring uten trailing ville slått den av."""
    _take_t1(bot)
    before = len(bot.broker.amends)
    bot.broker.stop += 10 * PIP

    fresh = bot.restart()

    assert len(fresh.broker.amends) == before
    assert (fresh.broker.trailing, fresh.state.stop_price) == (True, fresh.broker.stop)


def test_rest_keeps_the_same_trail_distance_after_restart(bot: Bot) -> None:
    """Trail-avstanden kommer fra signalet (SWING: 3,5 x ATR), ikke fra
    reserveverdien i bot.yaml. Forventet: samme avstand før og etter
    omstart."""
    _take_t1(bot)
    bot.candle(T1 + 20 * PIP)
    assert bot.broker.stop == pytest.approx(T1 + 20 * PIP - SWING_TRAIL * ATR)

    fresh = bot.restart()
    fresh.candle(T1 + 40 * PIP)

    assert fresh.broker.stop == pytest.approx(T1 + 40 * PIP - SWING_TRAIL * ATR)


def test_break_even_is_kept_when_the_broker_refused_it_before_the_restart(bot: Bot) -> None:
    """Megleren avviste stopp-endringene ved T1, og boten starter på nytt før
    neste candle. Trailen er lengre enn veien til T1, som for SCALP i sølv.
    Forventet: resten får break-even på neste candle, som uten omstart."""
    wide = [T1 - ENTRY]
    bot.entry.atr14[SID] = wide
    bot.broker.refuse_amends = True
    _take_t1(bot)
    bot.broker.refuse_amends = False
    break_even = bot.state.stop_price
    assert bot.broker.stop == STOP < break_even

    fresh = bot.restart()
    fresh.entry.atr14[SID] = wide
    fresh.candle(T1 + 5 * PIP)

    assert fresh.broker.stop == pytest.approx(break_even)
    assert (fresh.broker.target, fresh.broker.trailing) == (0.0, True)


def test_missing_stop_after_t1_is_restored_without_target(bot: Bot) -> None:
    """Megleren har ingen stopp på resten. Forventet: stoppen fra loggen
    settes med trailing, og målet legges ikke på."""
    _take_t1(bot)
    bot.broker.stop, bot.broker.target, bot.broker.trailing = 0.0, 0.0, False

    fresh = bot.restart()

    assert fresh.broker.amends[-1] == {"stop": STOP, "target": None, "trailing": True}
    fresh.candle(T1 + 5 * PIP)
    assert fresh.broker.sales == [VOLUME // 2]


def test_log_line_has_what_a_restart_needs(bot: Bot) -> None:
    """Megleren sier bare hva som er igjen. Volumet ved åpning, trail-
    avstanden, T1-salget og beløpet må stå på linja."""
    _take_t1(bot)

    line = bot.line()
    assert (line["signal"]["volume"], line["signal"]["trail_atr_mult"]) == (VOLUME, SWING_TRAIL)
    (sale,) = line["partial_closes"]
    assert sale["volume"] == VOLUME // 2
    assert sale["close_price"] == pytest.approx(T1 + 5 * PIP)
    assert line["t1_sale"]["left"] == VOLUME // 2
    assert line["t1_sale"]["stop"] == pytest.approx(bot.broker.stop)
    assert sale["pnl"] == pytest.approx(bot.broker.result)
    assert line["result"] is None


# ─────────────────────────────────────────────────────────────
# T1-salget teller med i resultatet
# ─────────────────────────────────────────────────────────────


def test_result_includes_t1_sale_when_broker_stops_the_rest_after_restart(bot: Bot) -> None:
    """Megleren stopper ut resten etter en omstart. Forventet: loggen har
    summen av T1-salget og resten."""
    _take_t1(bot)
    fresh = bot.restart()

    fresh.broker.sell(VOLUME // 2, price=1.0880)
    fresh.receive()

    pnl = fresh.line()["pnl"]
    assert pnl["pnl_usd"] == pytest.approx(fresh.broker.result)
    assert pnl["pnl_real"] is True
    assert fresh.line()["result"] == "win"
    assert fresh.states == []


def test_result_includes_t1_sale_when_bot_closes_the_rest_after_restart(bot: Bot) -> None:
    """Kursen lukker forbi stoppen, og boten lukker resten selv."""
    _take_t1(bot)
    fresh = bot.restart()

    fresh.candle(fresh.broker.stop - 3 * PIP)

    assert fresh.broker.volume == 0
    pnl = fresh.line()["pnl"]
    assert pnl["pnl_usd"] == pytest.approx(fresh.broker.result)
    assert pnl["pnl_real"] is True


def test_two_restarts_do_not_count_the_t1_sale_twice(bot: Bot) -> None:
    _take_t1(bot)
    fresh = bot.restart().restart()

    fresh.broker.sell(VOLUME // 2, price=1.0880)
    fresh.receive()

    assert fresh.line()["pnl"]["pnl_usd"] == pytest.approx(fresh.broker.result)


@pytest.mark.parametrize("restart", [False, True], ids=["uten-omstart", "etter-omstart"])
def test_winner_whose_rest_stops_at_break_even_is_logged_as_a_win(bot: Bot, restart: bool) -> None:
    """Break-even-stoppen ligger litt på feil side av entry (spread og
    buffer), så resten går i et lite minus. Forventet: handelen er en vinner,
    og nivået sperres ikke som et tap."""
    _take_t1(bot)
    if restart:
        bot = bot.restart()

    bot.broker.sell(VOLUME // 2, price=ENTRY - 2 * PIP)
    bot.receive()

    line = bot.line()
    assert bot.broker.result > 0
    assert (line["result"], line["exit_reason"]) == ("win", "SL")
    assert bot.entry._lost_signal_ids == {}
    assert bot.safety.daily_loss == 0.0


def test_loss_without_t1_is_still_a_loss(bot: Bot) -> None:
    state = bot.buy()
    bot.broker.sell(VOLUME, price=STOP)
    bot.receive()

    assert (bot.line()["result"], bot.line()["exit_reason"]) == ("loss", "SL")
    assert list(bot.entry._lost_signal_ids) == [state.signal_id]


def test_kill_is_a_loss_even_when_the_t1_sale_made_money(bot: Bot) -> None:
    """KILL og GEO-SPIKE skal sperre nivået, uansett hva T1-salget ga."""
    _take_t1(bot)
    signal_id = bot.state.signal_id
    bot.state.kill_switch = True

    bot.candle(T1 + 5 * PIP)

    assert bot.broker.result > 0
    assert (bot.line()["result"], bot.line()["exit_reason"]) == ("loss", "KILL")
    assert list(bot.entry._lost_signal_ids) == [signal_id]


@pytest.mark.parametrize("restart", [False, True], ids=["uten-omstart", "etter-omstart"])
def test_rest_stopped_by_the_trail_close_to_t1_is_not_called_a_target_hit(
    bot: Bot, restart: bool
) -> None:
    """Trail-stoppen tar resten like ved T1. Forventet: årsak TRAIL. Målet
    var alt fjernet, og break-even er ikke stoppen megleren hadde."""
    _take_t1(bot)
    if restart:
        bot = bot.restart()
        bot.candle(T1 + 5 * PIP)
    stop = bot.broker.stop
    assert abs(stop - T1) < abs(stop - ENTRY)

    bot.broker.sell(VOLUME // 2, price=stop)
    bot.receive()

    assert bot.line()["exit_reason"] == "TRAIL"


def test_rest_that_is_gone_at_the_broker_is_booked_at_the_stop(bot: Bot) -> None:
    """Megleren har alt stoppet ut resten, men meldingen kom aldri fram.
    Boten får vite det når den prøver å flytte stoppen. Forventet: resten
    føres på stoppen megleren hadde, ikke på T1 eller break-even."""
    _take_t1(bot)
    stop = bot.broker.stop
    bot.broker.sell(VOLUME // 2, price=stop)
    bot.broker.events.clear()

    bot.exit.on_order_error(
        SimpleNamespace(
            errorCode="POSITION_NOT_FOUND",
            description=f"Position not found with id {POSITION_ID}",
            positionId=0,
            orderId=0,
        )
    )

    line = bot.line()
    assert (line["result"], line["exit_reason"]) == ("win", "SL")
    assert line["pnl"]["pnl_usd"] == pytest.approx(bot.broker.result, abs=0.01)
    assert bot.states == []


# ─────────────────────────────────────────────────────────────
# Salget rakk aldri loggen
# ─────────────────────────────────────────────────────────────


def _take_t1_but_lose_the_reply(bot: Bot) -> None:
    """Megleren selger, men forbindelsen ryker før meldingen kommer fram."""
    bot.buy()
    bot.broker.bid = T1 + 5 * PIP
    receive, bot.receive = bot.receive, lambda: bot.broker.events.clear()  # type: ignore[method-assign]
    bot.candle(T1 + 5 * PIP)
    bot.receive = receive  # type: ignore[method-assign]
    assert bot.broker.volume == VOLUME // 2


@pytest.mark.parametrize("restart", [False, True], ids=["uten-omstart", "etter-omstart"])
def test_t1_sale_the_bot_never_heard_about_is_booked_from_the_broker(
    bot: Bot, restart: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Forventet: resten selges ikke én gang til, og boten fører ikke et
    resultat den vet mangler noe. Linja står åpen til neste avstemming, som
    fører hele handelen med meglerens tall."""
    _take_t1_but_lose_the_reply(bot)
    if restart:
        bot = bot.restart()
        bot.candle(T1 + 8 * PIP)
    assert bot.broker.sales == [VOLUME // 2]

    with caplog.at_level(logging.WARNING, logger="bedrock.bot.exit"):
        bot.broker.sell(VOLUME // 2, price=1.0880)
        bot.receive()
    assert bot.states == []
    assert bot.line()["result"] is None
    assert any("[DELSALG]" in r.getMessage() for r in caplog.records)
    assert bot.entry._reentry_pause_blocking("EURUSD", "buy") is not None

    bot.reconcile()

    line = bot.line()
    assert line["result"] == "win"
    assert line["pnl"]["pnl_usd"] == pytest.approx(bot.broker.result)
    assert line["pnl"]["pnl_real"] is True


@pytest.mark.parametrize("restart", [False, True], ids=["uten-omstart", "etter-omstart"])
def test_reason_is_kept_when_the_amount_must_come_from_the_broker(bot: Bot, restart: bool) -> None:
    """Boten lukker selv resten (KILL), men mangler beløpet for et tidligere
    salg. Forventet: beløpet er meglerens, årsaken er botens, og nivået
    sperres som ved enhver KILL."""
    _take_t1_but_lose_the_reply(bot)
    if restart:
        bot = bot.restart()
    signal_id = bot.state.signal_id
    bot.state.kill_switch = True
    bot.candle(T1 - 20 * PIP)
    assert bot.broker.volume == 0
    assert bot.line()["result"] is None

    bot.reconcile()

    line = bot.line()
    assert (line["result"], line["exit_reason"]) == ("loss", "KILL")
    assert line["pnl"]["pnl_usd"] == pytest.approx(bot.broker.result)
    assert list(bot.entry._lost_signal_ids) == [signal_id]


def test_neither_the_t1_sale_nor_the_close_was_heard(bot: Bot) -> None:
    """Forbindelsen er nede både da T1 ble solgt og da trailen tok resten.
    Forventet: neste avstemming fører hele handelen med meglerens tall, og
    årsaken leses av kursen."""
    _take_t1_but_lose_the_reply(bot)
    bot.broker.sell(VOLUME // 2, price=ENTRY + 40 * PIP)
    bot.broker.events.clear()

    bot.reconcile()

    line = bot.line()
    assert bot.states == []
    assert (line["result"], line["exit_reason"]) == ("win", "TRAIL")
    assert line["pnl"]["pnl_usd"] == pytest.approx(bot.broker.result)
    assert line["pnl"]["pnl_real"] is True


def test_connection_lost_in_the_same_second_as_the_t1_sale(bot: Bot) -> None:
    """Salget ble utført, men verken svaret eller stopp-endringene kom fram:
    målet står hos megler, og loggen har ikke noe beløp. Får ikke boten
    kontakt igjen, starter den seg selv på nytt. Forventet: ett T1-salg,
    resten med break-even og trailing, og resultatet fra megler."""
    bot.broker.refuse_amends = True
    _take_t1_but_lose_the_reply(bot)
    bot.broker.refuse_amends = False
    stop = bot.state.stop_price
    assert (bot.broker.target, bot.broker.stop) == (T1, STOP)

    fresh = bot.restart()
    assert fresh.state.stop_price >= stop
    fresh.candle(T1 + 5 * PIP)
    assert fresh.broker.sales == [VOLUME // 2]
    assert (fresh.broker.target, fresh.broker.trailing) == (0.0, True)
    assert fresh.broker.stop >= stop

    fresh.broker.sell(VOLUME // 2, price=1.0880)
    fresh.receive()
    fresh.reconcile()
    assert fresh.line()["pnl"]["pnl_usd"] == pytest.approx(fresh.broker.result)


def test_t1_sale_that_never_reached_the_broker_is_sold_after_restart(bot: Bot) -> None:
    """Forbindelsen var død da T1-salget ble sendt, så megleren har hele
    volumet. Forventet: merket i loggen leses ikke som et salg, og T1 selges
    på neste candle."""
    bot.buy()
    bot.client.close_position = lambda **_: SENT
    bot.broker.refuse_amends = True
    bot.candle(T1 + 5 * PIP)
    bot.broker.refuse_amends = False
    assert bot.broker.volume == VOLUME

    fresh = bot.restart()
    assert fresh.state.t1_price_reached is False
    fresh.candle(T1 + 5 * PIP)
    assert fresh.broker.sales == [VOLUME // 2]


def _lose_with_an_unseen_sale(bot: Bot) -> TradeState:
    """2000 av 8000 selges for hånd uten at boten får vite det, og så tar
    stoppen resten. Boten har bare beløpet for de 6000 siste."""
    state = bot.buy()
    bot.broker.sell(VOLUME // 4)
    bot.broker.events.clear()
    return state


def _stop_out(bot: Bot) -> None:
    bot.broker.sell(bot.broker.volume, price=STOP)
    bot.receive()


@pytest.mark.parametrize(
    "why", ["rutinen er av", "to linjer", "for gammel", "linja mangler", "linja uten position_id"]
)
def test_loss_counts_even_when_the_brokers_amount_cannot_be_fetched(bot: Bot, why: str) -> None:
    """Rutinen som henter meglerens beløp, tar ikke alle posisjoner.
    Forventet: da føres det boten vet, så tapet teller i daglig tap og nivået
    sperres. Uten det ville tapet aldri telt noe sted."""
    state = _lose_with_an_unseen_sale(bot)
    line = bot.line()
    lines = {
        "rutinen er av": [line],
        "to linjer": [line, {**line, "result": "loss"}],
        "for gammel": [{**line, "timestamp": "2020-01-01 10:00 UTC"}],
        "linja mangler": [],
        "linja uten position_id": [{**line, "signal": {**line["signal"], "position_id": None}}],
    }[why]
    log_path = bot.folder / "signal_log.json"
    log_path.write_text(json.dumps({"entries": lines}), encoding="utf-8")
    bot.config.orphan_close.enabled = why != "rutinen er av"

    _stop_out(bot)
    bot.reconcile()

    seen_by_bot = (ENTRY - STOP) * (VOLUME - VOLUME // 4) / 100
    assert bot.safety.daily_loss == pytest.approx(seen_by_bot)
    assert list(bot.entry._lost_signal_ids) == [state.signal_id]
    for logged in json.loads(log_path.read_text(encoding="utf-8"))["entries"][:1]:
        assert (logged["result"], logged["exit_reason"]) == ("loss", "SL")


@pytest.mark.parametrize("answers", [False, True], ids=["svarer-aldri", "svarer-til-slutt"])
def test_loss_counts_exactly_once_when_the_broker_is_slow_to_answer(
    bot: Bot, answers: bool
) -> None:
    """Oppslaget hos megler feiler. Forventet: svarer megleren ved et senere
    forsøk, gjelder dens beløp. Gir boten opp, føres det den vet. I begge
    tilfeller teller tapet én gang."""
    state = _lose_with_an_unseen_sale(bot)
    _stop_out(bot)
    assert bot.line()["result"] is None
    lookup = bot.client.request_position_deals
    attempts = bot.config.orphan_close.max_lookup_attempts

    bot.client.request_position_deals = lambda pid, start, end, on_result: on_result(pid, None)
    for _ in range(attempts - 1):
        bot.reconcile()
    assert (bot.line()["result"], bot.safety.daily_loss) == (None, 0.0)
    if answers:
        bot.client.request_position_deals = lookup
    bot.reconcile()
    bot.reconcile()

    line = bot.line()
    lost = (ENTRY - STOP) * (VOLUME - VOLUME // 4) / 100
    assert (line["result"], line["exit_reason"]) == ("loss", "SL")
    assert line["pnl"]["pnl_usd"] == pytest.approx(-lost)
    assert bot.safety.daily_loss == pytest.approx(lost)
    assert list(bot.entry._lost_signal_ids) == [state.signal_id]


def _make_old(line: dict[str, Any]) -> None:
    """Linja slik boten skrev den før denne rettingen: bare lots."""
    line.pop("partial_closes", None)
    line.pop("t1_sale", None)
    del line["signal"]["volume"], line["signal"]["trail_atr_mult"]


def test_line_from_before_the_volume_was_logged_is_not_sold_again(bot: Bot) -> None:
    """T1 er solgt av gammel kode. Lots på linja er dobbelt så mye som
    megleren har igjen. Forventet: ikke solgt igjen, trailing med
    reserveverdien fra bot.yaml, og hele resultatet fra megler."""
    _take_t1(bot)
    bot.rewrite_line(_make_old)

    fresh = bot.restart()
    fresh.candle(T1 + 40 * PIP)
    assert fresh.broker.sales == [VOLUME // 2]
    assert (fresh.broker.target, fresh.broker.trailing) == (0.0, True)
    assert fresh.broker.stop == pytest.approx(T1 + 40 * PIP - FALLBACK_TRAIL * ATR)

    fresh.broker.sell(VOLUME // 2, price=1.0880)
    fresh.receive()
    fresh.reconcile()
    assert fresh.line()["pnl"]["pnl_usd"] == pytest.approx(fresh.broker.result)


@pytest.mark.parametrize("volume", [VOLUME, 7600], ids=["eksakt", "lots-rundet-opp"])
def test_old_line_with_nothing_sold_gets_its_lost_target_back(bot: Bot, volume: int) -> None:
    """Lots på linja har to desimaler, så 0,076 står som 0,08. Forventet:
    avrundingen leses ikke som et salg, og målet legges på igjen."""
    bot.buy()
    bot.rewrite_line(_make_old)
    bot.broker.volume, bot.broker.target = volume, 0.0

    fresh = bot.restart()

    assert fresh.broker.target == pytest.approx(T1)
    assert fresh.state.t1_price_reached is False


def _restart_before_the_symbol_details(bot: Bot) -> Bot:
    """Avstemmingen kommer før symboldetaljene, så lots på en gammel linje
    kan ikke regnes om til volum."""
    bot.broker.events.clear()
    fresh = Bot(bot.broker, bot.config, bot.folder)
    details, fresh.client.symbol_info = fresh.client.symbol_info, {}
    fresh.reconcile()
    fresh.client.symbol_info = details
    return fresh


@pytest.mark.parametrize("target", [0.0, T1], ids=["mål-borte", "mål-står"])
def test_unknown_volume_is_only_read_as_t1_when_the_target_is_gone(bot: Bot, target: float) -> None:
    """Forventet: uten mål er T1 den vanlige forklaringen, med mål er
    ingenting tatt."""
    bot.buy()
    bot.rewrite_line(_make_old)
    bot.broker.target = target

    fresh = _restart_before_the_symbol_details(bot)

    assert fresh.state.t1_price_reached is (target == 0.0)
    assert fresh.broker.target == target


@pytest.mark.parametrize("marked", [False, True], ids=["målet-borte", "merket-og-målet-står"])
def test_old_line_and_a_t1_sale_nobody_recorded_is_not_sold_again(bot: Bot, marked: bool) -> None:
    """Alt på én gang: gammel linje, T1 solgt uten at meldingen kom fram, og
    symboldetaljene mangler ved omstart. Forventet: ett T1-salg, og hele
    resultatet fra megler."""
    bot.broker.refuse_amends = marked
    _take_t1_but_lose_the_reply(bot)
    bot.broker.refuse_amends = False
    mark = bot.line()["t1_sale"]
    bot.rewrite_line(_make_old)
    if marked:
        bot.rewrite_line(lambda line: line.update(t1_sale=mark))

    fresh = _restart_before_the_symbol_details(bot)
    fresh.candle(T1 + 8 * PIP)
    assert fresh.broker.sales == [VOLUME // 2]

    fresh.broker.sell(VOLUME // 2, price=1.0880)
    fresh.receive()
    fresh.reconcile()
    assert fresh.line()["pnl"]["pnl_usd"] == pytest.approx(fresh.broker.result)


# ─────────────────────────────────────────────────────────────
# Når T1 IKKE er tatt
# ─────────────────────────────────────────────────────────────


def test_lost_target_is_still_put_back_when_nothing_is_sold(bot: Bot) -> None:
    """Hele volumet står, men megleren har mistet målet. Forventet: målet
    legges på igjen, og T1 selger halvparten som planlagt."""
    bot.buy()
    bot.broker.target = 0.0

    fresh = bot.restart()

    assert fresh.broker.target == pytest.approx(T1)
    assert fresh.state.t1_price_reached is False
    fresh.candle(T1 + 5 * PIP)
    assert fresh.broker.sales == [VOLUME // 2]


@pytest.mark.parametrize("target_lost", [False, True], ids=["mål-står", "mål-mistet"])
def test_manual_partial_sale_before_t1_is_not_taken_for_t1(bot: Bot, target_lost: bool) -> None:
    """Brukeren selger en fjerdedel for hånd i cTrader før T1. Forventet:
    T1 gjelder fortsatt etter omstart, og salget teller med i resultatet."""
    bot.buy()
    bot.broker.bid = ENTRY + 20 * PIP
    bot.broker.sell(VOLUME // 4)
    bot.receive()
    if target_lost:
        bot.broker.target = 0.0

    fresh = bot.restart()
    assert fresh.broker.target == pytest.approx(T1)
    assert fresh.state.t1_price_reached is False
    fresh.candle(T1 + 5 * PIP)
    assert fresh.broker.sales == [3000]  # halvparten av de 6000 som var igjen

    fresh.broker.sell(fresh.broker.volume, price=1.0880)
    fresh.receive()
    assert fresh.line()["pnl"]["pnl_usd"] == pytest.approx(fresh.broker.result)


def test_manual_sale_while_the_bot_was_down_is_not_taken_for_t1(bot: Bot) -> None:
    """Megleren har mindre igjen enn linja sier, men målet står. Forventet:
    T1 gjelder fortsatt, og resultatet hentes fra megler fordi boten ikke har
    beløpet for salget."""
    bot.buy()
    bot.broker.bid = ENTRY + 20 * PIP
    bot.broker.sell(VOLUME // 4)

    fresh = bot.restart()
    assert fresh.state.t1_price_reached is False
    assert fresh.broker.target == pytest.approx(T1)
    fresh.candle(T1 + 5 * PIP)
    assert fresh.broker.sales == [3000]

    fresh.broker.sell(fresh.broker.volume, price=1.0880)
    fresh.receive()
    fresh.reconcile()
    assert fresh.line()["pnl"]["pnl_usd"] == pytest.approx(fresh.broker.result)


def test_manual_sale_while_running_is_subtracted_from_what_the_bot_sells(bot: Bot) -> None:
    """Brukeren selger 2000 av 8000 mens boten går. Forventet: T1 selger
    halvparten av de 6000 som er igjen, og boten ber aldri om å lukke mer enn
    megleren har."""
    bot.buy()
    bot.broker.bid = ENTRY + 20 * PIP
    bot.broker.sell(VOLUME // 4)
    bot.receive()

    bot.candle(T1 + 5 * PIP)
    bot.candle(bot.broker.stop - 3 * PIP)

    assert bot.broker.sales == [3000, 3000]
    assert bot.broker.volume == 0
    assert bot.line()["pnl"]["pnl_usd"] == pytest.approx(bot.broker.result)


def test_manual_sale_during_a_lost_connection_is_seen_at_the_next_reconcile(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Brukeren selger 2000 fra mobilen mens forbindelsen er nede. Forventet:
    boten bruker volumet megleren oppgir, så den aldri ber om å lukke mer enn
    megleren har, og resultatet er meglerens."""
    bot.buy()
    bot.broker.bid = ENTRY + 20 * PIP
    bot.broker.sell(VOLUME // 4)
    bot.broker.events.clear()

    with caplog.at_level(logging.WARNING, logger="bedrock.bot.exit"):
        bot.reconcile()
        bot.reconcile()
    told = [r for r in caplog.records if "megler har volum 6000" in r.getMessage()]
    assert len(told) == 1

    bot.candle(T1 + 5 * PIP)
    bot.candle(bot.broker.stop - 3 * PIP)
    assert bot.broker.sales == [3000, 3000]
    assert bot.broker.volume == 0

    bot.reconcile()
    assert bot.line()["pnl"]["pnl_usd"] == pytest.approx(bot.broker.result)


def test_reconcile_while_a_sale_is_on_its_way_does_not_change_the_volume(bot: Bot) -> None:
    """Svaret på avstemmingen ble laget rett før T1-salget ble utført, så
    megleren oppgir hele volumet. Forventet: boten holder på halvparten."""
    bot.buy()
    before_the_sale = bot.broker.reconcile()
    bot.candle(T1 + 5 * PIP)

    bot.exit.on_reconcile(before_the_sale)

    assert bot.state.remaining_volume == VOLUME // 2


def test_earlier_trade_on_the_same_signal_does_not_make_the_new_one_t1_sold(bot: Bot) -> None:
    """Signal-id gjenbrukes. Loggen har bare den forrige handelen, som tok T1.
    Forventet: den nye posisjonen arver ikke salget eller volumet."""
    _take_t1(bot)
    bot.rewrite_line(lambda line: line["signal"].update(position_id=POSITION_ID - 1))
    bot.broker.volume, bot.broker.target = VOLUME, T1

    fresh = Bot(bot.broker, bot.config, bot.folder)
    fresh.reconcile()

    state = fresh.state
    assert (state.t1_price_reached, state.trail_active) == (False, False)
    assert (state.full_volume, state.booked_volume) == (VOLUME, 0)


def test_the_positions_own_line_is_read_when_the_signal_has_a_newer_one(bot: Bot) -> None:
    """Loggen har en nyere linje med samme signal-id, for en annen posisjon.
    Forventet: T1-salget leses fra posisjonens egen linje."""
    _take_t1(bot)
    path = bot.folder / "signal_log.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    own = data["entries"][0]
    newer = {
        "result": "loss",
        "signal": {**own["signal"], "position_id": POSITION_ID + 1},
    }
    path.write_text(json.dumps({"entries": [newer, own]}), encoding="utf-8")

    fresh = Bot(bot.broker, bot.config, bot.folder)
    fresh.reconcile()

    state = fresh.state
    assert (state.t1_price_reached, state.trail_active) == (True, True)
    assert (state.full_volume, state.booked_volume) == (VOLUME, VOLUME // 2)


def test_line_that_is_already_closed_does_not_count_the_t1_sale_twice(bot: Bot) -> None:
    """Linja er ført som lukket, men megleren har fortsatt resten. Forventet:
    resten er en rest etter T1, og beløpet på den lukkede linja regnes ikke
    med én gang til."""
    _take_t1(bot)
    bot.rewrite_line(lambda line: line.update(result="win", exit_reason="TRAIL"))

    fresh = Bot(bot.broker, bot.config, bot.folder)
    fresh.reconcile()

    state = fresh.state
    assert (state.t1_price_reached, state.trail_active) == (True, True)
    assert (state.full_volume, state.booked_volume) == (VOLUME // 2, 0)
    assert not hasattr(state, "_real_pnl")


@pytest.mark.parametrize("restart_first", [False, True], ids=["uten-omstart", "etter-omstart"])
def test_makro_partial_sale_counts_after_restart(bot: Bot, restart_first: bool) -> None:
    """MAKRO har ingen T1. Et salg for hånd skal likevel med i resultatet, og
    posisjonen styres videre som MAKRO."""
    bot.buy("MAKRO")
    if restart_first:
        bot = bot.restart()
    bot.broker.bid = ENTRY + 50 * PIP
    bot.broker.sell(VOLUME // 2)
    bot.receive()
    assert [sale["volume"] for sale in bot.line()["partial_closes"]] == [VOLUME // 2]
    assert "t1_sale" not in bot.line()

    fresh = bot.restart()
    assert (fresh.state.horizon, fresh.state.trail_active) == ("MAKRO", True)
    fresh.broker.sell(VOLUME // 2, price=1.0820)
    fresh.receive()

    pnl = fresh.line()["pnl"]
    assert pnl["pnl_usd"] == pytest.approx(fresh.broker.result)
    assert pnl["pnl_real"] is True


# ─────────────────────────────────────────────────────────────
# Fredag kveld etter T1
# ─────────────────────────────────────────────────────────────


def _friday_evening(bot: Bot) -> None:
    bot.exit._weekend_action = lambda: {"close_scalp": False, "tighten_sl": True}  # type: ignore[method-assign]


@pytest.mark.parametrize("restart", [False, True], ids=["uten-omstart", "etter-omstart"])
def test_weekend_stop_never_moves_the_stop_back_after_t1(bot: Bot, restart: bool) -> None:
    """Trail-stoppen står nærmere kursen enn helge-stoppen. Forventet: ingen
    endring sendt fredag kveld flytter stoppen bakover eller slår av
    trailingen, heller ikke for et øyeblikk."""
    _take_t1(bot)
    bot.candle(T1 + 60 * PIP)
    trail = bot.broker.stop
    if restart:
        bot = bot.restart()
    _friday_evening(bot)
    before = len(bot.broker.amends)

    bot.candle(T1 + 60 * PIP)

    sent = bot.broker.amends[before:]
    assert sent
    assert all(a["stop"] >= trail and a["trailing"] is True for a in sent), sent


def test_weekend_stop_that_is_tighter_keeps_the_trailing(bot: Bot) -> None:
    """Helge-stoppen er strammere enn trailen (stor intradag-ATR). Forventet:
    den settes, og trailingen hos megler fortsetter."""
    bot.entry.atr14[SID] = [80 * PIP]
    _take_t1(bot)
    _friday_evening(bot)
    before = len(bot.broker.amends)

    bot.candle(T1 + 60 * PIP)

    weekend = T1 + 60 * PIP - bot.config.weekend.sl_atr_mult * 80 * PIP
    sent = bot.broker.amends[before:]
    assert sent[0]["stop"] == pytest.approx(weekend)
    assert all(a["trailing"] is True for a in sent)


def test_weekend_stop_before_t1_is_unchanged(bot: Bot) -> None:
    """Før T1: strammere stopp med målet på, uten trailing — som før."""
    bot.buy()
    _friday_evening(bot)

    bot.candle(ENTRY + 60 * PIP)

    weekend = ENTRY + 60 * PIP - bot.config.weekend.sl_atr_mult * 80 * PIP
    assert bot.broker.amends[-1] == {
        "stop": pytest.approx(weekend),
        "target": pytest.approx(T1),
        "trailing": None,
    }
