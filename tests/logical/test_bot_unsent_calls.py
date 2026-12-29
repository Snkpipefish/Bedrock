"""Logiske tester: et kall som ikke nådde megler skal ikke regnes som utført.

Bakgrunn (trinn 2, desember 2026): `CtraderClient.send` gir None når
kontoen ikke er innlogget (forbindelsen er avbrutt, ny innlogging pågår).
Entry- og exit-laget så ikke på svaret. En lukking som ikke gikk ut ble
ført som lukket i loggen, og en ordre som ikke gikk ut holdt plassen i
samme-retning-sjekken og tellevaktene til neste restart.

Siste del gjelder en ordre som BLE sendt, men der verken fill eller avslag
kom fordi forbindelsen falt. Da er neste avstemming mot megler fasit.

Ekte EntryEngine og ExitEngine mot en falsk megler-klient.
"""

# pyright: reportAttributeAccessIssue=false
# (ctrader-open-api har ingen type-stubs; proto-klassene lages ved import.)

from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAExecutionEvent
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType

from bedrock.bot import exit as exit_mod
from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.entry import EntryEngine
from bedrock.bot.exit import ExitEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState
from bedrock.signal_server.endpoints.ui import _parse_decisions

SID = 1
PIP = 0.0001
PRICE = 1.0800
POSITION_ID = 4711
SENT = object()  # det klienten gir når kallet gikk ut (en Deferred)


class Bot:
    """Entry + exit med felles state-liste, og en klient som kan «logges ut»."""

    def __init__(self, config: ReloadableConfig, tmp_path: Path) -> None:
        self.log_path = tmp_path / "signal_log.json"
        self.states: list[TradeState] = []
        self.client = self._client()
        safety = SafetyMonitor(state_path=tmp_path / "daily.json")
        self.entry = EntryEngine(
            client=self.client,
            safety=safety,
            config=config,
            active_states=self.states,
            stats_path=tmp_path / "stats.json",
            trade_log_path=self.log_path,
        )
        self.exit = ExitEngine(
            client=self.client,
            safety=safety,
            config=config,
            active_states=self.states,
            entry=self.entry,
            trade_log_path=self.log_path,
        )
        self.entry.set_manage_open_positions(self.exit.manage_open_positions)
        self.entry.on_symbols_ready(self.client)
        self.entry.ema9[SID] = [PRICE + 5 * PIP, PRICE + 3 * PIP]
        self.entry.atr14[SID] = [10 * PIP]

    @staticmethod
    def _client() -> MagicMock:
        stub = MagicMock()
        stub.symbol_map = {"EURUSD": SID}
        stub.last_bid = {SID: PRICE}
        stub.last_ask = {SID: PRICE + PIP}
        stub.spread_history = {SID: deque([PIP] * 15, maxlen=20)}
        stub.symbol_digits = {SID: 5}
        stub.symbol_price_digits = {SID: 5}
        stub.symbol_info = {SID: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}}
        stub.price_feed_sids = {}
        stub.account_balance = 100_000.0
        return stub

    def logged_in(self, yes: bool) -> None:
        for call in ("send_new_order", "close_position", "amend_sl_tp"):
            getattr(self.client, call).return_value = SENT if yes else None

    def candle(self, close: float, *, open_: float | None = None) -> None:
        self.client.last_bid[SID] = close
        self.client.last_ask[SID] = close + PIP
        o = close if open_ is None else open_
        self.entry._on_candle_closed(
            SID,
            Candle(
                open=o,
                high=max(o, close) + 1 * PIP,
                low=min(o, close) - 1 * PIP,
                close=close,
                volume=1,
                timestamp=datetime.now(timezone.utc),
            ),
        )

    def confirm_sell(self) -> None:
        """Avvisning fra sonen: 3/3 for salg. Åpner vindu og bekrefter."""
        self.candle(PRICE - 1 * PIP, open_=PRICE + 3 * PIP)

    def open_position(self, *, horizon: str, t1_reached: bool = False) -> TradeState:
        """Kjøp fra PRICE, stopp −100 pips, T1 +200 pips, 2000 enheter."""
        state = TradeState(
            signal_id=f"eurusd-buy-{horizon}".lower(),
            position_id=POSITION_ID,
            phase=TradePhase.IN_TRADE,
            entry_price=PRICE,
            stop_price=PRICE - 100 * PIP,
            t1_price=PRICE + 200 * PIP,
            full_volume=2000,
            remaining_volume=2000,
            direction="buy",
            instrument="EURUSD",
            symbol_id=SID,
            horizon=horizon,
            atr_d1=100 * PIP,
            t1_price_reached=t1_reached,
        )
        self.states.append(state)
        self.log_path.write_text(
            json.dumps(
                {
                    "entries": [
                        {
                            "timestamp": "2026-12-20 12:00 timezone.utc",
                            "closed_at": None,
                            "result": None,
                            "exit_reason": None,
                            "signal": {
                                "id": state.signal_id,
                                "instrument": "EURUSD",
                                "direction": "BUY",
                                "entry": state.entry_price,
                                "stop": state.stop_price,
                                "t1": state.t1_price,
                                "position_id": POSITION_ID,
                                "horizon": horizon,
                            },
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return state

    def line(self) -> dict[str, Any]:
        return json.loads(self.log_path.read_text(encoding="utf-8"))["entries"][0]


@pytest.fixture
def config() -> ReloadableConfig:
    cfg = BotConfig().reloadable
    cfg.sizing.account_currency = "USD"
    return cfg


@pytest.fixture
def bot(config: ReloadableConfig, tmp_path: Path) -> Bot:
    b = Bot(config, tmp_path)
    b.logged_in(True)
    return b


def _signal(horizon: str, *, stop_pips: int, t1_pips: int) -> dict[str, Any]:
    return {
        "id": f"eurusd-sell-{horizon}".lower(),
        "instrument": "EURUSD",
        "direction": "sell",
        "horizon": horizon,
        "status": "watchlist",
        "alert_level": PRICE,
        "entry_zone": [PRICE - 5 * PIP, PRICE + 5 * PIP],
        "stop": PRICE + stop_pips * PIP,
        "t1": PRICE - t1_pips * PIP,
        "atr": 100 * PIP,
        "horizon_config": {"use_limit_orders": False},
    }


def _batch(*signals: dict[str, Any]) -> dict[str, Any]:
    return {
        "signals": list(signals),
        "global_state": {"correlation_config": {"max_per_group": 2, "max_total": 20}},
        "rules": {"stop_multiplier": 3.0},
        "signals_generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _messages(caplog: pytest.LogCaptureFixture, tag: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if tag in r.getMessage()]


# ─────────────────────────────────────────────────────────────
# Ordre som ikke gikk ut
# ─────────────────────────────────────────────────────────────


def test_order_that_was_not_sent_frees_the_slot_and_is_retried(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Kontoen er ikke innlogget når ordren skal ut. Forventet: ingen plass
    står reservert, og neste candle i sonen gir en ny ordre."""
    bot.entry.signal_data = _batch(_signal("SWING", stop_pips=40, t1_pips=110))
    bot.logged_in(False)
    with caplog.at_level(logging.WARNING, logger="bedrock.bot.entry"):
        bot.confirm_sell()
    assert bot.client.send_new_order.call_count == 1
    assert bot.states == []
    assert len(_messages(caplog, "IKKE sendt til megler")) == 1

    bot.logged_in(True)
    bot.confirm_sell()

    assert bot.client.send_new_order.call_count == 2
    assert [s.order_sent for s in bot.states] == [True]


def test_order_that_was_not_sent_does_not_block_next_horizon(bot: Bot) -> None:
    """SWING-ordren går ikke ut, men kontoen er innlogget igjen når SCALP
    behandles i samme candle-runde. Forventet: SCALP stoppes ikke av en
    SWING-posisjon som ikke finnes."""
    bot.entry.signal_data = _batch(
        _signal("SCALP", stop_pips=15, t1_pips=30), _signal("SWING", stop_pips=40, t1_pips=110)
    )
    bot.client.send_new_order.side_effect = [None, SENT]

    bot.confirm_sell()

    comments = [c.kwargs["comment"] for c in bot.client.send_new_order.call_args_list]
    assert comments == ["eurusd-sell-swing", "eurusd-sell-scalp"]
    assert [s.signal_id for s in bot.states] == ["eurusd-sell-scalp"]


# ─────────────────────────────────────────────────────────────
# Lukking, delsalg og stopp som ikke gikk ut
# ─────────────────────────────────────────────────────────────


def test_close_that_was_not_sent_is_not_logged_as_closed(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Kursen lukker forbi stoppen mens kontoen ikke er innlogget.
    Forventet: linja i loggen står åpen, boten styrer posisjonen videre, og
    neste candle lukker den."""
    state = bot.open_position(horizon="SWING")
    bot.logged_in(False)
    with caplog.at_level(logging.WARNING, logger="bedrock.bot.exit"):
        bot.candle(PRICE - 101 * PIP)

    assert bot.states == [state]
    assert bot.line()["result"] is None
    assert len(_messages(caplog, "[LUKKING]")) == 1

    bot.logged_in(True)
    bot.candle(PRICE - 101 * PIP)

    assert bot.states == []
    assert bot.line()["exit_reason"] == "SL-BREACH"
    assert bot.client.close_position.call_count == 2


# årsak → (horisont, close i pips fra inngang, felt på staten, fredag kveld)
_CLOSE_CASES: dict[str, tuple[str, int, dict[str, Any], bool]] = {
    "SL-BREACH": ("SWING", -101, {}, False),
    "GEO-SPIKE": ("SWING", -300, {"stop_price": 0.0}, False),
    "KILL": ("MAKRO", 10, {"kill_switch": True}, False),
    "WEEKEND-CLOSE": ("SCALP", 10, {}, True),
    "TRAIL": (
        "SWING",
        50,
        {"t1_price_reached": True, "trail_active": True, "trail_level": PRICE + 60 * PIP},
        False,
    ),
    "GIVE-BACK": ("SWING", 10, {"peak_progress": 0.95}, False),
    "EMA9": ("SCALP", 4, {"t1_price_reached": True}, False),
    "8-CANDLE-MARGINAL": ("SCALP", 10, {"candles_since_entry": 40, "expiry_candles": 32}, False),
    "8-CANDLE-LOSS": ("SCALP", -5, {"candles_since_entry": 40, "expiry_candles": 32}, False),
    "16-CANDLE": ("SCALP", 150, {"candles_since_entry": 70, "expiry_candles": 32}, False),
}


@pytest.mark.parametrize("reason", _CLOSE_CASES)
def test_every_exit_rule_keeps_the_position_until_the_close_is_sent(
    reason: str, bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alle ti stedene boten lukker en hel posisjon: gikk lukkingen ikke ut,
    består staten og logglinja. Neste candle lukker, og bare én gang."""
    horizon, pips, fields, friday = _CLOSE_CASES[reason]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            day = 8 if friday else 6  # fredag eller onsdag i januar 2027
            return datetime(2027, 1, day, 19, 30, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(exit_mod, "datetime", _Clock)
    state = bot.open_position(horizon=horizon)
    for name, value in fields.items():
        setattr(state, name, value)
    if reason == "EMA9":
        monkeypatch.setattr(bot.entry, "get_ema9", lambda _sid, _offset=0: PRICE + 8 * PIP)

    bot.logged_in(False)
    bot.candle(PRICE + pips * PIP)
    assert bot.states == [state]
    assert bot.line()["result"] is None
    assert bot.client.close_position.call_count == 1

    bot.logged_in(True)
    bot.candle(PRICE + pips * PIP)
    assert bot.states == []
    assert bot.line()["exit_reason"] == reason

    bot.candle(PRICE + pips * PIP)
    assert bot.client.close_position.call_count == 2


def test_partial_sale_at_t1_that_was_not_sent_is_retried(bot: Bot) -> None:
    """T1 nås mens kontoen ikke er innlogget. Forventet: boten regner ikke T1
    som tatt, og selger halvparten på neste candle."""
    # Fredag kveld strammer boten også stoppen for helga. Det er ikke det
    # testen gjelder, og den går på den ekte klokka.
    bot.exit._weekend_action = lambda: {"close_scalp": False, "tighten_sl": False}
    state = bot.open_position(horizon="SWING")
    bot.logged_in(False)
    bot.candle(PRICE + 201 * PIP)

    assert state.t1_price_reached is False
    assert state.remaining_volume == 2000
    bot.client.amend_sl_tp.assert_not_called()  # stoppen flyttes ikke til BE uten salg

    bot.logged_in(True)
    bot.candle(PRICE + 201 * PIP)

    assert state.t1_price_reached is True
    assert state.remaining_volume == 1000
    assert [c.kwargs["volume"] for c in bot.client.close_position.call_args_list] == [1000, 1000]


def test_weekend_stop_that_was_not_sent_is_sent_on_next_candle(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Helge-strammingen går ikke ut fredag 19:00. Forventet: boten husker
    den gamle stoppen og sender helge-stoppen på neste candle. (Før husket
    den den nye, og da ble den aldri sendt.)"""

    class _Friday(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2027, 1, 8, 18, 30, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(exit_mod, "datetime", _Friday)
    state = bot.open_position(horizon="SWING")
    old_stop = state.stop_price
    bot.logged_in(False)
    bot.candle(PRICE + 100 * PIP)
    assert state.stop_price == old_stop

    bot.logged_in(True)
    bot.candle(PRICE + 100 * PIP)

    assert state.stop_price > old_stop
    last = bot.client.amend_sl_tp.call_args.kwargs
    assert last["stop_loss"] == state.stop_price
    assert last["take_profit"] == pytest.approx(PRICE + 200 * PIP)


# ─────────────────────────────────────────────────────────────
# Ordre som ble sendt, men aldri fikk svar
# ─────────────────────────────────────────────────────────────


def _reconcile(*labels: str) -> MagicMock:
    """Reconcile-svar med én posisjon per label."""
    res = MagicMock()
    res.position = []
    for i, label in enumerate(labels):
        pos = MagicMock()
        pos.positionId = POSITION_ID + i
        pos.HasField = lambda fld: fld == "tradeData"
        pos.tradeData.label = label
        pos.tradeData.symbolId = SID
        pos.tradeData.tradeSide = 2
        pos.tradeData.volume = 2000
        pos.stopLoss = PRICE + 40 * PIP
        pos.takeProfit = PRICE - 110 * PIP
        pos.price = PRICE
        res.position.append(pos)
    return res


def _send_order_and_lose_the_reply(bot: Bot, age: timedelta) -> TradeState:
    bot.entry.signal_data = _batch(_signal("SWING", stop_pips=40, t1_pips=110))
    bot.confirm_sell()
    (state,) = bot.states
    assert state.order_sent and state.phase == TradePhase.AWAITING_CONFIRMATION
    assert state.order_sent_at is not None
    state.order_sent_at -= age
    return state


def test_order_without_reply_is_released_when_broker_has_no_position(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Forbindelsen falt i sekundet etter at ordren ble sendt, og megler har
    ingen posisjon. Forventet: plassen frigjøres ved neste avstemming, og
    signalet kan handles igjen."""
    _send_order_and_lose_the_reply(bot, timedelta(minutes=5))
    with caplog.at_level(logging.WARNING, logger="bedrock.bot.exit"):
        bot.exit.on_reconcile(_reconcile())

    assert bot.states == []
    (line,) = _messages(caplog, "[ORDRE UTEN SVAR]")
    assert "ingen posisjon" in line

    bot.confirm_sell()
    assert bot.client.send_new_order.call_count == 2


def test_order_without_reply_that_was_filled_is_taken_over_once(bot: Bot) -> None:
    """Samme brudd, men megler utførte ordren. Forventet: posisjonen tas over,
    og det står igjen nøyaktig én state for den."""
    _send_order_and_lose_the_reply(bot, timedelta(minutes=5))

    bot.exit.on_reconcile(_reconcile("SE-eurusd-sell-swing"))

    (state,) = bot.states
    assert state.phase == TradePhase.IN_TRADE
    assert state.position_id == POSITION_ID


@pytest.mark.parametrize("seconds", [0.5, 5, 25])
def test_order_filled_during_a_short_break_leaves_one_state(bot: Bot, seconds: float) -> None:
    """Etter et kort brudd er boten inne igjen og avstemmer på under 30 s.
    Forventet: viser svaret posisjonen, slippes den ventende staten uansett
    alder. (Før sto begge, og T1 ble solgt to ganger.)"""
    _send_order_and_lose_the_reply(bot, timedelta(seconds=seconds))

    bot.exit.on_reconcile(_reconcile("SE-eurusd-sell-swing"))

    (state,) = bot.states
    assert state.phase == TradePhase.IN_TRADE
    assert state.position_id == POSITION_ID


def test_position_taken_over_after_a_lost_fill_keeps_what_the_bot_knew(bot: Bot) -> None:
    """Første handel på signal-id-en, så loggen vet ingenting. Forventet: en
    SCALP tas over som SCALP (ikke SWING), og logglinja får det en vanlig
    åpning ville fått."""
    signal = _signal("SCALP", stop_pips=15, t1_pips=30) | {
        "grade": "A",
        "score": 3.2,
        "max_score": 5.0,
        "horizon_config": {"use_limit_orders": False, "exit_trail_atr_mult": {"fx": 1.7}},
    }
    bot.entry.signal_data = _batch(signal)
    bot.confirm_sell()
    (waiting,) = bot.states
    ordered_at = waiting.order_sent_at
    assert ordered_at is not None

    bot.exit.on_reconcile(_reconcile("SE-eurusd-sell-scalp"))

    (state,) = bot.states
    assert state.horizon == "SCALP"
    assert state.horizon_config == {"exit_trail_atr_mult": {"fx": 1.7}}
    line = bot.line()
    assert line["timestamp"] == ordered_at.strftime("%Y-%m-%d %H:%M timezone.utc")
    sig = line["signal"]
    assert (sig["horizon"], sig["grade"], sig["score"], sig["max_score"]) == ("SCALP", "A", 3.2, 5)
    assert sig["risk_pct"] == waiting.risk_pct_used
    assert sig["t1"] == pytest.approx(PRICE - 30 * PIP)
    assert sig["position_id"] == POSITION_ID


def test_missing_broker_stop_is_restored_from_the_order_not_from_an_older_trade(
    bot: Bot,
) -> None:
    """Megler har posisjonen, men ingen stopp ennå. Loggen har en eldre handel
    på samme signal-id med andre nivåer. Forventet: stoppen fra ordren."""
    state = _send_order_and_lose_the_reply(bot, timedelta(seconds=5))
    entries = {"entries": [_old_trade(state.signal_id)]}
    bot.log_path.write_text(json.dumps(entries), encoding="utf-8")
    res = _reconcile("SE-eurusd-sell-swing")
    res.position[0].stopLoss = 0.0
    res.position[0].takeProfit = 0.0

    bot.exit.on_reconcile(res)

    sent = bot.client.amend_sl_tp.call_args.kwargs
    assert sent["stop_loss"] == pytest.approx(PRICE + 40 * PIP)
    assert sent["take_profit"] == pytest.approx(PRICE - 110 * PIP)


def test_order_lost_in_a_short_break_is_released_at_first_reconcile(bot: Bot) -> None:
    """Første avstemming etter et brudd kommer 20–35 s etter ordren. Har
    megler ingen posisjon da, skal plassen frigjøres nå — ikke 15 minutter
    senere."""
    _send_order_and_lose_the_reply(bot, timedelta(seconds=20))

    bot.exit.on_reconcile(_reconcile())

    assert bot.states == []


def _fill_event(*, closing: bool) -> Any:
    event = ProtoOAExecutionEvent()
    event.ctidTraderAccountId = 1
    event.executionType = ProtoOAExecutionType.ORDER_FILLED
    event.position.positionId = POSITION_ID
    event.position.positionStatus = 1
    event.position.swap = 0
    event.position.price = PRICE
    event.position.tradeData.symbolId = SID
    event.position.tradeData.volume = 2000
    event.position.tradeData.tradeSide = 2
    event.position.tradeData.label = "SE-eurusd-sell-swing"
    event.deal.dealId = 1
    event.deal.orderId = 1
    event.deal.positionId = POSITION_ID
    event.deal.volume = 2000
    event.deal.filledVolume = 2000
    event.deal.symbolId = SID
    event.deal.createTimestamp = 0
    event.deal.executionTimestamp = 0
    event.deal.tradeSide = 2
    event.deal.dealStatus = 2
    if closing:
        detail = event.deal.closePositionDetail
        detail.entryPrice = PRICE
        detail.grossProfit = detail.swap = detail.commission = detail.balance = 0
    return event


def test_fill_without_a_waiting_state_asks_for_reconcile(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Fill-meldingen kommer etter at staten er fjernet. Forventet: boten ber
    om avstemming med det samme, så posisjonen ikke står uten styring til
    neste periodiske runde."""
    with caplog.at_level(logging.WARNING, logger="bedrock.bot.exit"):
        bot.exit.on_execution(_fill_event(closing=False))

    bot.client.send_reconcile.assert_called_once_with()
    assert len(_messages(caplog, "ingen ventende ordre")) == 1


def _old_trade(signal_id: str, *, horizon: str = "SWING") -> dict[str, Any]:
    """En avsluttet handel på samme signal-id, med nivåer langt unna."""
    return {
        "timestamp": "2026-11-01 12:00 timezone.utc",
        "closed_at": "2026-11-02 12:00 timezone.utc",
        "result": "loss",
        "exit_reason": "SL",
        "signal": {
            "id": signal_id,
            "instrument": "EURUSD",
            "direction": "SELL",
            "entry": 1.0500,
            "stop": 1.0600,
            "t1": 1.0200,
            "position_id": 1,
            "horizon": horizon,
        },
    }


@pytest.mark.parametrize("removed_by", ["ordre uten svar", "feil på en annen ordre"])
def test_fill_after_the_state_is_gone_uses_the_orders_own_levels(bot: Bot, removed_by: str) -> None:
    """Staten er fjernet før fill-meldingen kommer, og megler viser ingen
    stopp ennå. Loggen har en eldre handel på samme signal-id med stopp på
    1.06. Forventet: posisjonen får stoppen og målet fra ordren. (Før: 1.06,
    som ligger under kursen for et salg og stengte handelen på neste candle.)"""
    waiting = _send_order_and_lose_the_reply(bot, timedelta(seconds=20))
    if removed_by == "ordre uten svar":
        bot.exit.on_reconcile(_reconcile())
    else:
        error = MagicMock()
        error.errorCode, error.description = "MARKET_CLOSED", "gjaldt et annet instrument"
        bot.exit.on_order_error(error)
    assert bot.states == []
    entries = {"entries": [_old_trade(waiting.signal_id)]}
    bot.log_path.write_text(json.dumps(entries), encoding="utf-8")

    bot.exit.on_execution(_fill_event(closing=False))
    bot.client.send_reconcile.assert_called_once_with()
    res = _reconcile("SE-eurusd-sell-swing")
    res.position[0].stopLoss = res.position[0].takeProfit = 0.0
    bot.exit.on_reconcile(res)

    (state,) = bot.states
    assert state.stop_price == pytest.approx(PRICE + 40 * PIP)
    assert state.t1_price == pytest.approx(PRICE - 110 * PIP)
    amend = bot.client.amend_sl_tp.call_args.kwargs
    assert amend["stop_loss"] == state.stop_price
    assert bot.line()["signal"]["risk_pct"] == waiting.risk_pct_used


def test_levels_from_another_position_are_never_sent_to_the_broker(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Etter en omstart husker boten ikke ordren. Megler viser posisjonen uten
    stopp, og loggen har bare en eldre handel på samme signal-id. Forventet:
    ingen stopp eller mål sendes; boten sier fra i stedet."""
    entries = {"entries": [_old_trade("eurusd-sell-swing")]}
    bot.log_path.write_text(json.dumps(entries), encoding="utf-8")
    res = _reconcile("SE-eurusd-sell-swing")
    res.position[0].stopLoss = res.position[0].takeProfit = 0.0

    with caplog.at_level(logging.WARNING, logger="bedrock.bot.exit"):
        bot.exit.on_reconcile(res)

    bot.client.amend_sl_tp.assert_not_called()
    assert bot.states[0].horizon == "SWING"  # signal-id er fast per horisont
    assert len(_messages(caplog, "fant ikke original SL")) == 1


def test_restored_makro_stop_keeps_the_brokers_trailing(bot: Bot) -> None:
    """MAKRO trailes av megler. Når boten må sette stoppen på nytt, skal
    trailingen følge med — ellers slår kallet den av."""
    bot.entry.signal_data = _batch(_signal("MAKRO", stop_pips=80, t1_pips=0) | {"t1": 0.0})
    bot.confirm_sell()
    res = _reconcile("SE-eurusd-sell-makro")
    res.position[0].stopLoss = res.position[0].takeProfit = 0.0

    bot.exit.on_reconcile(res)

    amend = bot.client.amend_sl_tp.call_args.kwargs
    assert amend["stop_loss"] == pytest.approx(PRICE + 80 * PIP)
    assert amend["trailing_stop_loss"] is True
    assert amend["take_profit"] is None


def test_second_position_on_the_same_signal_asks_for_reconcile(bot: Bot) -> None:
    """To ordre på samme signal-id blir begge fylt. Fill nummer to er ikke et
    duplikat av den første, og posisjonen skal ikke stå uten styring."""
    _send_order_and_lose_the_reply(bot, timedelta(seconds=1))
    bot.exit.on_execution(_fill_event(closing=False))
    bot.client.send_reconcile.assert_not_called()

    second = _fill_event(closing=False)
    second.position.positionId = second.deal.positionId = POSITION_ID + 1
    bot.exit.on_execution(second)

    bot.client.send_reconcile.assert_called_once_with()


def test_closing_deal_without_a_state_does_not_ask_for_reconcile(bot: Bot) -> None:
    """Botens egne lukkinger gir også en deal uten state. Det er normalt."""
    bot.exit.on_execution(_fill_event(closing=True))

    bot.client.send_reconcile.assert_not_called()


def test_late_fill_after_takeover_changes_nothing(bot: Bot) -> None:
    """Avstemmingen kom før fill-meldingen på en frisk forbindelse.
    Forventet: fillen finner posisjonen som alt er tatt over."""
    _send_order_and_lose_the_reply(bot, timedelta(seconds=0.5))
    bot.exit.on_reconcile(_reconcile("SE-eurusd-sell-swing"))
    (state,) = bot.states

    bot.exit.on_execution(_fill_event(closing=False))

    assert bot.states == [state]
    bot.client.send_reconcile.assert_not_called()


def test_fresh_order_is_not_released_while_reply_may_be_on_its_way(bot: Bot) -> None:
    """Avstemmingen kommer to sekunder etter ordren. Forventet: staten står,
    så fill-meldingen finner den."""
    state = _send_order_and_lose_the_reply(bot, timedelta(seconds=2))

    bot.exit.on_reconcile(_reconcile())

    assert bot.states == [state]


def test_waiting_limit_order_is_never_released_as_unanswered(bot: Bot) -> None:
    """En LIMIT-ordre venter på fill med vilje, også i timevis."""
    state = _send_order_and_lose_the_reply(bot, timedelta(hours=3))
    state.order_id = 99

    bot.exit.on_reconcile(_reconcile())

    assert bot.states == [state]


def test_window_waiting_for_confirmation_is_not_touched(bot: Bot) -> None:
    """En state uten sendt ordre er bare et bekreftelsesvindu."""
    state = TradeState(signal_id="x", direction="sell", instrument="EURUSD", symbol_id=SID)
    bot.states.append(state)

    bot.exit.on_reconcile(_reconcile())

    assert bot.states == [state]


# ─────────────────────────────────────────────────────────────
# Hva nettsiden sier om ordren
# ─────────────────────────────────────────────────────────────

_SETUP_ID = "f96b6b2db67b"


def _filled(bot: Bot) -> None:
    event = _fill_event(closing=False)
    event.position.tradeData.label = f"SE-{_SETUP_ID}"
    bot.exit.on_execution(event)


def _rejected(bot: Bot) -> None:
    event = ProtoOAExecutionEvent()
    event.executionType = ProtoOAExecutionType.ORDER_REJECTED
    event.order.tradeData.label = f"SE-{_SETUP_ID}"
    bot.exit.on_execution(event)


def _order_error(bot: Bot) -> None:
    error = MagicMock()
    error.errorCode, error.description = "NOT_ENOUGH_MONEY", "not enough money"
    bot.exit.on_order_error(error)


def _broker_has_nothing(bot: Bot) -> None:
    bot.exit.on_reconcile(_reconcile())


def _broker_has_the_position(bot: Bot) -> None:
    bot.exit.on_reconcile(_reconcile(f"SE-{_SETUP_ID}"))


def _on_the_page(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    """Setupets rad i «Dagens beslutninger», lest av det boten har logget."""
    journal = [
        f"Dec 29 16:15:00 pc python[1]: 2026-12-29 16:15:00,781 INFO {r.name}: {r.getMessage()}"
        for r in caplog.records
    ]
    [row] = _parse_decisions(journal, [])["per_setup"]
    return row


@pytest.mark.parametrize(
    ("replies", "opened", "refused"),
    [
        pytest.param([_filled], 1, 0, id="fylt"),
        pytest.param([_rejected], 0, 1, id="avvist"),
        pytest.param([_order_error], 0, 1, id="ordrefeil"),
        pytest.param([_broker_has_nothing], 0, 1, id="uten-svar"),
        pytest.param([_broker_has_the_position], 1, 0, id="uten-svar-men-fylt"),
        pytest.param(
            [_broker_has_nothing, _filled, _filled, _broker_has_the_position],
            1,
            1,
            id="fylt-etter-at-boten-ga-opp",
        ),
    ],
)
def test_the_page_says_what_became_of_the_order(
    bot: Bot,
    caplog: pytest.LogCaptureFixture,
    replies: list[Callable[[Bot], None]],
    opened: int,
    refused: int,
) -> None:
    """«Dagens beslutninger» teller posisjonene megleren åpnet. En ordre som
    ikke ble til noe, er et avslag."""
    with caplog.at_level(logging.INFO):
        _send_order_and_lose_the_reply(bot, timedelta(minutes=5)).signal_id = _SETUP_ID
        for reply in replies:
            reply(bot)
    row = _on_the_page(caplog)
    assert (row["opened"], row["blocked"]) == (opened, refused)
    assert row["last_block_reason"] == (None if opened else "order_failed")


def test_the_page_counts_a_position_found_after_a_restart(
    bot: Bot, config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Boten ble startet på nytt mellom ordren og svaret."""
    with caplog.at_level(logging.INFO):
        _send_order_and_lose_the_reply(bot, timedelta(seconds=5)).signal_id = _SETUP_ID
        _broker_has_the_position(Bot(config, tmp_path))
    row = _on_the_page(caplog)
    assert (row["opened"], row["blocked"]) == (1, 0)
