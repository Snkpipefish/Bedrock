"""Tester for scripts/check_session_bars.py: dagsbarene mot meglerens timecandler."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import cast

import numpy as np
import pandas as pd
import pytest
from scripts.check_session_bars import main

from bedrock.bot.candles import CandleLog
from bedrock.bot.ctrader_client import H1_PERIOD, M15_PERIOD
from bedrock.bot.state import Candle
from bedrock.data.store import DataStore

# Fire uker med hele økter. De begynner kl. 22 UTC, mandagens på søndag kveld.
HOURS = pd.date_range("2026-11-22 22:00", "2026-12-18 21:00", freq="h")
HOURS = HOURS[(HOURS + pd.Timedelta(hours=2)).dayofweek < 5]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "bot_whitelist.yaml").write_text("mapping:\n  Gold: GOLD\n")
    (tmp_path / "data").mkdir()
    return tmp_path


def _bars(hours: pd.DatetimeIndex, middle: float, half: float) -> pd.DataFrame:
    """Timebarer som svinger `half` til hver side."""
    return pd.DataFrame(
        {
            "open": middle,
            "high": middle + half,
            "low": middle - half,
            "close": middle,
            "volume": 1.0,
        },
        index=hours,
    )


def _yahoo(root: Path, bars: pd.DataFrame, contract: str = "") -> DataStore:
    store = DataStore(root / "data" / "bedrock.db")
    rows = bars.rename_axis("ts").reset_index()
    store.append_hourly_prices("Gold", rows, contract=contract)
    return store


def _broker(root: Path, bars: pd.DataFrame, period: int = H1_PERIOD, name: str = "GOLD") -> None:
    candles = [
        (period, Candle(b.open, b.high, b.low, b.close, 0, cast(pd.Timestamp, ts).to_pydatetime()))
        for ts, b in bars.iterrows()
    ]
    CandleLog(root / "data" / "bot" / "candles").write("megler", name, candles)


def _table(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return capsys.readouterr().out.splitlines()


def test_no_candles_from_the_broker_yet(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--root", str(root)]) == 0
    assert _table(capsys) == ["Ingen candler fra megleren ennå. De kommer når boten logger inn."]


def test_atr_and_distance_against_the_broker(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _yahoo(root, _bars(HOURS, 100, 1))
    seen = HOURS[(HOURS >= "2026-12-09 12:00") & (HOURS <= "2026-12-16 11:00")]
    broker = _bars(seen, 101, 0.8)
    # Økta er ikke hele i begynnelsen og slutten av historikken og skal ikke telle.
    broker.iloc[[0, -1], broker.columns.get_loc("high")] = 150
    _broker(root, broker)
    _broker(root, _bars(seen, 500, 9), M15_PERIOD)

    assert main(["--root", str(root)]) == 0

    # Utslaget er 2,0 mot 1,6. Megleren ligger 1,0 over, og det er 0,5 ATR.
    assert _table(capsys)[1].split() == [
        "GOLD", "3", "1.25", "120", "1.010", "+0.50", "(+0.50", "til", "+0.50)",
    ]  # fmt: skip


def _rising(hours: pd.DatetimeIndex) -> pd.DataFrame:
    """Kursen stiger hver time. Da blir utslaget feil når en time mangler."""
    bars = _bars(hours, 100, 1)
    bars[["open", "high", "low", "close"]] += np.arange(len(hours))[:, None]
    return bars


# Kl. 19 UTC er handelen på dagtid i New York over. Da ser det som er igjen av
# økta, ut som en helligdag.
@pytest.mark.parametrize("back", ["2026-12-10 10:00", "2026-12-10 19:00"])
def test_sessions_around_a_hole_do_not_count(
    root: Path, capsys: pytest.CaptureFixture[str], back: str
) -> None:
    """Boten var borte så lenge at uka den fikk etterpå, ikke rakk tilbake."""
    bars = _rising(HOURS)
    _yahoo(root, bars)
    _broker(root, bars.loc[(HOURS < "2026-12-08 16:00") | (back <= HOURS)])

    main(["--root", str(root)])

    # 20 økter uten den første og den siste. 8., 9. og 10. desember mangler timer,
    # og 11. desember kommer rett etter dem.
    assert _table(capsys)[1].split()[1:3] == ["14", "1.00"]


def test_last_session_can_lack_hours_at_yahoo_and_does_not_count(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Boten logget inn etter at økta var over, og prisene er ikke hentet siden."""
    bars = _rising(HOURS)
    _yahoo(root, bars.loc[HOURS < "2026-12-18 15:00"])
    _broker(root, bars)

    main(["--root", str(root)])

    assert _table(capsys)[1].split()[1:3] == ["18", "1.00"]


def test_hours_on_a_holiday_belong_to_the_next_session(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """26. november er stengt på dagtid, og boten mangler resten av den økta."""
    hours = HOURS[(HOURS < "2026-11-26 12:00") | (HOURS >= "2026-11-26 19:00")]
    bars = _rising(hours)
    _yahoo(root, bars)
    _broker(root, bars.loc[(hours < "2026-11-25 22:00") | (hours >= "2026-11-26 22:00")])

    main(["--root", str(root)])

    # 19 økter uten den første og den siste, og uten 27. og 30. november.
    assert _table(capsys)[1].split()[1:3] == ["15", "1.00"]


def test_hours_only_one_instrument_lacks_are_not_a_hole(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Megleren kan ha kortere åpningstid enn børsen. Da er utslaget mindre hos
    den, og det skal synes."""
    bars = _bars(HOURS, 100, 1)
    at_three = HOURS.strftime("%H") == "03"
    bars.loc[at_three, "high"] = 102
    _yahoo(root, bars)
    _broker(root, bars.loc[~at_three])
    _broker(root, bars, name="EURUSD")

    main(["--root", str(root)])

    assert _table(capsys)[1].split()[1:3] == ["18", "1.50"]


def test_distance_is_measured_from_the_contract_in_use(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _yahoo(root, _bars(HOURS, 100, 1))
    store = _yahoo(root, _bars(HOURS, 104, 1), contract="GCG27.CMX")
    store.set_price_contract("Gold", "GCG27.CMX", date(2026, 12, 18))
    _broker(root, _bars(HOURS, 104, 1))

    main(["--root", str(root)])

    assert "+0.00 (+0.00 til +0.00)" in _table(capsys)[1]


def test_instrument_without_hourly_bars_does_not_stop_the_rest(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _broker(root, _bars(HOURS, 100, 1))

    assert main(["--root", str(root)]) == 0
    assert _table(capsys)[1].startswith("GOLD       mangler timebarer")


def test_since_leaves_out_older_files(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _broker(root, _bars(HOURS, 100, 1))
    tomorrow = f"{datetime.now().year + 1}-01-01"

    main(["--root", str(root), "--since", tomorrow])

    assert _table(capsys)[0].startswith("Ingen candler")
