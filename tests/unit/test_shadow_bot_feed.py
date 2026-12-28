"""Tester for scripts/shadow_bot_feed.py: feeden boten ville fått med øktbarer.

Kjører den ekte motoren på ett instrument i en egen mappe. Bare Yahoo er
byttet ut.
"""

from __future__ import annotations

import gzip
import importlib.util
import itertools
import json
import os
import shutil
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import bedrock.fetch.hourly_prices as hourly
from bedrock.data.store import DataStore
from bedrock.fetch.yahoo import YahooFetchError

REPO = Path(__file__).resolve().parents[2]


def _load_script(name: str):
    """scripts/ er ikke et package — last modulen direkte fra fil-stien."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_load_script("archive_bot_feed")  # shadow_bot_feed importerer den ved navn
shadow = _load_script("shadow_bot_feed")

FEED = Path("data") / "_meta" / "shadow_feed" / "signals_bot.json"
LAST_ATTEMPT = FEED.with_name("last_attempt")
CONFIG = "shadow: true\nshadow_interval_min: 0\nhourly: {pause_sec: 0}\n"


def _yahoo_hours(_ticker: str, _from: date, _to: date) -> pd.DataFrame:
    """300 dager med timebarer fram til nå. Prisen svinger, så det finnes nivåer."""
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    ts = pd.date_range(end - timedelta(days=300), end, freq="h")
    close = 2000 + 150 * np.sin(np.arange(len(ts)) / 200)
    return pd.DataFrame(
        {"ts": ts, "open": close, "high": close + 4, "low": close - 4, "close": close, "volume": 1}
    )


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config"
    shutil.copytree(REPO / "config" / "defaults", config / "defaults")
    (config / "instruments").mkdir()
    for name in ("gold", "silver"):
        shutil.copy(REPO / "config" / "instruments" / f"{name}.yaml", config / "instruments")
    (config / "bot_whitelist.yaml").write_text("mapping: {Gold: GOLD}\n")
    (config / "price_bars.yaml").write_text(CONFIG)
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(hourly, "fetch_yahoo_hourly", _yahoo_hours)
    return tmp_path


_closes = itertools.count(2000.0)


def _fetch_prices(root: Path, instrument: str = "Gold") -> None:
    """Timehentingen slik den er store deler av uka: dagens rad får ny kurs, men
    klokkeslettet i den står stille på midnatt."""
    row = pd.DataFrame({"ts": [datetime(2026, 12, 16)], "close": [next(_closes)]})
    DataStore(root / "data" / "bedrock.db").append_prices(instrument, "D1", row)


def _run(root: Path, capsys: pytest.CaptureFixture[str]) -> str:
    """Prisene er hentet, og den ekte feeden er laget. Returnerer linja skriptet
    skriver i journalen."""
    _fetch_prices(root)
    return _regenerate(root, capsys)


def _regenerate(root: Path, capsys: pytest.CaptureFixture[str]) -> str:
    """Den ekte feeden er laget på nytt etter at noe annet enn prisene er hentet."""
    capsys.readouterr()
    assert shadow.main(["--root", str(root)]) == 0
    lines = capsys.readouterr().out.splitlines()
    return lines[-1] if lines else ""


def test_shadow_feed_is_built_from_hourly_bars_and_archived(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line = _run(root, capsys)

    entries = json.loads((root / FEED).read_text())
    archived = list((root / FEED).parent.joinpath("archive").iterdir())
    assert {entry["instrument"] for entry in entries} == {"GOLD"}
    assert [json.loads(gzip.decompress(path.read_bytes())) for path in archived] == [entries]
    assert line == f"[shadow_bot_feed] lagret {archived[0].name}, timebarer for 1 av 1"


def test_shadow_never_writes_the_feed_the_bot_reads(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(root, capsys)

    assert not (root / "data" / "signals_bot.json").exists()


def test_shadow_turned_off_does_nothing(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (root / "config" / "price_bars.yaml").write_text("shadow: off\n")

    assert _run(root, capsys) == ""
    assert not (root / FEED).parent.exists()
    assert DataStore(root / "data" / "bedrock.db").latest_hourly_ts("Gold") is None


def test_shadow_is_not_made_again_right_away(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Den ekte feeden kan bli laget flere ganger på noen minutter."""
    (root / "config" / "price_bars.yaml").write_text(CONFIG.replace("min: 0", "min: 30"))
    assert _run(root, capsys) != ""
    assert _run(root, capsys) == ""

    # Skyggefeeden skrives bare når den er endret, så tiden på den sier ikke noe.
    now = datetime.now(timezone.utc)
    os.utime(root / FEED, (0, (now - timedelta(hours=5)).timestamp()))
    for minutes, runs in ((29, False), (31, True), (0, False)):
        os.utime(root / LAST_ATTEMPT, (0, (now - timedelta(minutes=minutes)).timestamp()))
        assert (_run(root, capsys) != "") == runs


def test_interrupted_shadow_waits_too(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skallskriptet stopper skyggen når den bruker for lang tid."""
    (root / "config" / "price_bars.yaml").write_text(CONFIG.replace("min: 0", "min: 30"))

    def killed(*_args: object) -> pd.DataFrame:
        raise KeyboardInterrupt

    monkeypatch.setattr(hourly, "fetch_yahoo_hourly", killed)
    with pytest.raises(KeyboardInterrupt):
        _run(root, capsys)

    assert _run(root, capsys) == ""


def test_shadow_is_made_each_time_the_prices_are_new(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Den ekte feeden lages også etter andre hentinger, og når markedet er
    stengt. Da skal ikke Yahoo spørres."""
    asked: list[str] = []

    def yahoo(ticker: str, from_date: date, to_date: date) -> pd.DataFrame:
        asked.append(ticker)
        return _yahoo_hours(ticker, from_date, to_date)

    monkeypatch.setattr(hourly, "fetch_yahoo_hourly", yahoo)
    assert _regenerate(root, capsys) == ""  # ingen priser ennå
    _fetch_prices(root, "Bitcoin")  # handles hele helgen, men ikke av boten
    assert _regenerate(root, capsys) == ""
    assert asked == []

    for times in (1, 2, 3):
        assert _run(root, capsys) != ""
        assert _regenerate(root, capsys) == ""
        assert asked == ["GC=F"] * times


def test_shadow_uses_the_settings_in_the_file(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Skifter økta kl. 24, er det en time fra hver økt som flyttes, og ATR blir
    en annen."""
    atr = []
    for extra in ("", "session: {roll_hour: 24}\n"):
        (root / "config" / "price_bars.yaml").write_text(CONFIG + extra)
        _run(root, capsys)
        entries = json.loads((root / FEED).read_text())
        atr.append(next(e["setup"]["setup"]["atr"] for e in entries if e["setup"]))

    assert atr[0] != atr[1]


def test_old_shadow_feeds_are_removed(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    archive = (root / FEED).parent / "archive"
    archive.mkdir(parents=True)
    old = archive / "signals_bot_20200101T000000Z.json.gz"
    old.write_bytes(gzip.compress(b"[]"))

    _run(root, capsys)

    assert not old.exists()


def test_shadow_survives_yahoo_being_down(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Med timebarer fra før lages feeden likevel, og linja sier hva som manglet."""
    _run(root, capsys)

    def down(*_args: object) -> pd.DataFrame:
        raise YahooFetchError("HTTP 500")

    monkeypatch.setattr(hourly, "fetch_yahoo_hourly", down)

    assert _run(root, capsys).endswith("timebarer for 0 av 1 (feilet: Gold)")


def test_shadow_says_when_an_instrument_has_no_bars(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "config" / "bot_whitelist.yaml").write_text("mapping: {Gold: GOLD, Silver: SILVER}\n")

    def only_gold(ticker: str, from_date: date, to_date: date) -> pd.DataFrame:
        if ticker != "GC=F":
            raise YahooFetchError("HTTP 404")
        return _yahoo_hours(ticker, from_date, to_date)

    monkeypatch.setattr(hourly, "fetch_yahoo_hourly", only_gold)

    line = _run(root, capsys)

    assert line.endswith("timebarer for 1 av 2 (feilet: Silver), 1 instrumenter uten signal")
    assert {e["instrument"] for e in json.loads((root / FEED).read_text())} == {"GOLD"}


def test_shadow_error_is_one_line_and_exit_0(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "config" / "price_bars.yaml").write_text("shadow: kanskje")
    assert _run(root, capsys).startswith("[shadow_bot_feed] FEIL: ValidationError")

    (root / "config" / "price_bars.yaml").write_text(CONFIG)
    (root / "config" / "bot_whitelist.yaml").write_text("[]")
    assert _run(root, capsys).startswith("[shadow_bot_feed] FEIL: ClickException")
