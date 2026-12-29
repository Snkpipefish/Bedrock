"""Candles med riktig sluttkurs, og indikatorene som regnes av dem.

Meglerens trendbarer i sanntid mangler sluttkursen (`deltaClose`). Boten har
derfor brukt low som close på hver candle den har bygget selv. Et salg fikk da
alltid poenget for avvisning og et kjøp aldri, og ATR ble opptil en femdel for
høy. Her er close siste bid mens candlen pågikk.

Indikatorene regnes av candlene når noen spør. Slik har de alltid med candlen
som nettopp lukket.
"""

from __future__ import annotations

import json
import math
import time
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal

from bedrock.bot.config import ConfirmationConfig
from bedrock.bot.ctrader_client import H1_PERIOD, M5_PERIOD, M15_PERIOD
from bedrock.bot.state import Candle

PERIOD_MINUTES = {M5_PERIOD: 5, M15_PERIOD: 15, H1_PERIOD: 60}

_EMA_LENGTH = 9
_ATR_LENGTH = 14
_KEEP = 50  # candler per symbol og periode


def ema9(candles: Sequence[Candle]) -> list[float]:
    """EMA9 av close, én verdi per candle."""
    k = 2 / (_EMA_LENGTH + 1)
    values: list[float] = []
    for candle in candles:
        values.append(candle.close if not values else candle.close * k + values[-1] * (1 - k))
    return values


def atr14(candles: Sequence[Candle]) -> float | None:
    """ATR14 (Wilder), eller None med færre enn 15 candler."""
    ranges = [
        max(c.high - c.low, abs(c.high - before.close), abs(c.low - before.close))
        for before, c in pairwise(candles)
    ]
    if len(ranges) < _ATR_LENGTH:
        return None
    atr = sum(ranges[:_ATR_LENGTH]) / _ATR_LENGTH
    for value in ranges[_ATR_LENGTH:]:
        atr = (atr * (_ATR_LENGTH - 1) + value) / _ATR_LENGTH
    return atr


@dataclass(frozen=True)
class Confirmation:
    """Bekreftelsen av en candle i sonen. Hvert av de tre kravene gir ett poeng."""

    body: bool
    wick: bool
    ema: bool
    gradient: float

    @property
    def score(self) -> int:
        return self.body + self.wick + self.ema

    def __str__(self) -> str:
        body, wick, ema = ("✓" if ok else "✗" for ok in (self.body, self.wick, self.ema))
        return f"score={self.score}/3 body={body} wick={wick} ema={ema} (grad={self.gradient:+.3f})"


def confirm(
    m15: Sequence[Candle],
    m5: Sequence[Candle],
    *,
    is_buy: bool,
    zone: Sequence[float],
    rules: ConfirmationConfig,
) -> Confirmation | None:
    """Poengene til den siste candlen i `m15`. None før EMA9 kan regnes.

    Likt for kjøp og salg, bare speilet. Mangler ATR, gis ikke poenget som
    trenger den. De første 75 minuttene etter en innlogging er det for få
    5-minutters candler, og da anslås ATR av candlene på 15 minutter (utslaget
    vokser med roten av tiden).
    """
    if len(m15) < 2:
        return None
    candle = m15[-1]
    ema_before, ema_now = ema9(m15)[-2:]
    atr_15m = atr14(m15) or math.nan
    atr_5m = atr14(m5) or atr_15m * math.sqrt(
        PERIOD_MINUTES[M5_PERIOD] / PERIOD_MINUTES[M15_PERIOD]
    )
    middle = (candle.high + candle.low) / 2
    gradient = (ema_now - ema_before) / atr_15m
    return Confirmation(
        body=abs(candle.close - candle.open) >= rules.body_threshold_atr_pct * atr_5m,
        wick=candle.low <= zone[1] and candle.close > middle
        if is_buy
        else candle.high >= zone[0] and candle.close < middle,
        ema=gradient >= rules.ema_gradient_buy_min
        if is_buy
        else gradient <= rules.ema_gradient_sell_max,
        gradient=gradient,
    )


def bar_prices(bar: Any, digits: int) -> tuple[float, float, float, float | None]:
    """(open, high, low, close) fra en trendbar. Close er None når den mangler."""
    div = 10**digits
    low = bar.low if bar.HasField("low") else 0
    close = low + bar.deltaClose if bar.HasField("deltaClose") else None
    other = low if close is None else close
    open_ = low + bar.deltaOpen if bar.HasField("deltaOpen") else other
    high = low + bar.deltaHigh if bar.HasField("deltaHigh") else other
    return open_ / div, high / div, low / div, None if close is None else close / div


def sent_at(event: Any) -> float:
    """Når megleren sendte prismeldingen, i sekunder siden 1970.

    Meglerens klokke avgjør hvilken candle en kurs hører til, for PC-ens kan
    ligge noen tideler etter. Dokumentasjonen sier ikke om tidsstempelet er i
    sekunder eller millisekunder, men de to er aldri nær hverandre.
    """
    if not event.HasField("timestamp"):
        return time.time()
    return event.timestamp / 1000 if event.timestamp > 1e11 else float(event.timestamp)


@dataclass
class _Running:
    """Candlen som pågår. `close` er siste bid så langt, og `before` den siste
    som var ulik den."""

    start: int  # minutter siden 1970, slik megleren teller
    open: float
    high: float
    low: float
    close: float
    before: float

    def move(self, bid: float) -> None:
        if bid != self.close:  # samme kurs kan komme i flere meldinger
            self.before, self.close = self.close, bid

    def candle(self) -> Candle:
        return Candle(self.open, self.high, self.low, self.close, 0, bar_start(self.start))


@dataclass(frozen=True)
class Closed:
    """En candle som nettopp lukket, og det som trengs for å kontrollere den.

    - `before`: den siste kursen som var ulik close. Kommer en kurs alene rett
      før den nye candlen, kan den ha blitt regnet med i den gamle, og da er
      dette riktig close.
    - `seen`: laveste og høyeste bid boten fikk. Når ikke de ut til candlens
      bunn og topp, sender megleren færre kurser enn candlen bygges av, og
      stoppvakten med `close: bid` (`ExitEngine.check_stops`) ser ikke alle.
    """

    period: int
    candle: Candle
    before: float
    seen: tuple[float, float] | None


class LiveCandles:
    """De siste lukkede candlene per symbol og periode, og den som pågår."""

    def __init__(self) -> None:
        self._closed: dict[tuple[int, int], deque[Candle]] = {}
        self._running: dict[tuple[int, int], _Running] = {}
        # Laveste og høyeste bid boten har fått, per candle (når den begynte).
        # Det den fikk før en ny innlogging, teller også.
        self._seen: defaultdict[tuple[int, int], dict[int, tuple[float, float]]] = defaultdict(dict)

    def closed(self, symbol_id: int, period: int) -> list[Candle]:
        """Lukkede candler, eldst først."""
        return list(self._closed.get((symbol_id, period), ()))

    def on_login(self) -> None:
        """Forbindelsen er ny. Det kan være hull i candlene, så boten begynner på
        nytt og fyller på med meglerens historikk. For 5 minutter hentes den
        ikke, og der er det nok til ATR først etter 75 minutter."""
        self._running.clear()
        self._closed.clear()

    def load_history(self, symbol_id: int, period: int, candles: Sequence[Candle]) -> None:
        """Ta inn meglerens egne candler. De gjelder foran dem boten har bygget."""
        merged = {c.timestamp: c for c in (*self.closed(symbol_id, period), *candles)}
        running = self._running.get((symbol_id, period))
        if running is not None:  # den som pågår, lukkes av neste prismelding
            merged.pop(bar_start(running.start), None)
        self._closed[symbol_id, period] = deque((merged[ts] for ts in sorted(merged)), maxlen=_KEEP)

    def on_spot(self, event: Any, digits: int, bid: float, now: float) -> list[Closed]:
        """Ta inn én prismelding. `bid` er siste kjente bid, også fra denne
        meldingen, og `now` er når den ble sendt. Returnerer candlene som lukket."""
        if event.HasField("bid"):
            self._quote_alone(event.symbolId, bid, now, {bar.period for bar in event.trendbar})
        closed = []
        for bar in event.trendbar:
            if bar.period not in PERIOD_MINUTES:
                continue
            key = (event.symbolId, bar.period)
            start = bar.utcTimestampInMinutes
            running = self._running.get(key)
            if running is not None and start < running.start:
                continue
            open_, high, low, close = bar_prices(bar, digits)
            if close is None:
                close = min(max(bid, low), high)
            if running is None or start > running.start:
                if running is not None:
                    # Close ble satt av forrige melding. `bid` hører til den nye.
                    seen = self._seen[key]
                    done = Closed(
                        bar.period, running.candle(), running.before, seen.get(running.start)
                    )
                    self._seen[key] = {at: ends for at, ends in seen.items() if at >= start}
                    self._closed.setdefault(key, deque(maxlen=_KEEP)).append(done.candle)
                    closed.append(done)
                running = self._running[key] = _Running(start, open_, high, low, close, close)
            else:
                running.high, running.low = max(running.high, high), min(running.low, low)
                running.move(close)
        if event.HasField("bid"):
            self._saw(event, bid, now)
        return closed

    def _saw(self, event: Any, bid: float, now: float) -> None:
        """Husk kursen for candlen den hører til i hver periode. Kursen og barene
        kan komme i hver sin melding. Uten baren avgjør klokka."""
        bars = {bar.period: bar.utcTimestampInMinutes for bar in event.trendbar}
        for period, minutes in PERIOD_MINUTES.items():
            key = (event.symbolId, period)
            if key not in self._running:
                continue
            start = bars.get(period, int(now // 60) // minutes * minutes)
            low, high = self._seen[key].get(start, (bid, bid))
            self._seen[key][start] = min(low, bid), max(high, bid)

    def _quote_alone(self, symbol_id: int, bid: float, now: float, with_bar: set[int]) -> None:
        """I periodene uten trendbar hører kursen til candlen som pågår nå."""
        for period, minutes in PERIOD_MINUTES.items():
            running = self._running.get((symbol_id, period))
            if period in with_bar or running is None:
                continue
            if running.start * 60 <= now < (running.start + minutes) * 60:
                running.high, running.low = max(running.high, bid), min(running.low, bid)
                running.move(bid)


def bar_start(minutes: int) -> datetime:
    """Når en trendbar begynte."""
    return datetime.fromtimestamp(minutes * 60, tz=timezone.utc)


class CandleLog:
    """Skriver candlene til fil, én linje per candle og én fil per døgn (UTC).

    Med botens egne (`bot`) og meglerens (`megler`, lastet ved innlogging) i
    samme fil kan de sammenlignes (scripts/check_live_candles.py), og reglene
    kan kjøres på nytt på kursene boten faktisk så. Meglerens timecandler er
    dessuten fasit for dagsbarene av Yahoos (scripts/check_session_bars.py).
    """

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    def write(
        self,
        source: Literal["bot", "megler"],
        name: str,
        candles: Iterable[tuple[int, Candle]],
        **extra: Any,
    ) -> None:
        """`candles` er (periode, candle). `extra` legges på hver linje."""
        now = datetime.now(timezone.utc)
        lines = [
            json.dumps(
                {
                    "t": f"{c.timestamp:%Y-%m-%dT%H:%MZ}",
                    "s": name,
                    "p": PERIOD_MINUTES[period],
                    "src": source,
                    **{"o": c.open, "h": c.high, "l": c.low, "c": c.close},
                    "at": f"{now:%Y-%m-%dT%H:%M:%S.%fZ}",
                    **extra,
                }
            )
            for period, c in candles
        ]
        self._folder.mkdir(parents=True, exist_ok=True)
        with (self._folder / f"{now:%Y-%m-%d}.jsonl").open("a", encoding="utf-8") as fh:
            fh.writelines(line + "\n" for line in lines)


def read_candle_log(folder: Path, since: str = "") -> Iterator[dict[str, Any]]:
    """Linjene fra `CandleLog`, eldst først. `since` er første dag (ÅÅÅÅ-MM-DD)."""
    for path in sorted(folder.glob("*.jsonl")):
        if path.stem < since:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                yield json.loads(line)
            except json.JSONDecodeError:  # PC-en ble slått av midt i linja
                continue
