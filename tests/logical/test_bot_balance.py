# pyright: reportAttributeAccessIssue=false
"""Logiske tester: boten regner av saldoen megler har nå.

Fram til 2026-12-30 ble saldoen bare lest ved innlogging. GBPUSD 29. desember
ble derfor regnet av 435 266 kroner, enda GOLD hadde lukket med 13 955 i
gevinst to timer før.

Den ekte klienten snakker med en falsk megler (ctrader_fakes.py), og den ekte
EntryEngine regner ut ordrene.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoHeartbeatEvent
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAmendPositionSLTPReq,
    ProtoOAExecutionEvent,
    ProtoOANewOrderReq,
    ProtoOAReconcileReq,
    ProtoOASubscribeSpotsReq,
    ProtoOASymbolsListReq,
    ProtoOATraderReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType
from twisted.internet.error import ConnectionDone

from bedrock.bot.config import BotConfig
from bedrock.bot.entry import EntryEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState
from tests.unit.bot.ctrader_fakes import (
    ACCOUNT_ID,
    Rig,
    build_rig,
    capture_bot_log,
    log_lines,
)

AT_LOGIN = 435_266.14
AFTER_THE_WIN = 449_220.82
RECONCILE_EVERY = 900


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Rig:
    """Innlogget bot der oppstarten er ferdig."""
    capture_bot_log(caplog)
    r = build_rig(monkeypatch)
    r.broker.balance = AT_LOGIN
    r.login()
    caplog.clear()
    return r


# ── meldinger fra megler ─────────────────────────────────────


def _execution(kind: str) -> Any:
    event = ProtoOAExecutionEvent()
    event.ctidTraderAccountId = ACCOUNT_ID
    event.executionType = ProtoOAExecutionType.Value(kind)
    return event


def _opened() -> Any:
    event = _execution("ORDER_FILLED")
    deal = event.deal
    deal.dealId = deal.orderId = deal.positionId = deal.symbolId = 1
    deal.volume = deal.filledVolume = 1000
    deal.createTimestamp = deal.executionTimestamp = 0
    deal.tradeSide, deal.dealStatus = 1, 2
    return event


def _closed() -> Any:
    event = _opened()
    detail = event.deal.closePositionDetail
    detail.entryPrice = 1.08
    detail.grossProfit = detail.swap = detail.commission = detail.balance = 0
    return event


def _half_sold() -> Any:
    """Som ved T1: en del er solgt, og posisjonen er fortsatt åpen."""
    event = _closed()
    position = event.position
    position.positionId = position.positionStatus = 1
    position.swap = 0
    position.tradeData.symbolId = position.tradeData.volume = position.tradeData.tradeSide = 1
    return event


def _withdrawn() -> Any:
    event = _execution("DEPOSIT_WITHDRAW")
    operation = event.depositWithdraw
    operation.operationType = operation.balanceHistoryId = 1
    operation.balance = operation.delta = operation.changeBalanceTimestamp = 0
    return event


def _receive(rig: Rig, message: Any) -> None:
    """Meldingen kommer fram, og boten får svar på det den spør om. Biblioteket
    sender bare én gang i sekundet, så det tar litt over ett."""
    rig.transport.deliver(message)
    rig.run(3)


# ── ordrene ──────────────────────────────────────────────────


class Trader:
    """Den ekte ordrebyggingen på den innloggede klienten."""

    def __init__(self, rig: Rig, folder: Path) -> None:
        self.rig = rig
        self.symbol_id = rig.bot.symbol_map["EURUSD"]
        rig.bot.symbol_info[self.symbol_id] = {
            "lot_size": 100_000,
            "min_volume": 1000,
            "step_volume": 1000,
        }
        config = BotConfig().reloadable
        config.sizing.account_currency = "USD"  # ingen valutakurs å hente
        self.safety = SafetyMonitor(state_path=folder / "daily.json")
        self.states: list[TradeState] = []
        self.engine = EntryEngine(
            client=rig.bot,
            safety=self.safety,
            config=config,
            active_states=self.states,
            stats_path=folder / "stats.json",
            trade_log_path=folder / "signal_log.json",
        )

    def order(self) -> int | None:
        """Volumet i ordren megler får for det samme signalet. None: ingen."""
        self.states.clear()
        state = TradeState(
            signal_id="eurusd-1",
            symbol_id=self.symbol_id,
            instrument="EURUSD",
            direction="buy",
            stop_price=1.0831,
            t1_price=1.0911,
            phase=TradePhase.AWAITING_CONFIRMATION,
        )
        self.states.append(state)
        signal = {
            "id": state.signal_id,
            "instrument": state.instrument,
            "direction": state.direction,
            "alert_level": 1.0850,
            "stop": state.stop_price,
            "t1": state.t1_price,
            "horizon": "SWING",
            "grade": "A",
        }
        candle = Candle(1.085, 1.0852, 1.0848, 1.0851, 1, datetime.now(timezone.utc))
        before = len(self.rig.broker.of_kind(ProtoOANewOrderReq))
        self.engine._execute_trade_impl(signal, state, candle)
        self.rig.run(3)
        orders = self.rig.broker.of_kind(ProtoOANewOrderReq)[before:]
        return orders[0].payload.volume if orders else None


def test_next_order_is_sized_from_the_balance_after_a_win(rig: Rig, tmp_path: Path) -> None:
    """Som GOLD og GBPUSD 29. desember."""
    trader = Trader(rig, tmp_path)
    before = trader.order()

    rig.broker.balance = AFTER_THE_WIN
    _receive(rig, _closed())
    after = trader.order()

    assert before is not None and after is not None
    assert after / before == pytest.approx(AFTER_THE_WIN / AT_LOGIN, rel=1e-4)


def test_daily_loss_limit_follows_the_balance_down(rig: Rig, tmp_path: Path) -> None:
    """Et tap på 5000 er under grensen på 2 %, helt til det meste av saldoen
    er tatt ut."""
    trader = Trader(rig, tmp_path)
    trader.safety.add_loss(5000)
    assert trader.order() is not None

    rig.broker.balance = 200_000.0
    _receive(rig, _withdrawn())

    assert trader.order() is None


# ── når boten spør ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("message", "questions"),
    [(_closed(), 1), (_withdrawn(), 1), (_opened(), 0), (_execution("ORDER_ACCEPTED"), 0)],
    ids=["lukket", "uttak", "åpnet", "ordre mottatt"],
)
def test_bot_asks_only_after_messages_that_change_the_balance(
    rig: Rig, message: Any, questions: int
) -> None:
    before = len(rig.broker.of_kind(ProtoOATraderReq))

    _receive(rig, message)

    assert len(rig.broker.of_kind(ProtoOATraderReq)) - before == questions


def test_both_the_half_sale_and_the_rest_update_the_balance(rig: Rig) -> None:
    for message, balance in ((_half_sold(), 438_293.04), (_closed(), 441_980.57)):
        rig.broker.balance = balance
        _receive(rig, message)
        assert rig.bot.account_balance == balance


def test_close_the_bot_never_heard_of_is_caught_by_the_next_reconcile(rig: Rig) -> None:
    rig.broker.balance = AFTER_THE_WIN
    rig.run(RECONCILE_EVERY)

    assert rig.bot.account_balance == AFTER_THE_WIN


def test_refused_question_keeps_the_balance_and_is_asked_again(rig: Rig) -> None:
    rig.broker.balance = AFTER_THE_WIN
    rig.broker.reject_once[ProtoOATraderReq] = ("REQUEST_FREQUENCY_EXCEEDED", "for mange")
    _receive(rig, _closed())
    assert rig.bot.account_balance == AT_LOGIN

    rig.run(RECONCILE_EVERY)

    assert rig.bot.account_balance == AFTER_THE_WIN


def test_stop_sent_after_a_reconcile_goes_out_before_the_question(rig: Rig) -> None:
    """Biblioteket sender høyst fem meldinger i sekundet, i den rekkefølgen de
    kom. En stopp som mangler hos megler, skal ikke vente på saldoen."""
    rig.bot._callbacks.on_reconcile = lambda _res: rig.bot.amend_sl_tp(
        position_id=1, stop_loss=1.08
    )
    before = len(rig.broker.received)

    rig.bot.send_reconcile()
    rig.run(3)

    sent = [r.kind for r in rig.broker.received[before:] if r.kind != ProtoHeartbeatEvent.__name__]
    assert sent == [
        ProtoOAReconcileReq.__name__,
        ProtoOAAmendPositionSLTPReq.__name__,
        ProtoOATraderReq.__name__,
    ]


@pytest.mark.parametrize("callback", ["on_execution", "on_reconcile"])
def test_bot_asks_even_when_handling_the_message_fails(rig: Rig, callback: str) -> None:
    def _fail(_message: Any) -> None:
        raise RuntimeError("feil i exit-motoren (test)")

    setattr(rig.bot._callbacks, callback, _fail)
    rig.broker.balance = AFTER_THE_WIN

    if callback == "on_execution":
        _receive(rig, _closed())
    else:
        rig.run(RECONCILE_EVERY)

    assert rig.bot.account_balance == AFTER_THE_WIN


# ── svaret ───────────────────────────────────────────────────


def test_answer_does_not_start_the_login_over(rig: Rig) -> None:
    """Ved innlogging fører svaret videre til symbolene. Gjorde det det hver
    gang, ville boten abonnert på alle kursene på nytt etter hver lukking."""
    before = len(rig.broker.received)

    rig.transport.deliver(_closed())
    rig.run(60)

    kinds = {r.kind for r in rig.broker.received[before:]}
    assert ProtoOATraderReq.__name__ in kinds
    assert not kinds & {ProtoOASymbolsListReq.__name__, ProtoOASubscribeSpotsReq.__name__}


def test_close_and_reconcile_during_login_give_one_symbol_list(rig: Rig) -> None:
    """Begge deler kan treffe midt i en ny innlogging. Da kommer det flere svar
    om saldoen, og bare det første fører videre til symbolene."""
    rig.transport.lost(ConnectionDone())
    rig.broker.balance = AFTER_THE_WIN
    rig.run_until(lambda: rig.bot._account_authed, timeout=60, step=0.05)
    rig.transport.deliver(_closed())
    rig.bot.send_reconcile()
    rig.run(20)

    conn = rig.transport.number
    assert conn == 2
    assert len(rig.broker.of_kind(ProtoOATraderReq, conn=conn)) >= 3
    assert len(rig.broker.of_kind(ProtoOASymbolsListReq, conn=conn)) == 1
    assert rig.bot.account_balance == AFTER_THE_WIN


def test_balance_is_logged_at_login_and_when_it_changes_not_every_quarter(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.run(2 * RECONCILE_EVERY)
    assert log_lines(caplog, "[KONTO]") == []

    rig.broker.balance = AFTER_THE_WIN
    rig.run(2 * RECONCILE_EVERY)
    assert log_lines(caplog, "[KONTO]", level=logging.INFO) == ["[KONTO] Balanse: 449220.82"]

    rig.transport.lost(ConnectionDone())
    rig.run(60)
    assert len(log_lines(caplog, "[KONTO]")) == 2
