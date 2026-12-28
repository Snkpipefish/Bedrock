"""Tester for Yahoo Finance pris-fetcher (Fase 10 session 58).

Port av cot-explorers build_price_history.py — bruker statisk fixture
istedenfor ekte HTTP. Dekker:
- URL-bygging med epoch-konvertering
- parse_yahoo_chart: normalfall + kanteilfeller (None-close, mangelende
  felt, tom result, error-blokk)
- fetch_yahoo_prices: HTTP-mock + URLError-håndtering
- timebarer: raden med siste kurs skal ikke bli en egen bar
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from bedrock.fetch.yahoo import (
    YAHOO_CHART_URL,
    YahooFetchError,
    build_yahoo_url,
    fetch_yahoo_hourly,
    fetch_yahoo_prices,
    parse_yahoo_chart,
    place_last_quote,
)

# ---------------------------------------------------------------------
# build_yahoo_url
# ---------------------------------------------------------------------


def test_build_url_basic() -> None:
    url = build_yahoo_url("GC=F", date(2010, 1, 1), date(2010, 1, 31))
    assert url.startswith(YAHOO_CHART_URL)
    assert "GC%3DF" in url  # = encoded
    assert "interval=1d" in url
    assert "period1=" in url
    assert "period2=" in url


def test_build_url_includes_endpoint_inclusive() -> None:
    """to_date skal inkluderes (period2 = to_date + 86400)."""
    url = build_yahoo_url("GC=F", date(2010, 1, 1), date(2010, 1, 1))
    p1 = int(datetime(2010, 1, 1, tzinfo=timezone.utc).timestamp())
    p2 = p1 + 86400
    assert f"period1={p1}" in url
    assert f"period2={p2}" in url


def test_build_url_weekly_interval() -> None:
    url = build_yahoo_url("GC=F", date(2010, 1, 1), date(2020, 1, 1), interval="1wk")
    assert "interval=1wk" in url


# ---------------------------------------------------------------------
# parse_yahoo_chart
# ---------------------------------------------------------------------


def _yahoo_response(
    timestamps: list[int],
    closes: list[float | None],
    opens: list[float | None] | None = None,
    volumes: list[int | None] | None = None,
) -> dict:
    n = len(timestamps)
    return {
        "chart": {
            "result": [
                {
                    "timestamp": timestamps,
                    "indicators": {
                        "quote": [
                            {
                                "open": opens or [None] * n,
                                "high": [None] * n,
                                "low": [None] * n,
                                "close": closes,
                                "volume": volumes or [None] * n,
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }


def test_parse_basic() -> None:
    ts = [
        int(datetime(2010, 1, 4, tzinfo=timezone.utc).timestamp()),
        int(datetime(2010, 1, 5, tzinfo=timezone.utc).timestamp()),
    ]
    data = _yahoo_response(ts, closes=[1100.5, 1102.0])
    df = parse_yahoo_chart(data, "GC=F")
    assert len(df) == 2
    assert list(df.columns) == ["ts", "open", "high", "low", "close", "volume"]
    assert df["close"].iloc[0] == pytest.approx(1100.5)
    assert df["ts"].iloc[1] == pd.Timestamp("2010-01-05 00:00:00+0000")


def test_parse_drops_none_close() -> None:
    ts = [
        int(datetime(2010, 1, 4, tzinfo=timezone.utc).timestamp()),
        int(datetime(2010, 1, 5, tzinfo=timezone.utc).timestamp()),
        int(datetime(2010, 1, 6, tzinfo=timezone.utc).timestamp()),
    ]
    data = _yahoo_response(ts, closes=[1100.0, None, 1105.0])
    df = parse_yahoo_chart(data, "GC=F")
    assert len(df) == 2
    assert df["close"].tolist() == [1100.0, 1105.0]


def test_parse_keeps_ohlcv() -> None:
    ts = [int(datetime(2010, 1, 4, tzinfo=timezone.utc).timestamp())]
    data = _yahoo_response(
        ts,
        closes=[1100.0],
        opens=[1095.0],
        volumes=[12345],
    )
    df = parse_yahoo_chart(data, "GC=F")
    assert df["open"].iloc[0] == 1095.0
    assert df["volume"].iloc[0] == 12345


def test_parse_empty_result_returns_empty_frame() -> None:
    df = parse_yahoo_chart({"chart": {"result": [], "error": None}}, "GC=F")
    assert df.empty
    assert list(df.columns) == ["ts", "open", "high", "low", "close", "volume"]


def test_parse_missing_chart_raises() -> None:
    with pytest.raises(YahooFetchError, match="missing 'chart'"):
        parse_yahoo_chart({}, "GC=F")


def test_parse_yahoo_error_raises() -> None:
    data = {"chart": {"result": None, "error": {"code": "Not Found", "description": "x"}}}
    with pytest.raises(YahooFetchError, match="error"):
        parse_yahoo_chart(data, "INVALID")


def test_parse_handles_missing_volume_field() -> None:
    """Yahoo returnerer noen ganger ingen volume-array (FX-pairs)."""
    ts = [int(datetime(2010, 1, 4, tzinfo=timezone.utc).timestamp())]
    data = {
        "chart": {
            "result": [
                {
                    "timestamp": ts,
                    "indicators": {
                        "quote": [{"close": [1.5], "open": [1.4], "high": [1.6], "low": [1.3]}]
                    },
                }
            ],
            "error": None,
        }
    }
    df = parse_yahoo_chart(data, "EURUSD=X")
    assert len(df) == 1
    assert pd.isna(df["volume"].iloc[0])


# ---------------------------------------------------------------------
# fetch_yahoo_prices (HTTP-mock)
# ---------------------------------------------------------------------


def test_fetch_success() -> None:
    ts = [int(datetime(2010, 1, 4, tzinfo=timezone.utc).timestamp())]
    payload = json.dumps(_yahoo_response(ts, closes=[1100.0])).encode()

    class FakeResp:
        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def read(self) -> bytes:
            return payload

    with patch("urllib.request.urlopen", return_value=FakeResp()):
        df = fetch_yahoo_prices("GC=F", date(2010, 1, 1), date(2010, 1, 31))
    assert len(df) == 1
    assert df["close"].iloc[0] == 1100.0


def test_fetch_url_error_raises() -> None:
    import urllib.error

    def boom(*args: object, **kwargs: object) -> object:
        raise urllib.error.URLError("connection refused")

    with patch("urllib.request.urlopen", side_effect=boom) as urlopen, patch("time.sleep"):
        with pytest.raises(YahooFetchError, match="Network failure"):
            fetch_yahoo_prices("GC=F", date(2010, 1, 1), date(2010, 1, 31))
    assert urlopen.call_count == 3


def test_fetch_transient_network_error_retries_then_succeeds() -> None:
    """Ett nettverksblipp (Errno 101) skal ikke felle tickeren."""
    import urllib.error

    ts = [int(datetime(2010, 1, 4, tzinfo=timezone.utc).timestamp())]
    payload = json.dumps(_yahoo_response(ts, closes=[1100.0])).encode()

    class FakeResp:
        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def read(self) -> bytes:
            return payload

    blip = urllib.error.URLError(OSError(101, "Network is unreachable"))
    with (
        patch("urllib.request.urlopen", side_effect=[blip, FakeResp()]) as urlopen,
        patch("time.sleep"),
    ):
        df = fetch_yahoo_prices("KC=F", date(2010, 1, 1), date(2010, 1, 31))
    assert urlopen.call_count == 2
    assert len(df) == 1


def test_fetch_http_5xx_retries() -> None:
    import urllib.error

    err = urllib.error.HTTPError("http://x", 503, "Service Unavailable", None, None)  # type: ignore[arg-type]
    with patch("urllib.request.urlopen", side_effect=err) as urlopen, patch("time.sleep"):
        with pytest.raises(YahooFetchError, match="Network failure"):
            fetch_yahoo_prices("GC=F", date(2010, 1, 1), date(2010, 1, 31))
    assert urlopen.call_count == 3


def test_fetch_http_4xx_not_retried() -> None:
    """4xx (ukjent ticker, blokkert UA) er permanent — ett forsøk."""
    import urllib.error

    err = urllib.error.HTTPError("http://x", 404, "Not Found", None, None)  # type: ignore[arg-type]
    with patch("urllib.request.urlopen", side_effect=err) as urlopen, patch("time.sleep"):
        with pytest.raises(YahooFetchError, match="Network failure"):
            fetch_yahoo_prices("GC=F", date(2010, 1, 1), date(2010, 1, 31))
    assert urlopen.call_count == 1


def test_fetch_invalid_json_raises() -> None:
    class FakeResp:
        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def read(self) -> bytes:
            return b"<html>not json</html>"

    with patch("urllib.request.urlopen", return_value=FakeResp()):
        with pytest.raises(YahooFetchError, match="parse Yahoo JSON"):
            fetch_yahoo_prices("GC=F", date(2010, 1, 1), date(2010, 1, 31))


def test_fetch_to_appendable_to_store(tmp_path) -> None:
    """Integrasjon: fetcher → DataStore.append_prices → get_prices."""
    from bedrock.data.store import DataStore

    ts = [
        int(datetime(2010, 1, 4, tzinfo=timezone.utc).timestamp()),
        int(datetime(2010, 1, 5, tzinfo=timezone.utc).timestamp()),
    ]
    payload = json.dumps(_yahoo_response(ts, closes=[1100.0, 1102.0])).encode()

    class FakeResp:
        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def read(self) -> bytes:
            return payload

    with patch("urllib.request.urlopen", return_value=FakeResp()):
        df = fetch_yahoo_prices("GC=F", date(2010, 1, 1), date(2010, 1, 31))

    store = DataStore(tmp_path / "bedrock.db")
    n = store.append_prices("Gold", "D1", df)
    assert n == 2
    series = store.get_prices("Gold", "D1")
    assert len(series) == 2
    assert series.iloc[0] == 1100.0


# ---------------------------------------------------------------------
# Timebarer
# ---------------------------------------------------------------------


def _hourly(*rows: tuple[str, float]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["ts", "close"])
    df["ts"] = pd.to_datetime(df["ts"], utc=True, format="ISO8601")
    for column in ("open", "high", "low"):
        df[column] = df["close"]
    df["volume"] = 0.0
    return df


def test_quote_row_after_the_last_bar_is_dropped() -> None:
    bars = _hourly(
        ("2026-12-28 18:00", 1.0), ("2026-12-28 19:00", 2.0), ("2026-12-28 19:56:18", 3.0)
    )

    assert place_last_quote(bars)["close"].tolist() == [1.0, 2.0]


def test_quote_row_on_the_hour_does_not_replace_the_bar() -> None:
    bars = _hourly(("2026-12-28 19:00", 2.0), ("2026-12-28 19:00", 3.0))

    assert place_last_quote(bars)["close"].tolist() == [2.0]


def test_bars_on_the_half_hour_are_kept_but_not_a_quote() -> None:
    """På halve handelsdager begynner barene på halv time. Er siste handel
    akkurat da, ser kursen ut som en bar uten utslag og volum."""
    bars = _hourly(("2026-12-24 16:30", 1.0), ("2026-12-24 17:30", 2.0), ("2026-12-24 18:14:59", 3))
    bars.loc[0, "high"] = 1.1
    bars.loc[1, "volume"] = 5.0
    assert place_last_quote(bars)["close"].tolist() == [1.0, 2.0]

    bars = _hourly(("2026-12-28 19:00", 1.0), ("2026-12-28 19:30", 2.0))
    assert place_last_quote(bars)["close"].tolist() == [1.0]


def test_quote_without_a_bar_becomes_the_bar_of_its_hour() -> None:
    """Natta etter Thanksgiving: barene mangler i nesten et døgn, men kursen
    følger markedet."""
    bars = _hourly(("2026-11-26 04:00", 42.08), ("2026-11-27 03:30:12", 43.85))

    placed = place_last_quote(bars)

    assert placed["close"].tolist() == [42.08, 43.85]
    assert placed["ts"].iloc[-1] == pd.Timestamp("2026-11-27 03:00", tz="UTC")


def test_place_last_quote_empty_frame() -> None:
    assert place_last_quote(_hourly()).empty


def test_fetch_hourly_asks_for_60m_and_drops_the_quote_row() -> None:
    stamps = [
        int(datetime(2026, 12, 28, 19, 0, 0, tzinfo=timezone.utc).timestamp()),
        int(datetime(2026, 12, 28, 19, 56, 18, tzinfo=timezone.utc).timestamp()),
    ]
    payload = json.dumps(_yahoo_response(stamps, closes=[1.0, 2.0])).encode()

    with patch("bedrock.fetch.yahoo.urllib.request.urlopen") as urlopen:
        urlopen.return_value.__enter__.return_value.read.return_value = payload
        bars = fetch_yahoo_hourly("GC=F", date(2026, 12, 25), date(2026, 12, 28))

    assert "interval=60m" in urlopen.call_args.args[0].full_url
    assert bars["close"].tolist() == [1.0]
