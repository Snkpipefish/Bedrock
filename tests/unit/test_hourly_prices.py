"""Tester for oppdateringen av timebarene (`refresh_hourly_prices`)."""

from __future__ import annotations

import http.client
import sqlite3
import urllib.error
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path

import pandas as pd
import pytest

import bedrock.fetch.hourly_prices as mod
from bedrock.config.price_bars import HourlyFetchConfig, PriceBarsConfig
from bedrock.data.store import DataStore
from bedrock.fetch.futures import FuturesSpec
from bedrock.fetch.hourly_prices import HourlyResult, refresh_hourly_prices
from bedrock.fetch.yahoo import HOURLY_HISTORY_DAYS, YahooFetchError

NOW = datetime(2026, 12, 28, 20, 40, tzinfo=timezone.utc)
TODAY = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)  # den nyeste baren Yahoo har
FX = {"EURUSD": "EURUSD=X", "USDJPY": "JPY=X", "GBPUSD": "GBPUSD=X"}
COFFEE = {"Coffee": "KC=F"}
CONFIG = PriceBarsConfig(
    hourly=HourlyFetchConfig(overlap_days=3, pause_sec=1.0, deadline_sec=100.0),
    contracts={"Coffee": FuturesSpec(root="KC", exchange="NYB", months="HKNUZ", history_days=90)},
)


def _bars(*days: str, volume: float = 1.0) -> pd.DataFrame:
    """Én bar per dag, kl. 15 når det ikke står noe klokkeslett."""
    ts = pd.to_datetime([day if " " in day else f"{day} 15:00" for day in days], utc=True)
    prices = {"open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0}
    return pd.DataFrame({"ts": ts, **prices, "volume": volume})


def _http_error(code: int) -> YahooFetchError:
    """Feilen `fetch_yahoo_prices` gir når Yahoo svarer med en feilkode."""
    error = YahooFetchError(f"HTTP {code}")
    error.__cause__ = urllib.error.HTTPError("https://yahoo", code, "", Message(), None)
    return error


class Yahoo:
    """Svarer med barer for de siste øktene, og husker hva det ble spurt om."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, date, date]] = []
        self.errors: dict[str, Exception] = {}
        self.volume: dict[str, dict[str, float]] = {}

    def __call__(self, ticker: str, from_date: date, to_date: date) -> pd.DataFrame:
        self.calls.append((ticker, from_date, to_date))
        if ticker in self.errors:
            raise self.errors[ticker]
        per_day = self.volume.get(ticker, {"2026-12-28": 1.0})
        return pd.concat([_bars(), *(_bars(day, volume=v) for day, v in per_day.items())])

    @property
    def tickers(self) -> list[str]:
        return [ticker for ticker, *_ in self.calls]


@pytest.fixture
def yahoo(monkeypatch: pytest.MonkeyPatch) -> Yahoo:
    fake = Yahoo()
    monkeypatch.setattr(mod, "fetch_yahoo_hourly", fake)
    return fake


@pytest.fixture
def store(tmp_path: Path) -> DataStore:
    return DataStore(tmp_path / "bedrock.db")


def _refresh(
    store: DataStore,
    tickers: Mapping[str, str],
    *,
    now: datetime = NOW,
    clock: Callable[[], float] = lambda: 0.0,
    sleeps: list[float] | None = None,
    config: PriceBarsConfig = CONFIG,
) -> list[HourlyResult]:
    sleep = (sleeps if sleeps is not None else []).append
    return refresh_hourly_prices(store, tickers, config, now=now, clock=clock, sleep=sleep)


# ---------------------------------------------------------------------
# Én serie
# ---------------------------------------------------------------------


def test_first_fetch_takes_all_history(store: DataStore, yahoo: Yahoo) -> None:
    results = _refresh(store, FX)

    first_day = (NOW - timedelta(days=HOURLY_HISTORY_DAYS)).date()
    assert yahoo.calls == [(ticker, first_day, NOW.date()) for ticker in FX.values()]
    assert results == [HourlyResult(name) for name in FX]
    assert store.latest_hourly_ts("EURUSD") == datetime(2026, 12, 28, 15, tzinfo=timezone.utc)


def test_next_fetch_overlaps_the_newest_bar(store: DataStore, yahoo: Yahoo) -> None:
    """Har PC-en vært av i ti dager, hentes også hullet."""
    store.append_hourly_prices("EURUSD", _bars("2026-12-18"))

    _refresh(store, FX)

    assert yahoo.calls[0] == ("EURUSD=X", date(2026, 12, 15), NOW.date())


def test_very_old_bars_do_not_ask_for_more_than_yahoo_has(store: DataStore, yahoo: Yahoo) -> None:
    store.append_hourly_prices("EURUSD", _bars("2020-01-02"))

    _refresh(store, FX)

    assert yahoo.calls[0][1] == (NOW - timedelta(days=HOURLY_HISTORY_DAYS)).date()


def test_calls_are_spaced_out(store: DataStore, yahoo: Yahoo) -> None:
    sleeps: list[float] = []

    _refresh(store, {**FX, **COFFEE}, sleeps=sleeps)

    assert sleeps == [1.0] * (len(yahoo.calls) - 1)


@pytest.mark.parametrize(
    ("error", "reported"),
    [
        (_http_error(500), "HTTP 500"),
        (http.client.BadStatusLine("tull"), "tull"),  # svaret brytes av
        (TypeError(), "TypeError"),  # svaret har en annen form enn ventet
    ],
)
def test_one_failing_instrument_does_not_stop_the_rest(
    store: DataStore, yahoo: Yahoo, error: Exception, reported: str
) -> None:
    yahoo.errors = {"JPY=X": error}

    results = _refresh(store, FX)

    assert [r.error for r in results] == [None, reported, None]
    assert store.latest_hourly_ts("GBPUSD") is not None


def test_locked_database_is_reported_per_instrument(
    store: DataStore, yahoo: Yahoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(*_args: object, **_kwargs: object) -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "append_hourly_prices", locked)

    assert [r.error for r in _refresh(store, FX)] == ["database is locked"] * 3


def test_stops_asking_when_the_deadline_has_passed(store: DataStore, yahoo: Yahoo) -> None:
    clock = iter([0.0, 0.0, 101.0, 102.0])

    results = _refresh(store, FX, clock=lambda: next(clock))

    assert yahoo.tickers == ["EURUSD=X"]
    assert [r.error for r in results] == [None, "fristen er ute", "fristen er ute"]


# ---------------------------------------------------------------------
# Kontrakten som er mest omsatt
# ---------------------------------------------------------------------

SESSIONS = ("2026-12-22", "2026-12-23", "2026-12-24")


def _traded(yahoo: Yahoo, **volumes: tuple[float, float, float]) -> None:
    """Omsetningen i de tre siste ferdige øktene. Økta 28. desember pågår."""
    yahoo.volume = {
        f"{name}.NYB": {**dict(zip(SESSIONS, v, strict=True)), "2026-12-28": 0.0}
        for name, v in volumes.items()
    }


def test_most_traded_contract_is_fetched_and_remembered(store: DataStore, yahoo: Yahoo) -> None:
    _traded(yahoo, KCH27=(500, 500, 500), KCK27=(200, 200, 200))
    yahoo.errors = {"KCZ26.NYB": _http_error(404)}  # utløpt

    results = _refresh(store, COFFEE)

    assert results == [HourlyResult("Coffee")]
    assert store.get_price_contract("Coffee") == ("KCH27.NYB", NOW.date())
    assert yahoo.tickers == ["KC=F", "KCZ26.NYB", "KCH27.NYB", "KCK27.NYB", "KCH27.NYB"]
    # En uke er nok til å se tre ferdige økter, også over jul. Bare den valgte
    # lagres, og med historikken den trenger.
    assert yahoo.calls[1][1] == (NOW - timedelta(days=8)).date()
    assert yahoo.calls[-1][1] == (NOW - timedelta(days=90)).date()
    assert store.latest_hourly_ts("Coffee", contract="KCH27.NYB") is not None
    assert store.latest_hourly_ts("Coffee", contract="KCK27.NYB") is None


def test_same_day_only_the_chosen_contract_is_fetched(store: DataStore, yahoo: Yahoo) -> None:
    _traded(yahoo, KCZ26=(0, 0, 0), KCH27=(500, 500, 500), KCK27=(200, 200, 200))
    _refresh(store, COFFEE)
    yahoo.calls.clear()

    _refresh(store, COFFEE, now=NOW + timedelta(hours=1))

    assert yahoo.tickers == ["KCH27.NYB"]


@pytest.mark.parametrize(
    ("current", "march", "may", "chosen"),
    [
        ("KCH27.NYB", (300, 300, 300), (400, 500, 600), "KCK27.NYB"),
        ("KCH27.NYB", (500, 300, 100), (200, 400, 600), "KCH27.NYB"),  # to av tre
        ("KCK27.NYB", (500, 300, 400), (400, 500, 300), "KCK27.NYB"),  # og ikke tilbake
        ("KCK27.NYB", (500, 500, 500), (400, 400, 400), "KCH27.NYB"),  # byttet for tidlig
        ("KCZ26.NYB", (300, 300, 300), (100, 100, 800), "KCK27.NYB"),  # utløpt: størst i alt
    ],
)
def test_next_day_another_contract_must_be_larger_in_every_session(
    store: DataStore,
    yahoo: Yahoo,
    current: str,
    march: tuple[float, float, float],
    may: tuple[float, float, float],
    chosen: str,
) -> None:
    store.set_price_contract("Coffee", current, date(2026, 12, 27))
    _traded(yahoo, KCH27=march, KCK27=may)
    yahoo.errors = {"KCZ26.NYB": _http_error(404)}

    results = _refresh(store, COFFEE)

    assert results == [HourlyResult("Coffee")]
    assert store.get_price_contract("Coffee") == (chosen, NOW.date())
    assert yahoo.tickers.count(current) == 1


def test_holiday_does_not_count_as_a_session(store: DataStore, yahoo: Yahoo) -> None:
    """Fredag 1. juledag er over, og mandagen har ikke begynt. Mai var størst
    onsdag og torsdag og i noen få handler kvelden før jul, men ikke tirsdag."""
    store.set_price_contract("Coffee", "KCH27.NYB", date(2026, 12, 24))
    _traded(yahoo, KCZ26=(0, 0, 0), KCH27=(500, 300, 300), KCK27=(200, 400, 400))
    for volumes in yahoo.volume.values():
        del volumes["2026-12-28"]
    yahoo.volume["KCK27.NYB"]["2026-12-24 23:00"] = 5.0

    _refresh(store, COFFEE, now=datetime(2026, 12, 25, 22, 40, tzinfo=timezone.utc))

    assert store.get_price_contract("Coffee") == ("KCH27.NYB", date(2026, 12, 25))


def test_contract_that_no_longer_trades_is_replaced(store: DataStore, yahoo: Yahoo) -> None:
    """Yahoo svarer fortsatt for den, men uten barer for de siste øktene."""
    store.set_price_contract("Coffee", "KCZ26.NYB", date(2026, 12, 27))
    _traded(yahoo, KCH27=(500, 500, 500), KCK27=(200, 200, 200))
    yahoo.volume["KCZ26.NYB"] = {"2026-12-21": 900.0}

    _refresh(store, COFFEE)

    assert store.get_price_contract("Coffee") == ("KCH27.NYB", NOW.date())


def test_session_in_progress_does_not_count(store: DataStore, yahoo: Yahoo) -> None:
    _traded(yahoo, KCH27=(500, 500, 500), KCK27=(200, 200, 200), KCZ26=(0, 0, 0))
    yahoo.volume["KCK27.NYB"]["2026-12-28"] = 9000.0

    _refresh(store, COFFEE)

    assert store.get_price_contract("Coffee") == ("KCH27.NYB", NOW.date())


def test_without_any_volume_the_contract_is_kept(store: DataStore, yahoo: Yahoo) -> None:
    store.set_price_contract("Coffee", "KCK27.NYB", date(2026, 12, 27))
    _traded(yahoo, KCZ26=(0, 0, 0), KCH27=(0, 0, 0), KCK27=(0, 0, 0))

    _refresh(store, COFFEE)

    assert store.get_price_contract("Coffee") == ("KCK27.NYB", NOW.date())


def test_new_contract_applies_only_when_its_bars_are_stored(
    store: DataStore, yahoo: Yahoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.set_price_contract("Coffee", "KCH27.NYB", date(2026, 12, 27))
    _traded(yahoo, KCZ26=(0, 0, 0), KCH27=(100, 100, 100), KCK27=(200, 200, 200))
    append = store.append_hourly_prices

    def locked(instrument: str, bars: pd.DataFrame, *, contract: str = "") -> int:
        if contract == "KCK27.NYB":
            raise sqlite3.OperationalError("database is locked")
        return append(instrument, bars, contract=contract)

    monkeypatch.setattr(store, "append_hourly_prices", locked)
    results = _refresh(store, COFFEE)

    assert results == [HourlyResult("Coffee", error="database is locked")]
    assert store.get_price_contract("Coffee") == ("KCH27.NYB", date(2026, 12, 27))
    # Dagsbarene leses fortsatt fra den gamle, så den skal ha dagens kurs.
    assert store.latest_hourly_ts("Coffee", contract="KCH27.NYB") == TODAY


def test_hole_in_one_session_does_not_change_the_contract(store: DataStore, yahoo: Yahoo) -> None:
    _traded(yahoo, KCZ26=(0, 0, 0), KCH27=(500, 500, 0), KCK27=(200, 200, 200))

    _refresh(store, COFFEE)

    assert store.get_price_contract("Coffee") == ("KCH27.NYB", NOW.date())


def test_network_error_does_not_change_the_contract(store: DataStore, yahoo: Yahoo) -> None:
    """Svarer Yahoo ikke for kontrakten som gjelder, skal ikke den neste velges."""
    store.set_price_contract("Coffee", "KCH27.NYB", date(2026, 12, 27))
    _traded(yahoo, KCZ26=(0, 0, 0), KCK27=(200, 200, 200))
    yahoo.errors = {"KCH27.NYB": _http_error(503)}

    results = _refresh(store, COFFEE)

    assert results == [HourlyResult("Coffee", error="HTTP 503")]
    assert store.get_price_contract("Coffee") == ("KCH27.NYB", date(2026, 12, 27))


@pytest.mark.parametrize("broken", ["KC=F", "KCK27.NYB"])
def test_contract_in_use_is_fresh_though_the_check_failed(
    store: DataStore, yahoo: Yahoo, broken: str
) -> None:
    """Dagsbarene leses fra kontrakten som gjelder. Svarer Yahoo ikke for en av
    de andre seriene, skal de likevel ha dagens kurs."""
    store.set_price_contract("Coffee", "KCH27.NYB", date(2026, 12, 27))
    _traded(yahoo, KCZ26=(0, 0, 0), KCH27=(500, 500, 500), KCK27=(200, 200, 200))
    yahoo.errors = {broken: _http_error(500)}

    results = _refresh(store, COFFEE)

    assert results == [HourlyResult("Coffee", error="HTTP 500")]
    assert store.latest_hourly_ts("Coffee", contract="KCH27.NYB") == TODAY


@pytest.mark.parametrize("error", [None, _http_error(404)], ids=["tomt svar", "404"])
def test_contract_missing_once_is_not_replaced(
    store: DataStore, yahoo: Yahoo, error: Exception | None
) -> None:
    """Barene som er lagret, viser at den fortsatt er mest omsatt. Neste time
    svarer Yahoo som vanlig."""
    _traded(yahoo, KCZ26=(0, 0, 0), KCH27=(500, 500, 500), KCK27=(200, 200, 200))
    _refresh(store, COFFEE, now=NOW - timedelta(days=1))
    if error is None:
        yahoo.volume["KCH27.NYB"] = {}
    else:
        yahoo.errors = {"KCH27.NYB": error}

    missing = _refresh(store, COFFEE)

    assert missing == [HourlyResult("Coffee", error="Yahoo har ingen timebarer for KCH27.NYB")]
    assert store.get_price_contract("Coffee") == ("KCH27.NYB", date(2026, 12, 27))

    yahoo.errors = {}
    _traded(yahoo, KCZ26=(0, 0, 0), KCH27=(500, 500, 500), KCK27=(200, 200, 200))
    assert _refresh(store, COFFEE, now=NOW + timedelta(hours=1)) == [HourlyResult("Coffee")]
    assert store.get_price_contract("Coffee") == ("KCH27.NYB", NOW.date())


def test_contract_missing_later_the_same_day_is_reported(store: DataStore, yahoo: Yahoo) -> None:
    """Ellers ville kursen stå stille uten at noen fikk vite det."""
    store.set_price_contract("Coffee", "KCH27.NYB", NOW.date())
    yahoo.volume["KCH27.NYB"] = {}

    results = _refresh(store, COFFEE)

    assert results == [HourlyResult("Coffee", error="Yahoo har ingen timebarer for KCH27.NYB")]


def test_too_many_calls_stops_the_round(store: DataStore, yahoo: Yahoo) -> None:
    """Timehentingen av `prices` bruker samme tjeneste."""
    yahoo.errors = {"JPY=X": _http_error(429)}

    results = _refresh(store, FX)

    assert [r.error for r in results] == [None, "HTTP 429", "for mange kall til Yahoo"]
    assert yahoo.tickers == ["EURUSD=X", "JPY=X"]


def test_contract_is_forgotten_when_its_line_is_removed(store: DataStore, yahoo: Yahoo) -> None:
    """Ellers ble dagsbarene lest fra en kontrakt som ikke lenger oppdateres."""
    store.set_price_contract("Coffee", "KCH27.NYB", NOW.date())

    results = _refresh(store, COFFEE, config=CONFIG.model_copy(update={"contracts": {}}))

    assert results == [HourlyResult("Coffee")]
    assert yahoo.tickers == ["KC=F"]
    assert store.get_price_contract("Coffee") is None


def test_without_any_contract_the_running_series_is_used(store: DataStore, yahoo: Yahoo) -> None:
    """Som ved en skrivefeil i configen. Da skal det også meldes."""
    yahoo.errors = {t: _http_error(404) for t in ("KCZ26.NYB", "KCH27.NYB", "KCK27.NYB")}

    results = _refresh(store, COFFEE)

    assert results == [HourlyResult("Coffee", "ingen av kontraktene for KC er omsatt hos Yahoo")]
    assert store.get_price_contract("Coffee") is None
    assert store.latest_hourly_ts("Coffee") == TODAY
