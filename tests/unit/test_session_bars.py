"""Tester for øktbarene: én dagsbar per handelsøkt, bygget av timebarer."""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest
from pydantic import ValidationError

from bedrock.data.session_bars import (
    SessionRule,
    build_session_bars,
    extend_back,
    finished_sessions,
    session_dates,
)

RULE = SessionRule()


def _bars(rows: dict[str, tuple[float, float, float, float]], volume: float = 10.0) -> pd.DataFrame:
    """Barer fra {"2026-12-21 23:00": (open, high, low, close)}, tid i UTC."""
    df = pd.DataFrame.from_dict(rows, orient="index", columns=["open", "high", "low", "close"])
    df.index = pd.to_datetime(df.index)
    df["volume"] = volume
    return df


def _dates(bars: pd.DataFrame) -> list[str]:
    return [str(ts.date()) for ts in bars.index]


# ---------------------------------------------------------------------
# Hvilken økt et tidspunkt hører til
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("utc", "session"),
    [
        ("2026-12-21 21:59", "2026-12-21"),  # vinter: økta skifter kl. 22 UTC
        ("2026-12-21 22:00", "2026-12-22"),
        ("2026-07-21 20:59", "2026-07-21"),  # sommer: kl. 21 UTC
        ("2026-07-21 21:00", "2026-07-22"),
        ("2026-12-20 23:00", "2026-12-21"),  # søndag kveld er mandagens økt
    ],
)
def test_session_dates_follow_new_york_close(utc: str, session: str) -> None:
    dates = session_dates(pd.DatetimeIndex([utc]), RULE)

    assert str(dates[0].date()) == session


def test_session_dates_same_for_naive_and_aware_time() -> None:
    naive = pd.DatetimeIndex(["2026-12-21 22:00"])

    assert session_dates(naive, RULE).equals(session_dates(naive.tz_localize("UTC"), RULE))


def test_session_rule_rejects_unknown_key() -> None:
    with pytest.raises(ValidationError):
        SessionRule.model_validate({"roll": 17})


# ---------------------------------------------------------------------
# Bygging
# ---------------------------------------------------------------------


def test_build_one_bar_per_session() -> None:
    hourly = _bars(
        {
            "2026-12-21 22:00": (100, 104, 99, 103),
            "2026-12-22 15:00": (103, 109, 102, 108),
            "2026-12-22 21:00": (108, 108, 95, 97),
            "2026-12-22 22:00": (97, 98, 96, 98),
        }
    )

    sessions = build_session_bars(hourly, RULE)

    assert _dates(sessions) == ["2026-12-22", "2026-12-23"]
    assert sessions.iloc[0].tolist() == [100, 109, 95, 97, 30]
    assert sessions.iloc[1].tolist() == [97, 98, 96, 98, 10]


def test_build_order_of_rows_does_not_matter() -> None:
    hourly = _bars(
        {
            "2026-12-22 21:00": (108, 108, 95, 97),
            "2026-12-21 22:00": (100, 104, 99, 103),
        }
    )

    sessions = build_session_bars(hourly, RULE)

    assert (sessions["open"].iloc[0], sessions["close"].iloc[0]) == (100, 97)


def test_build_drops_weekend_quotes() -> None:
    """Fredag etter stengetid og lørdag legger Yahoo igjen enkeltkurser."""
    hourly = _bars(
        {
            "2026-12-18 15:00": (100, 101, 99, 100),
            "2026-12-18 22:00": (100, 100, 100, 100),  # lørdagens økt
            "2026-12-20 21:00": (100, 100, 100, 100),  # søndagens økt
            "2026-12-20 22:00": (102, 103, 101, 102),  # mandagens
        }
    )

    sessions = build_session_bars(hourly, RULE)

    assert _dates(sessions) == ["2026-12-18", "2026-12-21"]
    assert sessions["open"].tolist() == [100, 102]  # heller ikke lagt til mandagen


def test_build_skips_bars_that_do_not_add_up() -> None:
    hourly = _bars(
        {
            "2026-12-22 08:00": (100, 101, 99, 100),
            "2026-12-22 09:00": (100, 90, 99, 100),  # high under low
            "2026-12-22 10:00": (float("nan"), 500, 1, 100),
            "2026-12-22 11:00": (100, 105, 101, 104),  # low over open
        }
    )

    assert build_session_bars(hourly, RULE).iloc[0].tolist() == [100, 101, 99, 100, 10]


def test_build_without_hourly_bars_is_empty() -> None:
    assert build_session_bars(_bars({}), RULE).empty


# ---------------------------------------------------------------------
# Økta som pågår
# ---------------------------------------------------------------------


def _three_sessions() -> pd.DataFrame:
    return build_session_bars(
        _bars({f"2026-12-{day} 15:00": (100, 101, 99, 100) for day in (21, 22, 23)}), RULE
    )


@pytest.mark.parametrize(
    ("now", "last"),
    [
        (datetime(2026, 12, 23, 21, 59, tzinfo=timezone.utc), "2026-12-22"),
        (datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc), "2026-12-23"),
        (datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc), "2026-12-23"),
    ],
)
def test_finished_sessions_leaves_out_the_one_in_progress(now: datetime, last: str) -> None:
    assert _dates(finished_sessions(_three_sessions(), now, RULE))[-1] == last


# ---------------------------------------------------------------------
# Helligdager
# ---------------------------------------------------------------------


def test_holiday_evening_is_joined_with_the_next_session() -> None:
    """Thanksgiving 26. november 2026: handel kvelden før, så stengt."""
    hourly = _bars(
        {
            "2026-11-25 15:00": (100, 101, 99, 100),
            "2026-11-25 23:00": (100, 103, 100, 102),  # 26. november, bare kvelden
            "2026-11-26 23:00": (102, 102, 98, 99),
            "2026-11-27 15:00": (99, 100, 97, 98),
        }
    )

    sessions = build_session_bars(hourly, RULE)

    assert _dates(sessions) == ["2026-11-25", "2026-11-27"]
    assert sessions.iloc[1].tolist() == [100, 103, 97, 98, 30]


def test_holiday_with_the_last_price_repeated_is_joined_too() -> None:
    """Slik gir Yahoo AUDUSD 1. juledag. Valuta har aldri volum der."""
    hourly = _bars(
        {
            "2026-12-24 15:00": (100, 101, 99, 100),
            "2026-12-24 23:00": (100, 102, 100, 101),
            "2026-12-25 15:00": (101, 101, 101, 101),
            "2026-12-28 15:00": (101, 105, 101, 104),
        },
        volume=0.0,
    )

    sessions = build_session_bars(hourly, RULE)

    assert _dates(sessions) == ["2026-12-24", "2026-12-28"]
    assert sessions.iloc[1].tolist() == [100, 105, 100, 104, 0]


def test_day_at_the_daily_limit_is_not_a_holiday() -> None:
    """En råvare som er låst på børsens dagsgrense, omsettes til samme kurs."""
    hourly = _bars(
        {
            "2026-12-28 15:00": (80, 84, 80, 84),
            "2026-12-29 15:00": (84, 84, 84, 84),
            "2026-12-30 15:00": (84, 88, 84, 87),
        }
    )

    assert _dates(build_session_bars(hourly, RULE)) == ["2026-12-28", "2026-12-29", "2026-12-30"]


def test_session_that_just_started_stands_alone() -> None:
    """Kvelden før dagtiden er begynt ser økta ut som en helligdag, men den har
    ingen neste å slås sammen med."""
    hourly = _bars(
        {"2026-12-21 15:00": (100, 101, 99, 100), "2026-12-21 23:00": (100, 102, 100, 101)}
    )

    assert _dates(build_session_bars(hourly, RULE)) == ["2026-12-21", "2026-12-22"]


def test_holiday_evening_is_joined_as_soon_as_the_next_session_begins() -> None:
    """Søndag kveld etter juledagen: økta 28. desember har ingen dagtid ennå, og
    juledagen skal likevel ikke trekke ned ATR hele natta."""
    hourly = _bars(
        {
            "2026-12-24 15:00": (100, 101, 99, 100),
            "2026-12-24 23:00": (100, 102, 100, 101),
            "2026-12-27 23:00": (101, 103, 101, 102),
        }
    )

    sessions = build_session_bars(hourly, RULE)

    assert _dates(sessions) == ["2026-12-24", "2026-12-28"]
    assert sessions.iloc[1].tolist() == [100, 103, 100, 102, 20]


@pytest.mark.parametrize(
    ("now", "dates", "in_atr"),
    [
        (datetime(2026, 12, 25, 15, 0), ["2026-12-24", "2026-12-25"], "2026-12-24"),  # pågår
        (datetime(2026, 12, 25, 22, 40), ["2026-12-24", "2026-12-28"], "2026-12-24"),  # over
        (datetime(2026, 12, 27, 22, 40), ["2026-12-24", "2026-12-28"], "2026-12-24"),
        (datetime(2026, 12, 24, 22, 40), ["2026-12-24", "2026-12-25"], "2026-12-24"),
    ],
)
def test_holiday_that_is_over_waits_for_the_next_session(
    now: datetime, dates: list[str], in_atr: str
) -> None:
    """Fra juledagen er over, til mandagens første bar er her. Kvelden før jul
    skal ikke telle som en ferdig dag og trekke ned ATR."""
    hourly = _bars(
        {"2026-12-24 15:00": (100, 101, 99, 100), "2026-12-24 23:00": (100, 102, 100, 101)}
    )

    sessions = build_session_bars(hourly, RULE, now)

    assert _dates(sessions) == dates
    assert sessions["close"].iloc[-1] == 101  # kursen nå er den samme
    assert _dates(finished_sessions(sessions, now, RULE))[-1] == in_atr


def test_day_that_is_over_keeps_its_date() -> None:
    hourly = _bars({"2026-12-24 15:00": (100, 101, 99, 100)})

    assert _dates(build_session_bars(hourly, RULE, datetime(2026, 12, 27))) == ["2026-12-24"]


def test_two_holidays_in_a_row_wait_together() -> None:
    evenings = {f"2026-12-{day} 23:00": (100, 101, 99, 100) for day in (22, 23)}
    hourly = _bars({"2026-12-22 15:00": (100, 101, 99, 100), **evenings})

    sessions = build_session_bars(hourly, RULE, datetime(2026, 12, 24, 22, 40))

    assert _dates(sessions) == ["2026-12-22", "2026-12-25"]


@pytest.mark.parametrize(("hour", "is_day"), [(12, False), (13, True), (17, True), (18, False)])
def test_day_lasts_from_eight_to_one_in_new_york(hour: int, is_day: bool) -> None:
    """Om vinteren er det fra kl. 13 til kl. 18 UTC. Timen fra kl. 18 er utenfor."""
    hourly = _bars(
        {
            f"2026-11-26 {hour}:00": (100, 101, 99, 100),
            "2026-11-27 15:00": (100, 101, 99, 100),
        }
    )

    dates = _dates(build_session_bars(hourly, RULE))

    assert dates == (["2026-11-26", "2026-11-27"] if is_day else ["2026-11-27"])


def test_missing_data_for_days_does_not_become_one_long_session() -> None:
    evenings = {f"2026-12-{day} 23:00": (100, 101, 99, 100) for day in (14, 15, 16)}

    sessions = build_session_bars(
        _bars({**evenings, "2026-12-18 15:00": (100, 101, 99, 100)}), RULE
    )

    assert _dates(sessions) == ["2026-12-15", "2026-12-16", "2026-12-18"]


# ---------------------------------------------------------------------
# To kontrakter etter hverandre
# ---------------------------------------------------------------------


def _daily(first: str, closes: list[float]) -> pd.DataFrame:
    """Ferdige øktbarer på hverdagene fra `first`, med ett punkt opp og ned."""
    days = pd.bdate_range(first, periods=len(closes))
    return _bars({str(d): (c, c + 1, c - 1, c) for d, c in zip(days, closes, strict=True)})


def test_older_contract_is_lifted_to_the_new_level() -> None:
    old = _daily("2026-12-01", [50.0] * 12)
    new = _daily("2026-12-09", [55.0] * 8)

    bars = extend_back(new, old)

    assert _dates(bars) == [str(d.date()) for d in pd.bdate_range("2026-12-01", periods=14)]
    assert bars["close"].tolist() == pytest.approx([55.0] * 14)
    assert bars["high"].iloc[0] == pytest.approx(51 * 1.1)
    assert bars["volume"].tolist() == [10.0] * 14  # omsetningen er den samme


def test_level_is_measured_where_the_two_series_meet() -> None:
    """Senere bytter den løpende serien til den nye kontrakten, og da er
    forskjellen borte. Den skal ikke telle."""
    old = _daily("2026-10-01", [50.0] * 25 + [55.0] * 25)
    new = _daily("2026-10-02", [55.0] * 49)

    assert extend_back(new, old)["close"].tolist() == pytest.approx([55.0] * 50)


def test_first_session_is_taken_from_the_older_series() -> None:
    """Hentingen begynner midt i en økt, så den første kan mangle timer."""
    old, new = _daily("2026-12-01", [50.0] * 12), _daily("2026-12-09", [50.0] * 8)
    new.iloc[0, new.columns.get_loc("high")] = 50.1

    assert extend_back(new, old).loc["2026-12-09", "high"] == 51.0


def test_series_that_barely_overlap_are_not_scaled() -> None:
    old, new = _daily("2026-12-01", [50.0] * 8), _daily("2026-12-09", [55.0] * 8)

    assert extend_back(new, old)["close"].tolist() == [50.0] * 7 + [55.0] * 7


def test_one_series_alone_is_used_as_it_is() -> None:
    bars, nothing = _daily("2026-12-01", [50.0] * 3), build_session_bars(_bars({}), RULE)

    assert extend_back(bars, nothing).equals(bars)
    assert extend_back(nothing, bars).equals(bars)
