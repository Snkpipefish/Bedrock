"""Hold tabellene med timebarer oppdatert (Yahoo, ett kall om gangen).

Valuta hentes hver gang. For råvarer og indekser hentes kontrakten som er mest
omsatt. Én gang i døgnet sjekkes det om det er blitt en annen, og Yahoos løpende
serie, som bare brukes til eldre historikk, hentes samtidig.

Første gang hentes all historikken Yahoo gir ut (to år). Siden hentes de siste
dagene på nytt, så timen som pågikk sist blir hel, og hull etter at PC-en har
vært av, blir fylt.
"""

from __future__ import annotations

import time
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

import pandas as pd
import structlog

from bedrock.config.price_bars import HourlyFetchConfig, PriceBarsConfig
from bedrock.data.session_bars import SessionRule, build_session_bars, finished_sessions
from bedrock.data.store import DataStore
from bedrock.fetch.futures import FuturesSpec
from bedrock.fetch.yahoo import HOURLY_HISTORY_DAYS, YahooFetchError, fetch_yahoo_hourly

_log = structlog.get_logger(__name__)

# Omsetningen sammenlignes i så mange ferdige økter, så ett hull hos Yahoo ikke
# bytter kontrakt. Ei uke dekker dem også over en helg med helligdag.
_VOLUME_SESSIONS = 3
_VOLUME_DAYS = 8


@dataclass(frozen=True)
class HourlyResult:
    """Hva som skjedde for ett instrument. `error` er None når det gikk bra."""

    instrument: str
    error: str | None = None


class NoBarsError(YahooFetchError):
    """Yahoo svarte, men har ingen barer for serien."""


class _Yahoo:
    """Ett kall om gangen, med pause mellom."""

    def __init__(self, now: datetime, pause_sec: float, sleep: Callable[[float], None]) -> None:
        self._now, self._pause_sec, self._sleep = now, pause_sec, sleep
        self._called = False

    def hourly(self, ticker: str, days: int) -> pd.DataFrame:
        """Tom når Yahoo ikke har serien, som når en kontrakt er utløpt (404).
        Andre feil går videre, så et nettverksbrudd ikke bytter kontrakt."""
        if self._called:
            self._sleep(self._pause_sec)
        self._called = True
        start = self._now - timedelta(days=min(days, HOURLY_HISTORY_DAYS))
        try:
            return fetch_yahoo_hourly(ticker, start.date(), self._now.date())
        except YahooFetchError as exc:
            if _http_status(exc) != 404:
                raise
            return pd.DataFrame()


def refresh_hourly_prices(
    store: DataStore,
    tickers: Mapping[str, str],
    config: PriceBarsConfig,
    *,
    now: datetime,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[HourlyResult]:
    """Hent timebarer for hvert instrument i `tickers` (id → Yahoos løpende serie).

    Feiler ett instrument, fortsetter resten. Er fristen ute, eller svarer Yahoo
    at det er for mange kall, hoppes de gjenværende over og tas neste gang.
    Timehentingen av `prices` bruker samme tjeneste og skal ikke bli stengt ute.
    """
    yahoo = _Yahoo(now, config.hourly.pause_sec, sleep)
    results: list[HourlyResult] = []
    started = clock()
    stopped = ""
    for instrument, ticker in tickers.items():
        if not stopped and clock() - started > config.hourly.deadline_sec:
            stopped = "fristen er ute"
        if stopped:
            results.append(HourlyResult(instrument, error=stopped))
            continue
        error = None
        try:
            _refresh_one(store, yahoo, instrument, ticker, config, now)
        except Exception as exc:  # også et avbrutt eller uventet svar fra Yahoo
            error = str(exc) or type(exc).__name__
            _log.warning("hourly_prices.failed", instrument=instrument, error=error)
            if _http_status(exc) == 429:
                stopped = "for mange kall til Yahoo"
        results.append(HourlyResult(instrument, error))
    return results


def _http_status(exc: Exception) -> int | None:
    """HTTP-koden Yahoo svarte med, når det var det som feilet."""
    return exc.__cause__.code if isinstance(exc.__cause__, urllib.error.HTTPError) else None


def _refresh_one(
    store: DataStore,
    yahoo: _Yahoo,
    instrument: str,
    ticker: str,
    config: PriceBarsConfig,
    now: datetime,
) -> None:
    """Oppdater seriene dagsbarene for ett instrument bygges av."""
    spec = config.contracts.get(instrument)
    current, checked_on = store.get_price_contract(instrument) or ("", None)
    if spec is None:
        if current:  # linja er tatt ut av configen
            store.forget_price_contract(instrument)
        _update(store, yahoo, instrument, ticker, config.hourly, now)
        return

    # Dagsbarene leses fra kontrakten som gjelder. Den hentes derfor først, så den
    # har dagens kurs uansett hvordan det går med resten.
    no_bars = None
    if current:
        try:
            _update(store, yahoo, instrument, current, config.hourly, now, contract=current)
        except NoBarsError as exc:  # utløpt, eller et tomt svar
            no_bars = exc
    if checked_on != now.date():
        _update(store, yahoo, instrument, ticker, config.hourly, now)
        chosen = _contract_for_today(store, yahoo, instrument, spec, config.session, now, current)
        if chosen != current:
            days = spec.history_days
            _update(store, yahoo, instrument, chosen, config.hourly, now, chosen, days)
            _log.info("hourly_prices.contract", instrument=instrument, contract=chosen)
            no_bars = None
        if no_bars is None:
            store.set_price_contract(instrument, chosen, now.date())
    if no_bars is not None:
        raise no_bars


def _update(
    store: DataStore,
    yahoo: _Yahoo,
    instrument: str,
    ticker: str,
    config: HourlyFetchConfig,
    now: datetime,
    contract: str = "",
    history_days: int = HOURLY_HISTORY_DAYS,
) -> None:
    """Hent det som mangler i én serie, og de siste dagene på nytt."""
    latest = store.latest_hourly_ts(instrument, contract=contract)
    if latest is not None:
        history_days = (now - latest).days + config.overlap_days
    bars = yahoo.hourly(ticker, history_days)
    if bars.empty:
        raise NoBarsError(f"Yahoo har ingen timebarer for {ticker}")
    store.append_hourly_prices(instrument, bars, contract=contract)


def _contract_for_today(
    store: DataStore,
    yahoo: _Yahoo,
    instrument: str,
    spec: FuturesSpec,
    rule: SessionRule,
    now: datetime,
    current: str,
) -> str:
    """Kontrakten dagsbarene skal leses fra."""
    volumes: dict[str, pd.Series] = {}
    if current:
        # Av barene som er lagret. Da betyr det ikke noe om Yahoo ikke har den
        # akkurat nå.
        own = store.get_hourly_prices(instrument, contract=current)
        volumes[current] = _finished_volume(own, rule, now)
    for contract in spec.candidates(now.date()):
        if contract != current:
            bars = yahoo.hourly(contract, _VOLUME_DAYS)
            if not bars.empty:
                volumes[contract] = _finished_volume(bars.set_index("ts"), rule, now)
    chosen = most_traded(volumes, current)
    if chosen is None:
        raise YahooFetchError(f"ingen av kontraktene for {spec.root} er omsatt hos Yahoo")
    return chosen


def _finished_volume(bars: pd.DataFrame, rule: SessionRule, now: datetime) -> pd.Series:
    """Omsetningen i hver økt som er ferdig."""
    return finished_sessions(build_session_bars(bars, rule, now), now, rule)["volume"]


def most_traded(volumes: Mapping[str, pd.Series], current: str = "") -> str | None:
    """Kontrakten med størst omsetning i de siste øktene. None når ingenting er
    omsatt.

    `current` er den som gjelder nå. En annen må ha vært større i alle øktene
    for å ta over. Ellers kunne valget vekslet fram og tilbake de dagene
    omsetningen glir over, og prisnivået med det.
    """
    recent = pd.DataFrame(volumes).fillna(0).tail(_VOLUME_SESSIONS)
    if current:
        larger = recent.gt(recent[current], axis=0).all()
        if not larger.any():
            return current
        recent = recent.loc[:, larger]
    total = recent.sum()
    return str(total.idxmax()) if total.max() > 0 else None
