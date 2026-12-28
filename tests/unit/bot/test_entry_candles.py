"""Tester for hvordan EntryEngine bruker candlene med riktig sluttkurs.

Med `candles.close: low` handler boten som før, og de nye candlene følger bare
med. Med `bid` styrer de.
"""

# pyright: reportAttributeAccessIssue=false

from __future__ import annotations

import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock

import pytest

from bedrock.bot.candles import CandleLog, atr14, bar_start, confirm, ema9
from bedrock.bot.config import BotConfig, CandlesConfig, ConfirmationConfig
from bedrock.bot.ctrader_client import H1_PERIOD, M5_PERIOD, M15_PERIOD
from bedrock.bot.entry import EntryEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle
from tests.unit.bot.price_messages import HOUR, SID, PriceFeed, history

SIGNAL = {
    "id": "eurusd-buy",
    "instrument": "EURUSD",
    "direction": "buy",
    "entry_zone": [1.0980, 1.0990],
}


class Rig:
    """EntryEngine med en klient som husker siste kurs, slik den ekte gjør."""

    def __init__(
        self, folder: Path, *, close: Literal["low", "bid"] = "low", shadow: bool = True
    ) -> None:
        self.client = MagicMock()
        self.client.symbol_map = {"EURUSD": SID}
        self.client.symbol_digits = {SID: 5}
        self.client.last_bid, self.client.last_ask = {}, {}
        self.client.spread_history = {SID: deque()}
        self.client.price_feed_sids = {}
        self.managed: list[Candle] = []
        self.engine = EntryEngine(
            client=self.client,
            safety=SafetyMonitor(state_path=folder / "daily.json"),
            config=BotConfig().reloadable,
            active_states=[],
            manage_open_positions=lambda _sid, candle: self.managed.append(candle),
            stats_path=folder / "stats.json",
            trade_log_path=folder / "signal_log.json",
            candles=CandlesConfig(close=close, shadow=shadow),
            candle_log=CandleLog(folder / "candles"),
        )
        self.engine.on_symbols_ready(self.client)
        self.feed = PriceFeed()

    def quote(self, minute: float, bid: float, **kwargs: Any) -> None:
        self.client.last_bid[SID], self.client.last_ask[SID] = bid, round(bid + 0.0002, 5)
        self.engine.on_spot(self.feed.message(minute, bid, **kwargs))

    def play(self, *path: tuple[float, float]) -> None:
        for minute, bid in path:
            self.quote(minute, bid)

    def candle_rows(self, folder: Path) -> list[dict[str, Any]]:
        files = sorted((folder / "candles").glob("*.jsonl"))
        return [json.loads(row) for f in files for row in f.read_text("utf-8").splitlines()]


def _market(hours: int = 5) -> list[tuple[float, float]]:
    """Fire kurser per kvarter i et marked som går opp og ned."""
    return [
        (15 * q + step, round(1.1 + 0.0004 * ((q * 7 + i * 5) % 11 - 5), 5))
        for q in range(4 * hours)
        for i, step in enumerate((0, 4, 9, 14))
    ]


def _low_path_state(rig: Rig) -> tuple[Any, ...]:
    """Alt den gamle regningen etterlater seg."""
    engine = rig.engine
    buffers = (engine.candle_buffers, engine.m5_candle_buffers, engine.h1_candle_buffers)
    return (
        rig.managed,
        [list(b[SID].candles) for b in buffers],
        [(b[SID].current_ts, b[SID].current_close) for b in buffers],
        (engine.ema9, engine.atr14, engine.ema9_h1, engine.atr14_h1, engine.atr14_5m),
        engine._confirmation_stats,
    )


# ─────────────────────────────────────────────────────────────
# Skygge: boten handler som før
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("broken", [False, True], ids=["virker", "feiler"])
def test_shadow_does_not_change_what_the_bot_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    without, with_shadow = Rig(tmp_path / "a", shadow=False), Rig(tmp_path / "b")
    if broken:
        monkeypatch.setattr(
            with_shadow.engine.live_candles, "on_spot", MagicMock(side_effect=RuntimeError)
        )
    answers = []
    for rig in (without, with_shadow):
        rig.play(*_market())
        candle = rig.managed[-1]
        answers.append(rig.engine._check_confirmation(SIGNAL, SID, candle, min_score=2))

    assert _low_path_state(with_shadow) == _low_path_state(without)
    assert answers[0] == answers[1]
    assert all(c.close == c.low for c in with_shadow.managed)


def test_failing_shadow_says_so_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(tmp_path)
    broken = MagicMock(side_effect=RuntimeError)
    monkeypatch.setattr(rig.engine.live_candles, "on_spot", broken)

    rig.play((0, 1.1), (15, 1.1), (30, 1.1), (45, 1.1))

    assert len(rig.managed) == 3
    assert [r.levelname for r in caplog.records if "[CANDLE-SKYGGE]" in r.message] == ["ERROR"]
    broken.assert_called_once()


def test_shadow_logs_what_the_right_close_would_say(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Kjøpet avvises i sonen og lukker øverst. Med low som close får det aldri
    poenget for avvisning."""
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path)
    rig.play(*_market(), (300, 1.1), (305, 1.0985), (314, 1.1010), (315, 1.1011))

    rig.engine._check_confirmation(SIGNAL, SID, rig.managed[-1], min_score=2)

    old, new = (m for m in caplog.messages if m.startswith(("[BEKREFT] ", "[BEKREFT-SKYGGE] ")))
    assert old.startswith("[BEKREFT] eurusd-buy score=2/3") and "wick=✗" in old
    assert new.startswith("[BEKREFT-SKYGGE] eurusd-buy score=3/3") and "wick=✓" in new
    right = atr14(rig.engine.live_candles.closed(SID, M15_PERIOD))
    used = rig.engine.get_atr14(SID)
    assert new.endswith(f"close=1.10100 ATR={right:.5f} (nå {used:.5f})")


@pytest.mark.parametrize("away", [0, 6 * 60], ids=["uten brudd", "PC-en sov i seks timer"])
def test_shadow_says_what_the_bot_would_have_said_with_the_right_close(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, away: int
) -> None:
    """Samme kurser til en bot der low styrer, og en der bid styrer. Skyggen skal
    gi de samme poengene som den andre, candle for candle, også mens det er for
    få 5-minutters candler etter en innlogging."""
    caplog.set_level(logging.INFO)
    market = _market(hours=20)

    def points(close: Literal["low", "bid"], prefix: str) -> dict[Any, list[str]]:
        (tmp_path / close).mkdir()
        rig = Rig(tmp_path / close, close=close)
        said: dict[Any, list[str]] = {}

        def ask(_sid: int, candle: Candle) -> None:
            caplog.clear()
            for direction in ("buy", "sell"):
                signal = {**SIGNAL, "direction": direction}
                rig.engine._check_confirmation(signal, SID, candle, min_score=2)
            lines = [m.split(")")[0] for m in caplog.messages if m.startswith(prefix + " ")]
            if lines:
                said[candle.timestamp] = [line.removeprefix(prefix) for line in lines]

        rig.engine.set_manage_open_positions(ask)
        rig.play(*market[:320])
        if away:
            rig.engine.on_symbols_ready(rig.client)
        rig.play(*((minute + away, bid) for minute, bid in market[320:]))
        return said

    shadow, real = points("low", "[BEKREFT-SKYGGE]"), points("bid", "[BEKREFT]")

    # Rett etter en innlogging er low-regningen klar én candle senere, og før
    # det spør den ikke skyggen.
    assert len(real) - (2 if away else 1) <= len(shadow) <= len(real)
    assert shadow == {candle: real[candle] for candle in shadow}
    assert len({line for lines in real.values() for line in lines}) > 20


@pytest.mark.parametrize(("close", "prefix"), [("low", "[BEKREFT-SKYGGE]"), ("bid", "[BEKREFT]")])
def test_points_are_given_for_the_candles_and_the_zone_of_the_signal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, close: Literal["low", "bid"], prefix: str
) -> None:
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, close=close)
    said, expected = [], []

    def judge(_sid: int, candle: Candle) -> None:
        m15, m5 = (rig.engine.live_candles.closed(SID, p) for p in (M15_PERIOD, M5_PERIOD))
        for direction, zone in (("buy", [1.0980, 1.0990]), ("sell", [1.1010, 1.1020])):
            caplog.clear()
            signal = {**SIGNAL, "direction": direction, "entry_zone": zone}
            rig.engine._check_confirmation(signal, SID, candle, min_score=2)
            line = next((m for m in caplog.messages if m.startswith(prefix + " ")), None)
            if line is not None:
                said.append(line.removeprefix(f"{prefix} eurusd-buy ").split(" close=")[0])
                rules = ConfirmationConfig()
                points = confirm(m15, m5, is_buy=direction == "buy", zone=zone, rules=rules)
                expected.append(str(points))

    rig.engine.set_manage_open_positions(judge)
    rig.play(*_market(hours=20))

    assert len(said) > 120
    assert said == expected


def test_shadow_without_the_candle_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path)
    rig.play(*_market())
    other = Candle(1.1, 1.1, 1.1, 1.1, 0, bar_start(HOUR - 15))

    rig.engine._check_confirmation(SIGNAL, SID, other, min_score=2)

    assert "[BEKREFT-SKYGGE] eurusd-buy mangler candlen" in caplog.text


# ─────────────────────────────────────────────────────────────
# Opptaket
# ─────────────────────────────────────────────────────────────


def test_recorder_writes_the_candles_the_bot_built(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.play((0, 1.1), (14, 1.1005))
    rig.quote(15, 1.1007, sent=15.5)

    (row,) = (r for r in rig.candle_rows(tmp_path) if r["p"] == 15)
    assert (row["src"], row["s"], row["c"]) == ("bot", "EURUSD", 1.1005)
    assert (row["before"], row["bid"], row["ask"]) == (1.1, 1.1007, 1.1009)
    assert row["seen"] == [1.1, 1.1005]
    assert row["sent"] == (HOUR + 15.5) * 60_000


def test_recorder_writes_each_finished_broker_candle_once(tmp_path: Path) -> None:
    """Meglerens candler kommer på nytt ved hver innlogging. Den som pågår, har
    ennå ikke riktig close."""
    rig = Rig(tmp_path)
    now = int(time.time() // 60)
    week, two_hours, one_hour, running = (
        Candle(1.1, 1.102, 1.099, 1.101, 0, bar_start(now - m)) for m in (7 * 24 * 60, 120, 60, 5)
    )

    rig.engine.on_historical_bars(history(M15_PERIOD, [week, two_hours, running]))
    rig.engine.on_historical_bars(history(M15_PERIOD, [two_hours, one_hour, running]))

    rows = rig.candle_rows(tmp_path)
    assert {(r["src"], r["p"], r["c"]) for r in rows} == {("megler", 15, 1.101)}
    assert [r["t"] for r in rows] == [
        f"{c.timestamp:%Y-%m-%dT%H:%MZ}" for c in (week, two_hours, one_hour)
    ]


@pytest.mark.parametrize("close", ["low", "bid"])
def test_candles_from_before_a_new_login_are_gone(
    tmp_path: Path, close: Literal["low", "bid"]
) -> None:
    """PC-en sov i en time. Candlen som pågikk, er ikke hel, og blir ikke
    skrevet."""
    rig = Rig(tmp_path, close=close)
    rig.play((0, 1.1), (15, 1.1), (16, 1.1005))

    rig.engine.on_symbols_ready(rig.client)
    rig.play((75, 1.2))

    assert rig.engine.live_candles.closed(SID, M15_PERIOD) == []
    assert [r["t"][-6:] for r in rig.candle_rows(tmp_path) if r["p"] == 15] == ["00:00Z"]


def test_nothing_is_followed_or_recorded_when_the_shadow_is_off(tmp_path: Path) -> None:
    rig = Rig(tmp_path, shadow=False)

    rig.play(*_market(hours=1))

    assert rig.engine.live_candles.closed(SID, M15_PERIOD) == []
    assert rig.candle_rows(tmp_path) == []


@pytest.mark.parametrize("close", ["low", "bid"])
def test_bot_goes_on_when_the_candles_cannot_be_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    close: Literal["low", "bid"],
) -> None:
    rig = Rig(tmp_path, close=close)
    broken = MagicMock(side_effect=OSError("disken er full"))
    monkeypatch.setattr(rig.engine._candle_log, "write", broken)

    rig.play((0, 1.1), (15, 1.1), (30, 1.1), (45, 1.1))

    assert len(rig.managed) == 3
    assert [r.levelname for r in caplog.records if "[CANDLE-LOGG]" in r.message] == ["ERROR"]
    broken.assert_called_once()


# ─────────────────────────────────────────────────────────────
# Historikken
# ─────────────────────────────────────────────────────────────


def test_low_mode_only_uses_the_last_hours_of_the_history(tmp_path: Path) -> None:
    """Historikken går nå sju døgn tilbake. Den gamle regningen får de samme
    candlene som før, så den handler likt til den byttes ut."""
    rig = Rig(tmp_path)
    now = int(time.time() // 60)
    ages = [m for m in range(15, 7 * 24 * 60, 15) if not 6 * 60 < m < 55 * 60]  # helg imellom
    bars = [Candle(1.1, 1.1, 1.1, 1.1, 0, bar_start(now - m)) for m in reversed(ages)]

    rig.engine.on_historical_bars(history(M15_PERIOD, bars))

    assert len(rig.engine.candle_buffers[SID].candles) == 24  # seks timer
    assert len(rig.engine.live_candles.closed(SID, M15_PERIOD)) == 50


def test_low_mode_history_begins_where_it_did_before(tmp_path: Path) -> None:
    """Boten ba om 50 kvarter og fikk også candlen som pågikk da de begynte."""
    rig = Rig(tmp_path)
    now = int(time.time() // 60)
    bars = [Candle(1.1, 1.1, 1.1, 1.1, 0, bar_start(now - m)) for m in (51 * 15 + 1, 51 * 15 - 1)]

    rig.engine.on_historical_bars(history(M15_PERIOD, bars))

    assert [c.timestamp for c in rig.engine.candle_buffers[SID].candles] == [bars[1].timestamp]


def test_hourly_history_is_used_as_before(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    now = int(time.time() // 60)
    bars = [Candle(1.1, 1.1, 1.1, 1.1, 0, bar_start(now - 60 * h)) for h in range(30, 0, -1)]

    rig.engine.on_historical_bars(history(H1_PERIOD, bars))

    assert len(rig.engine.h1_candle_buffers[SID].candles) == 30
    assert len(rig.engine.live_candles.closed(SID, H1_PERIOD)) == 30
    assert rig.engine.live_candles.closed(SID, M5_PERIOD) == []


# ─────────────────────────────────────────────────────────────
# Riktig close styrer
# ─────────────────────────────────────────────────────────────


def test_bid_mode_judges_the_candle_with_the_right_close(tmp_path: Path) -> None:
    rig = Rig(tmp_path, close="bid")

    rig.play((0, 1.1000), (5, 1.0985), (14, 1.1010), (15, 1.1011))

    (candle,) = rig.managed
    assert (candle.low, candle.close) == (1.0985, 1.1010)


@pytest.mark.parametrize(
    ("sent", "close"), [(14.99, 1.1004), (15.01, 1.1)], ids=["før candlen gikk ut", "etterpå"]
)
def test_price_without_a_bar_belongs_to_the_candle_it_was_sent_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: float, close: float
) -> None:
    """Kursen kommer alene i det candlen går ut. PC-ens klokke går litt etter,
    så meglerens tidsstempel avgjør."""
    monkeypatch.setattr(time, "time", lambda: (HOUR + 14.99) * 60)
    rig = Rig(tmp_path, close="bid")
    rig.play((0, 1.1))

    rig.quote(15, 1.1004, periods=(), sent=sent)
    rig.play((15.1, 1.1008))

    (candle,) = rig.managed
    assert candle.close == close


def test_bid_mode_confirms_a_buy_that_is_rejected_from_the_zone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Samme candle og samme signal. Med low som close mangler kjøpet poenget
    for avvisning."""
    caplog.set_level(logging.INFO)
    scores = []
    for close in ("low", "bid"):
        caplog.clear()
        (tmp_path / close).mkdir()
        rig = Rig(tmp_path / close, close=close)
        rig.play(*_market(), (300, 1.1), (305, 1.0985), (314, 1.1010), (315, 1.1011))
        rig.engine._check_confirmation(SIGNAL, SID, rig.managed[-1], min_score=2)
        scores += [n for n, count in rig.engine._confirmation_stats["by_score"].items() if count]

    assert scores == [2, 3]
    assert "[BEKREFT] " in caplog.text and "SKYGGE" not in caplog.text  # bid styrer selv


def test_bid_mode_updates_the_indicators_before_the_candle_is_judged(tmp_path: Path) -> None:
    """Regel for regel ligger ATR og EMA9 i `candles.py`. Her: samme tall, og med
    candlen som nettopp lukket."""
    seen = []
    rig = Rig(tmp_path, close="bid")

    def manage(_sid: int, candle: Candle) -> None:
        closed = rig.engine.live_candles.closed(SID, M15_PERIOD)
        hourly = rig.engine.live_candles.closed(SID, H1_PERIOD)
        assert closed[-1] == candle
        seen.append(
            (
                rig.engine.get_ema9(SID) == pytest.approx(ema9(closed)[-1]),
                rig.engine.get_atr14(SID) == pytest.approx(atr14(closed)),
                rig.engine.get_atr14_h1(SID) == pytest.approx(atr14(hourly)),
            )
        )

    rig.engine.set_manage_open_positions(manage)
    rig.play(*_market(hours=20))

    assert len(seen) == 79
    assert set(seen[15:]) == {(True, True, True)}


def test_bid_mode_puts_the_history_before_the_new_candles(tmp_path: Path) -> None:
    """Et kvarter er ferdig før historikken kommer."""
    rig = Rig(tmp_path, close="bid")
    rig.play((0, 1.1), (14, 1.1005), (15, 1.1006))
    before = [Candle(1.09, 1.09, 1.09, 1.09, 0, bar_start(HOUR - 15 * i)) for i in (2, 1)]

    rig.engine.on_historical_bars(history(M15_PERIOD, before))

    closes = [c.close for c in rig.engine.candle_buffers[SID].candles]
    assert closes == [1.09, 1.09, 1.1005]


def test_bid_mode_uses_the_whole_week_of_history(tmp_path: Path) -> None:
    """Etter en helg har de siste 12,5 timene nesten ingen candler, og uten 15 av
    dem finnes ikke ATR."""
    rig = Rig(tmp_path, close="bid")
    now = int(time.time() // 60)
    ages = [m for m in range(15, 7 * 24 * 60, 15) if not 60 < m < 55 * 60]  # helg imellom
    bars = [
        Candle(1.1, 1.102, 1.099, 1.101, 0, bar_start((now - m) // 15 * 15)) for m in reversed(ages)
    ]

    rig.engine.on_historical_bars(history(M15_PERIOD, bars))

    assert len(rig.engine.candle_buffers[SID].candles) == 50
    assert rig.engine.get_atr14(SID) == pytest.approx(0.003)
