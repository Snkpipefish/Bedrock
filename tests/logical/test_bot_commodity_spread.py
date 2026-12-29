"""Logiske tester: råvarer handles bare når boten vet at spreaden er smal nok.

Spreaden måles mot ATR på 15 minutter. Etter en innlogging mens markedet har
vært stengt, har boten for få candler til å regne ATR. Fram til 2026-12-29 ble
spreaden da ikke sjekket. Alle fire råvareordrene fra 9. november 2026 gikk ut
slik, med en spread på rundt 1–2 ganger ATR mot grensen på 0,4.

Testene spiller prismeldinger gjennom EntryEngine helt til `send_new_order`.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bedrock.bot.candles import bar_start
from bedrock.bot.config import AgriSessionTime, BotConfig
from bedrock.bot.ctrader_client import M15_PERIOD
from bedrock.bot.entry import EntryEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle
from bedrock.signal_server.endpoints.ui import _parse_decisions
from tests.unit.bot.price_messages import DIGITS, SID, PriceFeed, history

PIP = 0.0001
PRICE = 1.0800
CANDLES_FOR_ATR = 15
# Kursene i hver candle, i pips fra PRICE. Hver candle er innom sonen og faller
# ut av den, så signalet bekreftes hver gang boten får prøve. ATR blir 6 pips.
PATH = ((0, 3), (4, 4), (9, -2), (14, -1))


class Login:
    """Boten rett etter en innlogging, med et salgssignal på `instrument`."""

    def __init__(
        self, folder: Path, instrument: str, spread_pips: float, old_candles: int = 0
    ) -> None:
        config = BotConfig().reloadable
        config.sizing.account_currency = "USD"  # ingen valutakurs å hente
        for name in list(config.agri.session_times_cet):
            config.agri.session_times_cet[name] = AgriSessionTime(start="00:00", end="23:59")
        self.spread = spread_pips * PIP
        self.client = MagicMock()
        self.client.symbol_map = {instrument: SID}
        self.client.symbol_digits = self.client.symbol_price_digits = {SID: DIGITS}
        self.client.symbol_info = {
            SID: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}
        }
        self.client.last_bid, self.client.last_ask = {}, {}
        self.client.spread_history = {SID: deque([self.spread] * 20, maxlen=20)}
        self.client.price_feed_sids = {}
        self.client.account_balance = 100_000.0
        self.engine = EntryEngine(
            client=self.client,
            safety=SafetyMonitor(state_path=folder / "daily.json"),
            config=config,
            active_states=[],
            manage_open_positions=MagicMock(),
            stats_path=folder / "stats.json",
            trade_log_path=folder / "signal_log.json",
        )
        self.engine.on_symbols_ready(self.client)
        self.engine.signal_data = {
            "signals": [_sell(instrument)],
            "global_state": {},
            "rules": {},
            "signals_generated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._feed = PriceFeed()
        if old_candles:
            self.engine.on_historical_bars(history(M15_PERIOD, _candles(old_candles)))

    def candles_until_order(self, up_to: int = 40) -> int | None:
        """Hvor mange candler boten så før den sendte ordren. None: ingen ordre."""
        for number in range(up_to):
            for minute, pips in PATH:
                bid = round(PRICE + pips * PIP, DIGITS)
                self.client.last_bid[SID] = bid
                self.client.last_ask[SID] = bid + self.spread
                self.engine.on_spot(self._feed.message(15 * number + minute, bid))
                if self.client.send_new_order.called:
                    return number
        return None


def _sell(instrument: str) -> dict:
    return {
        "id": "d8fdd615cadf",
        "instrument": instrument,
        "direction": "sell",
        "horizon": "SWING",
        "status": "watchlist",
        "alert_level": PRICE,
        "entry_zone": [PRICE - 5 * PIP, PRICE + 5 * PIP],
        "stop": PRICE + 40 * PIP,
        "t1": PRICE - 110 * PIP,
        "atr": 100 * PIP,
        "horizon_config": {"use_limit_orders": False},
    }


def _candles(count: int) -> list[Candle]:
    """De siste candlene hos megleren, slik `PATH` tegner dem."""
    prices = [PRICE + pips * PIP for _, pips in PATH]
    bar = (prices[0], max(prices), min(prices), prices[-1])
    now = int(time.time() // 60)
    return [Candle(*bar, 1, bar_start(now - 15 * back)) for back in range(count, 0, -1)]


def test_commodity_waits_until_the_spread_can_be_judged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Spreaden er smal, men det vet ikke boten før den har ATR."""
    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        candles = Login(tmp_path, "Corn", spread_pips=1).candles_until_order()

    assert candles is not None and candles >= CANDLES_FOR_ATR
    assert "ATR=None" in caplog.text  # signalet ble bekreftet før det også


def test_commodity_with_a_wide_spread_is_never_traded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Som Cotton og Sugar 28. desember: spreaden er like stor som ATR."""
    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        assert Login(tmp_path, "Corn", spread_pips=6).candles_until_order() is None

    assert "ATR=None" in caplog.text and "spread for vid" in caplog.text


@pytest.mark.parametrize(("spread_pips", "traded"), [(1, True), (6, False)])
def test_spread_is_judged_at_once_when_the_broker_has_the_candles(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, spread_pips: float, traded: bool
) -> None:
    login = Login(tmp_path, "Corn", spread_pips, old_candles=30)
    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        candles = login.candles_until_order(up_to=CANDLES_FOR_ATR - 1)

    assert (candles is not None) == traded
    assert "ATR=None" not in caplog.text


def test_page_shows_why_the_orders_were_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Nettsiden leser grunnene ut av botens logg."""
    with caplog.at_level(logging.INFO, logger="bedrock.bot.entry"):
        Login(tmp_path, "Corn", spread_pips=6).candles_until_order()

    page = _parse_decisions(caplog.messages, [])
    assert page["block_reasons"] == {"agri_spread": page["totals"]["confirmed"]}


def test_currency_is_traded_without_atr_as_before(tmp_path: Path) -> None:
    """Sperren gjelder bare råvarer."""
    candles = Login(tmp_path, "EURUSD", spread_pips=6).candles_until_order()

    assert candles is not None and candles < CANDLES_FOR_ATR
