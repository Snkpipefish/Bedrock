"""Tester for scripts/check_live_candles.py."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from scripts.check_live_candles import main, same

from bedrock.bot.candles import CandleLog, bar_start
from bedrock.bot.ctrader_client import H1_PERIOD, M5_PERIOD, M15_PERIOD
from bedrock.bot.state import Candle


def _candle(minute: int, close: float) -> Candle:
    return Candle(1.1, 1.2, 1.0, close, 0, bar_start(29_700_000 + minute))


def _built(
    log: CandleLog,
    period: int,
    candle: Candle,
    *,
    name: str = "GOLD",
    before: float = 1,
    bid: float = 1,
    seen: tuple[float, float] | None = None,
) -> None:
    """Linja boten skriver for en candle den har bygget."""
    log.write("bot", name, [(period, candle)], before=before, seen=seen, bid=bid, ask=2)


def test_nothing_to_compare_yet(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _built(CandleLog(tmp_path), M15_PERIOD, _candle(0, 1.1))

    assert main(["--folder", str(tmp_path)]) == 0
    assert "Ingen candler" in capsys.readouterr().out


def test_shows_share_of_equal_closes_and_which_rule_would_match(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = CandleLog(tmp_path)
    for minute, close, before, bid in [
        (0, 1.1, 1.0, 1.05),
        (15, 1.1, 1.12, 1.05),  # kursen før den siste var riktig
        (30, 1.1, 1.0, 1.13),  # første kurs etterpå var riktig
        (45, 1.1, 1.0, 1.05),
    ]:
        _built(log, M15_PERIOD, _candle(minute, close), before=before, bid=bid)
    _built(log, H1_PERIOD, _candle(0, 1.15))
    _built(log, M5_PERIOD, _candle(5, 1.1))
    _built(log, M15_PERIOD, _candle(75, 1.1))
    truth = [(M15_PERIOD, _candle(m, c)) for m, c in [(0, 1.1), (15, 1.12), (30, 1.13), (45, 1.14)]]
    log.write(
        "megler", "GOLD", [*truth, (H1_PERIOD, _candle(0, 1.15)), (H1_PERIOD, _candle(60, 1))]
    )

    main(["--folder", str(tmp_path), "--show", "1"])

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Nyeste candle: boten 2026-06-21T01:15Z, megleren 2026-06-21T01:00Z"
    assert [line.split()[:-1] for line in lines[2:5]] == [
        ["5", "min", "0", "1", "–", "–"],
        ["15", "min", "4", "1", "25.0%", "100.0%"],
        ["60", "min", "1", "0", "100.0%", "100.0%"],
    ]
    assert lines[5].startswith("Ulik close i 3.")
    assert all(
        text in lines[5]
        for text in ("kursen før den siste (1)", "første kurs etterpå (1)", "ingen av dem (1)")
    )
    assert lines[6] == (
        "  2026-06-21T00:15Z GOLD 15 min: boten 1.1, megleren 1.12 (før 1.12, etterpå 1.05)"
    )
    assert len(lines) == 7


def test_symbols_are_kept_apart_and_a_different_high_shows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = CandleLog(tmp_path)
    ours, theirs = _candle(0, 1.1), _candle(0, 1.1)
    theirs.high = 1.3
    for name in ("GOLD", "SILVER"):
        _built(log, M15_PERIOD, ours, name=name)
    log.write("megler", "GOLD", [(M15_PERIOD, ours)])
    log.write("megler", "SILVER", [(M15_PERIOD, theirs)])

    main(["--folder", str(tmp_path)])

    row = capsys.readouterr().out.splitlines()[2].split()
    assert row[:-1] == ["15", "min", "2", "0", "100.0%", "50.0%"]


def test_shows_how_often_the_bot_got_the_low_and_the_high(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Candlen går fra 1.0 til 1.2. Den siste har megleren ikke sendt ennå."""
    log = CandleLog(tmp_path)
    for i, seen in enumerate([(1.0, 1.2), (1.05, 1.2), (1.0, 1.15), None, (1.0, 1.2)]):
        _built(log, M15_PERIOD, _candle(15 * i, 1.1), seen=seen)
        if i < 4:
            log.write("megler", "GOLD", [(M15_PERIOD, _candle(15 * i, 1.1))])

    main(["--folder", str(tmp_path)])

    head, row = (line.split() for line in capsys.readouterr().out.splitlines()[1:3])
    assert head[-2:] == ["fikk", "begge"]
    assert row == ["15", "min", "4", "1", "100.0%", "100.0%", "40.0%"]


def test_prices_are_the_same_only_to_the_last_digit() -> None:
    assert same(0.1 + 0.2, 0.3)
    assert not same(1.10000, 1.10001)


def test_since_counts_from_that_day(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = CandleLog(tmp_path)
    _built(log, M15_PERIOD, _candle(0, 1.1))
    log.write("megler", "GOLD", [(M15_PERIOD, _candle(0, 1.1))])

    for since, compared in (
        (f"{datetime.now(timezone.utc):%Y-%m-%d}", True),
        ("2999-01-01", False),
    ):
        main(["--folder", str(tmp_path), "--since", since])
        assert ("Ingen candler" not in capsys.readouterr().out) == compared
