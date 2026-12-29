"""Tester for candlene med riktig sluttkurs (`bedrock.bot.candles`)."""

# pyright: reportAttributeAccessIssue=false

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOASpotEvent

from bedrock.bot.candles import (
    PERIOD_MINUTES,
    CandleLog,
    Closed,
    Confirmation,
    LiveCandles,
    atr14,
    bar_start,
    confirm,
    ema9,
    read_candle_log,
    sent_at,
)
from bedrock.bot.config import ConfirmationConfig
from bedrock.bot.ctrader_client import H1_PERIOD as H1
from bedrock.bot.ctrader_client import M5_PERIOD as M5
from bedrock.bot.ctrader_client import M15_PERIOD as M15
from bedrock.bot.entry import EntryEngine
from bedrock.bot.state import Candle, CandleBuffer
from tests.unit.bot.price_messages import DIGITS, HOUR, SID, PriceFeed


def _feed(
    candles: LiveCandles, feed: PriceFeed, path: Sequence[tuple[float, float]], **kwargs: Any
) -> list[dict[int, Closed]]:
    """Spill av (minutt, bid). Gir det som lukket av hver melding, per periode."""
    return [
        {
            done.period: done
            for done in candles.on_spot(
                feed.message(minute, bid, **kwargs), DIGITS, bid, (HOUR + minute) * 60
            )
        }
        for minute, bid in path
    ]


def _candle(minute: int, close: float, *, spread: float = 0.001) -> Candle:
    return Candle(close, close + spread, close - spread, close, 0, bar_start(HOUR + minute))


# ─────────────────────────────────────────────────────────────
# Sluttkursen
# ─────────────────────────────────────────────────────────────


def test_close_is_the_last_bid_in_the_candle() -> None:
    candles = LiveCandles()

    path = [(0, 1.1000), (4, 1.1010), (9, 1.0990), (14, 1.1008), (15, 1.1009)]
    closed = _feed(candles, PriceFeed(), path)

    bar = closed[-1][M15].candle
    assert (bar.open, bar.high, bar.low, bar.close) == (1.1000, 1.1010, 1.0990, 1.1008)
    assert bar.timestamp == datetime.fromtimestamp(HOUR * 60, tz=timezone.utc)
    assert candles.closed(SID, M15) == [bar]


def test_gap_into_the_next_candle_does_not_change_the_closed_one() -> None:
    """Klienten har alt lagret den nye kursen når meldingen kommer hit. Den
    hører til den nye candlen."""
    closed = _feed(LiveCandles(), PriceFeed(), [(0, 1.1000), (14, 1.1005), (15, 1.2000)])

    assert closed[-1][M15].candle.close == 1.1005


def test_all_periods_close_on_the_hour() -> None:
    closed = _feed(LiveCandles(), PriceFeed(), [(0, 1.1000), (59, 1.1005), (60, 1.1006)])

    assert set(closed[-1]) == {M5, M15, H1}
    assert {done.candle.close for done in closed[-1].values()} == {1.1005}


def test_quiet_market_closes_the_candle_with_its_own_last_bid() -> None:
    """Ingen kurser på en time: candlen lukker sent, men riktig."""
    closed = _feed(LiveCandles(), PriceFeed(), [(0, 1.1000), (3, 1.1004), (75, 1.0900)])

    assert closed[-1][M15].candle.close == 1.1004


def test_broker_close_is_used_when_it_is_sent() -> None:
    event = PriceFeed().message(0, 1.1000, periods=(M15,))
    event.trendbar[0].deltaHigh, event.trendbar[0].deltaClose = 50, 0
    candles = LiveCandles()

    candles.on_spot(event, DIGITS, 1.1005, HOUR * 60)
    (done,) = candles.on_spot(PriceFeed().message(15, 1.2), DIGITS, 1.2, (HOUR + 15) * 60)

    assert done.candle.close == 1.1000


def test_quote_without_bars_moves_the_close_of_the_running_candle() -> None:
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(0, 1.1000)])

    _feed(candles, feed, [(13, 1.1020)], periods=())
    _feed(candles, feed, [(14, 1.1010)])  # meglerens bar mangler kursen som kom alene
    _feed(candles, feed, [(14.5, 1.1015), (15, 1.3000)], periods=())  # den siste er i neste candle
    closed = _feed(candles, feed, [(16, 1.1021)])

    bar = closed[0][M15].candle
    assert (bar.high, bar.low, bar.close) == (1.1020, 1.1000, 1.1015)


def test_price_counts_for_running_candles_the_message_leaves_out() -> None:
    """Megleren kan sende bare candlene som endret seg."""
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(0, 1.1000)])

    _feed(candles, feed, [(13, 1.1020), (14, 1.1010)], periods=(M5,))
    _feed(candles, feed, [(15, 1.3000)], periods=(M5,))  # hører til neste kvarter
    closed = _feed(candles, feed, [(16, 1.2000)])

    bar = closed[0][M15].candle
    assert (bar.high, bar.low, bar.close) == (1.1020, 1.1000, 1.1010)


def test_close_is_kept_inside_the_bar() -> None:
    """Meldingen har bare ask og en bar, og siste bid er fra før et hopp."""
    event = PriceFeed().message(0, 1.1000, periods=(M15,))
    candles = LiveCandles()

    candles.on_spot(event, DIGITS, 1.0500, HOUR * 60)
    (done,) = candles.on_spot(PriceFeed().message(15, 1.2), DIGITS, 1.2, (HOUR + 15) * 60)

    assert done.candle.close == 1.1000


def test_time_of_a_price_comes_from_the_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Meglerens dokumentasjon oppgir ikke enheten."""
    monkeypatch.setattr(time, "time", lambda: 5.0)
    event = ProtoOASpotEvent()
    assert sent_at(event) == 5.0

    event.timestamp = 1_798_500_000_250
    assert sent_at(event) == 1_798_500_000.25
    event.timestamp = 1_798_500_000
    assert sent_at(event) == 1_798_500_000


def test_message_with_only_ask_does_not_move_the_close() -> None:
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(0, 1.1000), (5, 1.1001)])
    event = ProtoOASpotEvent()
    event.ctidTraderAccountId, event.symbolId, event.ask = 1, SID, 110020

    candles.on_spot(event, DIGITS, 1.1001, (HOUR + 6) * 60)
    closed = _feed(candles, feed, [(15, 1.1005)])

    assert (closed[0][M15].before, closed[0][M15].candle.close) == (1.1000, 1.1001)


def test_quote_before_the_last_is_kept() -> None:
    """Går klokka her litt etter meglerens, kan en kurs som kommer alene ved
    kvarteret havne i den gamle candlen. Da er det den forrige som var close."""
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(0, 1.1000), (14, 1.1005)])

    _feed(candles, feed, [(14.99, 1.1009)], periods=())
    closed = _feed(candles, feed, [(15, 1.1009)])

    assert (closed[0][M15].before, closed[0][M15].candle.close) == (1.1005, 1.1009)


def test_prices_the_bot_never_got_can_be_seen_afterwards() -> None:
    """Megleren sender ikke kursen i bunnen, men baren har den."""
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(0, 1.1000), (3, 1.1005)])
    feed.message(4, 1.0950)  # kom aldri fram
    _feed(candles, feed, [(6, 1.1010)])
    _feed(candles, feed, [(7, 1.1020)], periods=())

    closed = _feed(candles, feed, [(15, 1.2000)])

    done = closed[0][M15]
    assert (done.candle.low, done.candle.high) == (1.0950, 1.1020)
    assert done.seen == (1.1000, 1.1020)


def _split(feed: PriceFeed, minute: float, bid: float, parts: Sequence[Sequence[int]]) -> list[Any]:
    """Én kurs delt på flere meldinger. Bare den første har kursen."""
    events = [feed.message(minute, bid, periods=periods) for periods in parts]
    for event in events[1:]:
        event.ClearField("bid")
    return events


@pytest.mark.parametrize(
    "parts",
    [
        pytest.param([(M5, M15, H1)], id="alt i én melding"),
        pytest.param([(M5,), (M15,), (H1,)], id="én bar per melding"),
        pytest.param([(), (M5, M15, H1)], id="kursen først"),
    ],
)
def test_all_prices_are_counted_whatever_the_message_looks_like(
    parts: Sequence[Sequence[int]],
) -> None:
    """Den første kursen i flere av candlene er bunnen eller toppen."""
    candles, feed = LiveCandles(), PriceFeed()
    path = [(0, 1.10), (1, 1.09), (3, 1.11), (5, 1.08), (8, 1.10), (10, 1.13), (14, 1.10)]
    path += [(15, 1.07), (18, 1.10), (20, 1.14), (25, 1.06), (29, 1.10), (30, 1.10)]

    closed = [
        done
        for minute, bid in path
        for event in _split(feed, minute, bid, parts)
        for done in candles.on_spot(event, DIGITS, bid, (HOUR + minute) * 60)
    ]

    assert [done.period for done in closed].count(M15) == 2 and len(closed) == 8
    assert [done.seen for done in closed] == [(d.candle.low, d.candle.high) for d in closed]
    for done in closed:
        start = done.candle.timestamp.timestamp() / 60 - HOUR
        bids = [b for minute, b in path if 0 <= minute - start < PERIOD_MINUTES[done.period]]
        assert done.candle.close == bids[-1]
        assert done.before == [b for b in bids if b != bids[-1] or len(bids) == 1][-1]


def test_price_belongs_to_the_bar_it_came_with_when_the_clock_is_late() -> None:
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(0, 1.10)])
    candles.on_spot(feed.message(15, 1.12), DIGITS, 1.12, (HOUR + 15) * 60 - 0.3)
    _feed(candles, feed, [(16, 1.11)])

    closed = _feed(candles, feed, [(30, 1.10)])

    assert closed[0][M15].seen == (1.11, 1.12)


def test_prices_from_before_a_new_login_are_counted() -> None:
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(0, 1.10), (3, 1.09), (6, 1.12)])
    candles.on_login()
    _feed(candles, feed, [(9, 1.10)])

    closed = _feed(candles, feed, [(15, 1.10)])

    assert closed[0][M15].seen == (1.09, 1.12)


def test_prices_of_closed_candles_are_not_kept() -> None:
    """Ellers vokser minnet hele uka. Et symbol uten barer får ingen candler."""
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(minute, 1.10) for minute in range(0, 600, 5)])
    quote = feed.message(600, 1.10, periods=())
    quote.symbolId = SID + 1
    candles.on_spot(quote, DIGITS, 1.10, (HOUR + 600) * 60)

    assert {key: len(kept) for key, kept in candles._seen.items()} == {
        (SID, period): 1 for period in (M5, M15, H1)
    }


def test_message_without_bid_is_not_a_price_the_bot_got() -> None:
    """Siste bid er fra før candlen begynte."""
    event = PriceFeed().message(0, 1.1000, periods=(M15,))
    event.ClearField("bid")
    candles = LiveCandles()

    candles.on_spot(event, DIGITS, 1.1000, HOUR * 60)
    (done,) = candles.on_spot(PriceFeed().message(15, 1.2), DIGITS, 1.2, (HOUR + 15) * 60)

    assert done.seen is None


def test_late_message_for_the_previous_candle_is_ignored() -> None:
    candles = LiveCandles()
    late = PriceFeed().message(14, 1.5)
    _feed(candles, PriceFeed(), [(0, 1.1000), (15, 1.1001)])

    assert candles.on_spot(late, DIGITS, 1.5, (HOUR + 15) * 60) == []
    _feed(candles, PriceFeed(), [(14.9, 1.5)], periods=())  # også når kursen kommer alene
    closed = _feed(candles, PriceFeed(), [(30, 1.1002)])

    assert closed[0][M15].candle.close == 1.1001


def test_other_periods_are_ignored() -> None:
    live = LiveCandles()
    for minute in (HOUR, HOUR + 1):
        event = ProtoOASpotEvent()
        event.ctidTraderAccountId, event.symbolId = 1, SID
        row = event.trendbar.add()
        row.period, row.utcTimestampInMinutes, row.volume, row.low = 1, minute, 1, 110000  # M1

        assert live.on_spot(event, DIGITS, 1.1, minute * 60) == []

    assert live.closed(SID, 1) == []


# ─────────────────────────────────────────────────────────────
# Historikk og nye innlogginger
# ─────────────────────────────────────────────────────────────


def test_history_replaces_what_the_bot_built_itself() -> None:
    candles = LiveCandles()
    _feed(candles, PriceFeed(), [(0, 1.1000), (14, 1.1005), (15, 1.1006), (30, 1.1007)])

    candles.load_history(SID, M15, [_candle(-15, 1.09), _candle(0, 1.2)])

    assert [c.close for c in candles.closed(SID, M15)] == [1.09, 1.2, 1.1006]


def test_history_does_not_close_the_running_candle() -> None:
    """Historikken kan komme etter den første prismeldingen."""
    candles, feed = LiveCandles(), PriceFeed()
    _feed(candles, feed, [(16, 1.1000)])

    candles.load_history(SID, M15, [_candle(0, 1.09), _candle(15, 1.5)])
    _feed(candles, feed, [(29, 1.1003), (30, 1.1004)])

    assert [c.close for c in candles.closed(SID, M15)] == [1.09, 1.1003]


def test_new_login_starts_over() -> None:
    """PC-en har sovet. Regnet over hullet ville ATR tatt med hele bevegelsen
    imens som én candle, og for 5 minutter finnes det ingen historikk."""
    candles = LiveCandles()
    _feed(candles, PriceFeed(), [(0, 1.1000), (15, 1.1001), (16, 1.1002)])

    candles.on_login()
    closed = _feed(candles, PriceFeed(), [(480, 1.2000)])

    assert closed == [{}]
    assert candles.closed(SID, M5) == candles.closed(SID, M15) == []


def test_only_the_last_fifty_are_kept() -> None:
    candles = LiveCandles()

    candles.load_history(SID, M15, [_candle(15 * i, 1 + i / 1000) for i in range(-60, 0)])

    assert [c.close for c in candles.closed(SID, M15)][::49] == [0.95, 0.999]


# ─────────────────────────────────────────────────────────────
# Indikatorene
# ─────────────────────────────────────────────────────────────


def test_indicators_use_the_same_formulas_as_before() -> None:
    bars = [_candle(15 * i, 1.1 + 0.001 * (i % 7), spread=0.002 + i * 1e-5) for i in range(40)]
    engine = EntryEngine.__new__(EntryEngine)
    engine.candle_buffers = {SID: CandleBuffer()}
    engine.candle_buffers[SID].candles.extend(bars)
    engine.ema9, engine.atr14 = {}, {}

    engine._update_indicators(SID)

    assert ema9(bars) == pytest.approx(engine.ema9[SID])
    assert atr14(bars) == pytest.approx(engine.atr14[SID][-1])


def test_atr_needs_fifteen_candles() -> None:
    bars = [_candle(15 * i, 1.1) for i in range(15)]

    assert atr14(bars[:14]) is None
    assert atr14(bars) == pytest.approx(0.002)
    assert ema9([]) == []


def test_low_as_close_inflated_the_atr() -> None:
    """Med close = low måles hver candle fra bunnen av den forrige."""
    right = [_candle(15 * i, 1.1 + 0.001 * (i % 2)) for i in range(30)]
    low_as_close = [Candle(c.open, c.high, c.low, c.low, 0, c.timestamp) for c in right]

    assert (atr14(low_as_close) or 0) > 1.2 * (atr14(right) or 1)


# ─────────────────────────────────────────────────────────────
# Bekreftelsen
# ─────────────────────────────────────────────────────────────

RULES = ConfirmationConfig()


def _quiet(count: int, minutes: int, spread: float = 0.001) -> list[Candle]:
    """`count` candler uten retning, fram til `HOUR`."""
    return [_candle(-minutes * i, 1.1, spread=spread) for i in range(count, 0, -1)]


def _mirror(candles: list[Candle], around: float = 1.1) -> list[Candle]:
    """Samme candler opp ned."""
    up = 2 * around
    return [
        Candle(up - c.open, up - c.low, up - c.high, up - c.close, 0, c.timestamp) for c in candles
    ]


def _bounce(low: float, close: float) -> Candle:
    return Candle(1.1, 1.1005, low, close, 0, bar_start(HOUR))


def _confirm(
    m15: list[Candle],
    m5: list[Candle],
    *,
    is_buy: bool = True,
    zone: tuple[float, float] = (1.0980, 1.0990),
) -> Confirmation | None:
    """Poengene til den siste candlen i `m15`."""
    return confirm(m15, m5, is_buy=is_buy, zone=zone, rules=RULES)


@pytest.mark.parametrize(
    ("low", "close", "expected"),
    [
        (1.0985, 1.1004, (False, True, True)),  # avvist, liten kropp
        (1.0985, 1.1005, (True, True, True)),  # avvist, stor nok kropp
        (1.0995, 1.1004, (False, False, True)),  # var aldri nede i sonen
        (1.0985, 1.0990, (True, False, False)),  # lukket nederst, EMA faller
    ],
)
def test_buy_and_sell_are_judged_the_same_way(
    low: float, close: float, expected: tuple[bool, bool, bool]
) -> None:
    m15 = [*_quiet(20, 15), _bounce(low, close)]
    m5 = _quiet(20, 5, spread=0.0008)  # ATR 0,0016; kroppen må være 0,00048

    buy = _confirm(m15, m5)
    sell = _confirm(_mirror(m15), _mirror(m5), is_buy=False, zone=(1.1010, 1.1020))

    assert buy is not None and sell is not None
    assert (buy.body, buy.wick, buy.ema) == expected
    assert (sell.body, sell.wick, sell.ema) == expected
    assert (buy.score, buy.gradient) == (sum(expected), pytest.approx(-sell.gradient))


def test_gradient_is_measured_in_15_minute_atr() -> None:
    m15 = [*_quiet(20, 15), _bounce(1.0985, 1.1005)]

    points = _confirm(m15, _quiet(20, 5, spread=0.0001))

    assert points is not None
    # EMA9 tar en femdel av bevegelsen på 0,0005. ATR var 0,002, og også denne
    # candlen går 0,002 fra topp til bunn.
    assert points.gradient == pytest.approx(0.0001 / 0.002)


@pytest.mark.parametrize("is_buy", [True, False], ids=["kjøp", "salg"])
def test_flat_candle_is_not_a_rejection(is_buy: bool) -> None:
    m15 = [*_quiet(20, 15), Candle(1.1, 1.1, 1.1, 1.1, 0, bar_start(HOUR))]

    points = _confirm(m15, [], is_buy=is_buy, zone=(1.0990, 1.1010))

    assert points is not None and not points.wick


def test_missing_atr_gives_no_points_for_body_and_ema() -> None:
    """Før ble gradienten delt på 1, og alt kunne bestå."""
    m15 = [*_quiet(5, 15), _bounce(1.0985, 1.1005)]

    points = _confirm(m15, [])

    assert points is not None
    assert (points.body, points.wick, points.ema) == (False, True, False)


def test_five_minute_atr_is_estimated_right_after_startup() -> None:
    """ATR er 0,002 på 15 minutter, altså rundt 0,00115 på 5. Kroppen må være
    30 % av det, 0,00035."""
    small, large = (
        _confirm([*_quiet(20, 15), _bounce(1.0985, close)], []) for close in (1.1003, 1.1004)
    )

    assert small is not None and large is not None
    assert (small.body, large.body) == (False, True)


def test_first_candle_cannot_be_confirmed() -> None:
    assert _confirm([_candle(0, 1.1)], []) is None


# ─────────────────────────────────────────────────────────────
# Fila
# ─────────────────────────────────────────────────────────────


def test_log_has_one_line_per_candle(tmp_path: Path) -> None:
    log = CandleLog(tmp_path / "candles")

    log.write("bot", "GOLD", [(M15, _candle(0, 1.1))], bid=1.2, ask=1.3)
    log.write("megler", "GOLD", [(M15, _candle(0, 1.1)), (H1, _candle(-60, 1.1))])
    log.write("megler", "GOLD", [])

    (path,) = (tmp_path / "candles").iterdir()
    assert path.name == f"{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [(r["src"], r["p"], r["t"]) for r in rows] == [
        ("bot", 15, "2026-06-21T00:00Z"),
        ("megler", 15, "2026-06-21T00:00Z"),
        ("megler", 60, "2026-06-20T23:00Z"),
    ]
    written = datetime.fromisoformat(rows[0].pop("at"))
    assert abs(datetime.now(timezone.utc) - written) < timedelta(minutes=1)
    assert rows[0] == {
        "t": "2026-06-21T00:00Z",
        "s": "GOLD",
        "p": 15,
        "src": "bot",
        "o": 1.1,
        "h": pytest.approx(1.101),
        "l": pytest.approx(1.099),
        "c": 1.1,
        "bid": 1.2,
        "ask": 1.3,
    }


def test_reader_skips_a_line_that_was_cut_short(tmp_path: Path) -> None:
    CandleLog(tmp_path).write("bot", "GOLD", [(M15, _candle(0, 1.1))])
    (file,) = tmp_path.iterdir()
    line = file.read_text()
    file.write_text(line[:20] + "\n" + line)

    assert [row["s"] for row in read_candle_log(tmp_path)] == ["GOLD"]
    assert list(read_candle_log(tmp_path, since="9999-01-01")) == []
