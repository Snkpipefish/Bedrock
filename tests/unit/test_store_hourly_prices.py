"""Tester for timebarene i `DataStore` og dagsbarene `SessionBarStore` lager av dem."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from bedrock.data.session_bars import SessionRule
from bedrock.data.session_store import SessionBarStore
from bedrock.data.store import DataStore


def _bars(start: str, closes: list[float], freq: str = "h") -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts": pd.date_range(start, periods=len(closes), freq=freq, tz="UTC"),
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": 5.0,
        }
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    """Dagsrader med to klokkeslett samme dag, og timebarer for 22. og 23. des."""
    path = tmp_path / "bedrock.db"
    store = DataStore(path)
    for stamp, close in (("2026-12-21", 90.0), ("2026-12-23T14:40", 1.0), ("2026-12-23T20:40", 2)):
        store.append_prices("Gold", "D1", _bars(stamp, [close]))
    store.append_hourly_prices("Gold", _bars("2026-12-22 13:00", [100.0, 104.0, 102.0]))
    store.append_hourly_prices("Gold", _bars("2026-12-23 13:00", [103.0, 106.0]))
    return path


# ---------------------------------------------------------------------
# Lagring
# ---------------------------------------------------------------------


def test_hourly_prices_come_back_in_order(db: Path) -> None:
    bars = DataStore(db).get_hourly_prices("Gold")

    assert bars["close"].tolist() == [100.0, 104.0, 102.0, 103.0, 106.0]
    assert bars.index[0] == pd.Timestamp("2026-12-22 13:00")
    assert list(bars.columns) == ["open", "high", "low", "close", "volume"]


def test_hour_in_progress_is_overwritten_by_the_next_fetch(db: Path) -> None:
    store = DataStore(db)

    store.append_hourly_prices("Gold", _bars("2026-12-23 14:00", [107.0]))

    assert store.get_hourly_prices("Gold")["close"].tolist()[-2:] == [103.0, 107.0]


def test_hourly_prices_do_not_touch_the_daily_rows(db: Path) -> None:
    """Ferskhetssjekken leser nyeste rad i `prices`. Timebarene skal ikke
    skjule at dagsbarene har stoppet."""
    store = DataStore(db)

    assert len(store.get_prices("Gold", "D1")) == 3
    with pytest.raises(KeyError):
        store.get_prices("Gold", "H1")


def test_latest_hourly_ts(db: Path) -> None:
    store = DataStore(db)

    assert store.latest_hourly_ts("Gold") == datetime(2026, 12, 23, 14, tzinfo=timezone.utc)
    assert store.latest_hourly_ts("Silver") is None
    assert store.get_hourly_prices("Silver").empty


def test_contract_has_its_own_series(db: Path) -> None:
    store = DataStore(db)

    store.append_hourly_prices("Gold", _bars("2026-12-23 13:00", [111.0]), contract="GCG27.CMX")

    assert store.get_hourly_prices("Gold", contract="GCG27.CMX")["close"].tolist() == [111.0]
    assert store.get_hourly_prices("Gold")["close"].tolist()[-2:] == [103.0, 106.0]
    assert store.latest_hourly_ts("Gold", contract="GCG27.CMX") == datetime(
        2026, 12, 23, 13, tzinfo=timezone.utc
    )

    store.append_hourly_prices("Gold", _bars("2026-12-23 20:00", [112.0]), contract="GCG27.CMX")
    assert store.latest_hourly_ts("Gold") == datetime(2026, 12, 23, 14, tzinfo=timezone.utc)


def test_chosen_contract_is_remembered_with_the_day(db: Path) -> None:
    store = DataStore(db)
    assert store.get_price_contract("Gold") is None

    store.set_price_contract("Gold", "GCG27.CMX", date(2026, 12, 27))
    store.set_price_contract("Gold", "GCJ27.CMX", date(2026, 12, 28))

    store.set_price_contract("Silver", "SIH27.CMX", date(2026, 12, 28))
    assert store.get_price_contract("Gold") == ("GCJ27.CMX", date(2026, 12, 28))

    store.forget_price_contract("Gold")
    assert store.get_price_contract("Gold") is None
    assert store.get_price_contract("Silver") is not None


# ---------------------------------------------------------------------
# Én dagsbar per økt
# ---------------------------------------------------------------------


def test_session_store_gives_one_bar_per_session(db: Path) -> None:
    bars = SessionBarStore(db, SessionRule()).get_prices_ohlc("Gold", "D1")

    assert [str(ts.date()) for ts in bars.index] == ["2026-12-22", "2026-12-23"]
    assert bars["close"].tolist() == [102.0, 106.0]
    assert bars["high"].tolist() == [105.0, 107.0]


def test_session_store_reads_the_contract_first_and_the_series_before_it(db: Path) -> None:
    """Den løpende serien ligger 10 % lavere og har en falsk topp i den siste økta."""
    store = DataStore(db)
    days = pd.bdate_range("2026-12-01", "2026-12-16")
    for day in days:
        store.append_hourly_prices("Corn", _bars(f"{day.date()} 15:00", [400.0]))
    store.append_hourly_prices("Corn", _bars("2026-12-16 16:00", [480.0]))
    for day in days[4:]:
        bars = _bars(f"{day.date()} 15:00", [440.0])
        store.append_hourly_prices("Corn", bars, contract="ZCH27.CBT")

    before = SessionBarStore(db, SessionRule()).get_prices_ohlc("Corn", "D1")
    store.set_price_contract("Corn", "ZCH27.CBT", date(2026, 12, 16))
    after = SessionBarStore(db, SessionRule()).get_prices_ohlc("Corn", "D1")

    assert (before["high"].iloc[-1], after["high"].iloc[-1]) == (481.0, 441.0)
    assert after["close"].tolist() == pytest.approx([440.0] * len(days))


def test_session_store_knows_when_a_holiday_is_over(db: Path) -> None:
    store = DataStore(db)
    for contract in ("", "GCG27.CMX"):
        store.append_hourly_prices("Gold", _bars("2026-12-23 23:00", [107.0]), contract=contract)

    for chosen in (None, "GCG27.CMX"):
        if chosen:
            store.set_price_contract("Gold", chosen, date(2026, 12, 24))
        for hour, last in ((15, "2026-12-24"), (23, "2026-12-25")):
            store = SessionBarStore(db, SessionRule(), datetime(2026, 12, 24, hour))
            assert str(store.get_prices("Gold").index[-1]).startswith(last)


def test_session_store_close_series_matches_the_bars(db: Path) -> None:
    store = SessionBarStore(db, SessionRule())

    closes = store.get_prices("Gold", "D1", lookback=2)

    assert closes.tolist() == [102.0, 106.0]
    pd.testing.assert_index_equal(closes.index, store.get_prices_ohlc("Gold", "D1", 2).index)
    assert store.get_prices("Gold", "D1", lookback=1).tolist() == [106.0]  # den nyeste


def test_session_store_callers_cannot_change_each_others_bars(db: Path) -> None:
    store = SessionBarStore(db, SessionRule())

    bars = store.get_prices_ohlc("Gold", "D1")
    bars["close"] = 0.0

    assert store.get_prices("Gold", "D1").tolist() == [102.0, 106.0]


def test_session_store_without_hourly_bars_raises(db: Path) -> None:
    """Uten timebarer skal instrumentet feile synlig, ikke falle stille
    tilbake til radene."""
    store = DataStore(db)
    store.append_prices("Silver", "D1", _bars("2026-12-21", [30.0]))

    with pytest.raises(KeyError, match="No hourly prices"):
        SessionBarStore(db, SessionRule()).get_prices("Silver", "D1")


def test_session_store_reads_other_timeframes_as_before(db: Path) -> None:
    store = DataStore(db)
    store.append_prices("Gold", "W1", _bars("2026-12-21", [95.0]))

    sessions = SessionBarStore(db, SessionRule())
    assert sessions.get_prices("Gold", "W1").tolist() == [95.0]
    assert sessions.get_prices_ohlc("Gold", "W1")["close"].tolist() == [95.0]
