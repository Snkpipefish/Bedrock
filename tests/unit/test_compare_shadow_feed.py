"""Tester for scripts/compare_shadow_feed.py: skyggefeeden mot den ekte."""

from __future__ import annotations

import gzip
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load_script(name: str):
    """scripts/ er ikke et package — last modulen direkte fra fil-stien."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


archive = _load_script("archive_bot_feed")  # compare_shadow_feed importerer den ved navn
compare = _load_script("compare_shadow_feed")


def _entry(horizon: str, atr: float | None, entry: float = 3600.0) -> dict:
    setup = {"setup": {"atr": atr, "entry": entry}} if atr is not None else None
    return {"instrument": "GOLD", "direction": "sell", "horizon": horizon, "setup": setup}


def _put(folder: Path, time: str, *entries: dict) -> Path:
    folder.mkdir(exist_ok=True)
    stamp = datetime.fromisoformat(time).replace(tzinfo=timezone.utc)
    path = folder / archive.archive_name(stamp)
    path.write_bytes(gzip.compress(json.dumps(entries).encode()))
    return path


def test_shadow_is_paired_with_the_feed_the_bot_had_then(tmp_path: Path) -> None:
    real, shadow = tmp_path / "ekte", tmp_path / "skygge"
    _put(shadow, "2026-12-29 07:00")  # før den første ekte
    first = _put(real, "2026-12-29 08:41")
    a = _put(shadow, "2026-12-29 08:42")
    b = _put(shadow, "2026-12-29 11:42")  # den ekte er uendret i tre timer
    second = _put(real, "2026-12-29 12:41")
    c = _put(shadow, "2026-12-29 12:42")

    assert compare.pair_archives(real, shadow) == [(first, a), (first, b), (second, c)]
    since = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
    assert compare.pair_archives(real, shadow, since) == [(second, c)]


def test_compare_counts_what_the_bot_would_have_got(tmp_path: Path) -> None:
    real = _put(
        tmp_path / "ekte",
        "2026-12-29 08:41",
        _entry("swing", 50.0),
        _entry("makro", 50.0),
        _entry("scalp", None),  # uten setup får boten ingenting
    )
    shadow = _put(
        tmp_path / "skygge",
        "2026-12-29 08:42",
        _entry("swing", 80.0),
        _entry("makro", None),
        _entry("scalp", 80.0),
    )

    row = compare.compare([(real, shadow)], 0)["GOLD"]
    by_horizon = compare.compare([(real, shadow)], 2)

    assert (row.both, row.only_real, row.only_shadow) == (1, 1, 1)
    assert row.atr_ratios == [pytest.approx(1.6)]
    assert {h: (r.both, r.only_real, r.only_shadow) for h, r in by_horizon.items()} == {
        "swing": (1, 0, 0),
        "makro": (0, 1, 0),
        "scalp": (0, 0, 1),
    }


def test_same_setup_at_another_price_is_shown_as_moved(tmp_path: Path) -> None:
    """Grensen er en kvart ATR, regnet med skyggens."""
    before = [_entry("swing", 50.0), _entry("makro", 50.0)]
    after = [_entry("swing", 80.0, 3619.0), _entry("makro", 80.0, 3579.0)]
    real = _put(tmp_path / "ekte", "2026-12-29 08:41", *before)
    shadow = _put(tmp_path / "skygge", "2026-12-29 08:42", *after)

    row = compare.compare([(real, shadow)], 0)["GOLD"]

    assert (row.both, row.moved) == (2, 1)


def test_table_shows_each_number_in_its_own_column(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for minute, atr in ((10, 55.0), (20, 80.0), (30, 400.0)):  # midten er 1,60
        _put(tmp_path / "ekte", f"2026-12-29 08:{minute}", _entry("swing", 50.0))
        _put(
            tmp_path / "skygge",
            f"2026-12-29 08:{minute + 1}",
            _entry("swing", atr, 3500.0),
            _entry("makro", atr),
            _entry("scalp", atr),
        )
    _put(tmp_path / "ekte", "2026-12-29 09:10", *(_entry(h, 50.0) for h in ("swing", "makro")))
    _put(tmp_path / "skygge", "2026-12-29 09:11", _entry("scalp", None))

    compare.main(["--real", str(tmp_path / "ekte"), "--shadow", str(tmp_path / "skygge")])

    table = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert table[2] == ["begge", "ATR", "×", "flyttet", "bare", "nå", "bare", "ny"]
    assert table[3] == ["GOLD", "3", "1.60", "2", "2", "6"]
    assert table[6:] == [
        ["makro", "0", "–", "0", "1", "3"],
        ["scalp", "0", "–", "0", "0", "3"],
        ["swing", "3", "1.60", "2", "1", "0"],
    ]


def test_table_without_any_pairs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--real", str(tmp_path / "ekte"), "--shadow", str(tmp_path / "skygge")]

    assert compare.main(args) == 0
    assert capsys.readouterr().out.startswith("0 par")
