"""Prismeldinger slik megleren sender dem i sanntid: de ekte protobuf-typene fra
ctrader-open-api, med trendbarer uten `deltaClose`."""

# pyright: reportAttributeAccessIssue=false

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAGetTrendbarsRes, ProtoOASpotEvent

from bedrock.bot.candles import PERIOD_MINUTES
from bedrock.bot.ctrader_client import H1_PERIOD, M5_PERIOD, M15_PERIOD
from bedrock.bot.state import Candle

SID = 1
DIGITS = 5
HOUR = 29_700_000  # en hel time, i minutter siden 1970


def _units(price: float) -> int:
    return round(price * 10**DIGITS)


class PriceFeed:
    """Megleren. Holder styr på barene som pågår."""

    def __init__(self) -> None:
        self._bars: dict[int, list[float]] = {}  # periode → [start, open, high, low]

    def message(
        self,
        minute: float,
        bid: float,
        *,
        periods: Iterable[int] = (M5_PERIOD, M15_PERIOD, H1_PERIOD),
        sent: float | None = None,
    ) -> Any:
        """Kursen `bid`, `minute` minutter etter `HOUR`. `sent` er meglerens
        tidsstempel, også i minutter."""
        event = ProtoOASpotEvent()
        event.ctidTraderAccountId, event.symbolId = 1, SID
        event.bid = _units(bid)
        if sent is not None:
            event.timestamp = round((HOUR + sent) * 60_000)
        for period in periods:
            length = PERIOD_MINUTES[period]
            start = HOUR + int(minute // length) * length
            bar = self._bars.get(period)
            if bar is None or bar[0] != start:
                bar = self._bars[period] = [start, bid, bid, bid]
            bar[2], bar[3] = max(bar[2], bid), min(bar[3], bid)
            row = event.trendbar.add()
            row.period, row.utcTimestampInMinutes, row.volume = period, start, 1
            row.low = _units(bar[3])
            row.deltaOpen = _units(bar[1]) - row.low
            row.deltaHigh = _units(bar[2]) - row.low
        return event


def history(period: int, candles: Sequence[Candle]) -> Any:
    """Meglerens egne candler ved innlogging. De har `deltaClose`."""
    res = ProtoOAGetTrendbarsRes()
    res.ctidTraderAccountId, res.symbolId, res.period = 1, SID, period
    for candle in candles:
        row = res.trendbar.add()
        row.period, row.volume = period, 1
        row.utcTimestampInMinutes = round(candle.timestamp.timestamp() / 60)
        row.low = _units(candle.low)
        row.deltaOpen = _units(candle.open) - row.low
        row.deltaHigh = _units(candle.high) - row.low
        row.deltaClose = _units(candle.close) - row.low
    return res
