# pyright: reportAttributeAccessIssue=false
"""Logiske tester: en melding fra boten kommer fram på forbindelsen den ble sendt
på, og bare der.

Fram til 2026-12-30 valgte biblioteket id-en til meldingene. Det brukte
minneadresser, og en adresse deles ut på nytt når objektet som hadde den er borte.
Da kunne en ny melding bli tatt for besvart og kastet uten spor, og en gammel bli
sendt på neste forbindelse, før innloggingen.

Hvilken adresse som deles ut, er tilfeldig. `same_address` lar biblioteket få den
samme igjen. Den ekte klienten og det ekte biblioteket snakker med en falsk megler
(ctrader_fakes.py).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import ctrader_open_api.client as library
import pytest
from ctrader_open_api import TcpProtocol
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoHeartbeatEvent, ProtoMessage
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAmendPositionSLTPReq,
    ProtoOAClosePositionReq,
    ProtoOANewOrderReq,
)
from twisted.internet.error import ConnectionDone

from tests.unit.bot.ctrader_fakes import Rig, build_rig, closed, half_sold, opened


@pytest.fixture
def same_address(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Biblioteket får den samme adressen hver gang det spør om en."""

    def _hand_out(address: str) -> None:
        monkeypatch.setattr(library, "id", lambda _object: int(address), raising=False)

    return _hand_out


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    r = build_rig(monkeypatch)
    r.login()
    return r


def _stops_received(rig: Rig) -> list[float]:
    return [r.payload.stopLoss for r in rig.broker.of_kind(ProtoOAAmendPositionSLTPReq)]


@pytest.mark.parametrize("sale", [closed(), half_sold()], ids=["hele", "halve"])
def test_balance_is_asked_for_after_a_sale_the_bot_ordered(
    rig: Rig, same_address: Callable[[str], None], sale: Any
) -> None:
    """Megler svarer to ganger, og boten spør om saldoen etter det andre svaret."""
    rig.broker.follow_up[ProtoOAClosePositionReq] = sale
    rig.broker.balance = 449_220.82
    same_address("4711")

    rig.bot.close_position(position_id=1, volume=1000)
    rig.run(5)

    assert rig.bot.account_balance == 449_220.82


def test_stop_sent_when_the_order_fills_reaches_the_broker(
    rig: Rig, same_address: Callable[[str], None]
) -> None:
    def _send_stop(event: Any) -> None:
        if event.HasField("deal"):
            rig.bot.amend_sl_tp(position_id=1, stop_loss=1.0831)

    rig.bot._callbacks.on_execution = _send_stop
    rig.broker.follow_up[ProtoOANewOrderReq] = opened()
    same_address("4711")

    rig.bot.send_new_order(symbol_id=1, trade_side="BUY", volume=1000)
    rig.run(5)

    assert _stops_received(rig) == [1.0831]


def test_stop_for_another_trade_sent_between_the_answers_reaches_the_broker(
    rig: Rig, same_address: Callable[[str], None]
) -> None:
    """Det første svaret gjør adressen ledig, og det andre har fortsatt den gamle id-en."""
    answers: list[Any] = []
    rig.bot._callbacks.on_execution = answers.append
    rig.broker.latency = 0.4
    rig.broker.follow_up[ProtoOANewOrderReq] = opened()
    same_address("4711")

    rig.bot.send_new_order(symbol_id=1, trade_side="BUY", volume=1000)
    rig.run_until(lambda: len(answers) == 1, timeout=5, step=0.1)
    rig.bot.amend_sl_tp(position_id=2, stop_loss=1.25)
    rig.run(5)

    assert _stops_received(rig) == [1.25]


def test_messages_left_when_the_connection_dropped_are_not_sent_on_the_next(
    monkeypatch: pytest.MonkeyPatch, same_address: Callable[[str], None]
) -> None:
    """Biblioteket beholder køen når forbindelsen faller, og etter et halvt minutt er
    adressene til meldingene i den ledige igjen. Fikk innloggingen en av dem, gikk den
    gamle meldingen ut først, og avslaget på den ble tatt for svaret på innloggingen."""
    rig = build_rig(monkeypatch)
    rig.login(settle=False)
    rig.run(5)
    left = [ProtoMessage.FromString(data).clientMsgId for _, data in TcpProtocol._send_queue]
    assert left

    rig.endpoint.mode = "refuse"
    rig.transport.lost(ConnectionDone())
    rig.run(40)
    rig.endpoint.mode = "accept"
    same_address(left[-1])
    rig.run(60)

    assert rig.transport.number == 2
    assert rig.broker.sent_before_login(rig.transport) == []
    assert rig.bot._account_authed


def test_no_id_is_used_twice_when_the_bot_logs_in_again(rig: Rig) -> None:
    rig.transport.lost(ConnectionDone())
    rig.run(60)

    ids = [r.client_msg_id for r in rig.broker.received if r.kind != ProtoHeartbeatEvent.__name__]
    assert rig.transport.number == 2
    assert len(set(ids)) == len(ids)
