#!/usr/bin/env python3
"""Måler dagsbarene av Yahoos timebarer mot meglerens egne timecandler.

To ting må være avklart før feeden boten handler på, kan regne på øktbarene:

- Er utslaget i en økt like stort? `ATR ×` er øktbarenes delt på meglerens,
  regnet av de øktene boten har hele.
- Ligger kursene likt? Nivåene regnes av Yahoos kurser, men handelen går på
  meglerens. `avstand` er megler minus Yahoo i ATR, time for time: midten, og
  hvor den laveste og høyeste tidelen begynner. En SCALP har stoppen 0,3 ATR unna.

Boten skriver meglerens candler til data/bot/candles/ ved hver innlogging, en uke
tilbake (`startup_only.candles.shadow` i config/bot.yaml).

    .venv/bin/python scripts/check_session_bars.py
    .venv/bin/python scripts/check_session_bars.py --since 2026-12-29

Er `kurs ×` (megler delt på Yahoo) langt fra 1, har de ulik enhet, og da betyr
ikke resten av linja noe.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

import pandas as pd
import yaml

from bedrock.bot.candles import read_candle_log
from bedrock.config.price_bars import load_price_bars_config
from bedrock.data.session_bars import OHLCV, SessionRule, build_session_bars, session_dates
from bedrock.data.session_store import SessionBarStore
from bedrock.setups.generator import compute_atr

REPO_ROOT = Path(__file__).resolve().parent.parent


class Row(NamedTuple):
    sessions: int
    atr_ratio: float
    hours: int
    price_ratio: float
    distance: pd.Series  # 10 %, midten og 90 %, i ATR


def broker_hours(folder: Path, since: str) -> dict[str, pd.DataFrame]:
    """Meglerens timecandler per instrument (botens navn), tid i UTC."""
    found: dict[str, dict[str, tuple[float, ...]]] = {}
    for row in read_candle_log(folder, since):
        if row["src"] == "megler" and row["p"] == 60:
            bar = (row["o"], row["h"], row["l"], row["c"], 0.0)
            found.setdefault(row["s"], {})[row["t"]] = bar
    frames = {}
    for name, bars in found.items():
        frame = pd.DataFrame.from_dict(bars, orient="index", columns=OHLCV)
        frame.index = pd.DatetimeIndex(pd.to_datetime(frame.index, utc=True)).tz_localize(None)
        frames[name] = frame.sort_index()
    return frames


def true_range(bars: pd.DataFrame) -> pd.Series:
    """Utslaget i hver økt, regnet fra forrige close når det er et gap."""
    before = bars["close"].shift()
    top = bars["high"].where(~(before > bars["high"]), before)
    bottom = bars["low"].where(~(before < bars["low"]), before)
    return top - bottom


def covered_sessions(
    sessions: pd.DatetimeIndex, yahoo: pd.DatetimeIndex, seen: pd.DatetimeIndex, rule: SessionRule
) -> pd.DatetimeIndex:
    """Øktene boten har alle meglerens timer for (`seen`, for alle instrumentene).

    Historikken er klippet i begge ender, og var boten borte i mer enn en uke, er
    det et hull i den. Økta før må også være hel: Utslaget regnes fra closen, og
    en halv økt kan se ut som en helligdag og bli slått sammen med den neste.
    """
    owner = sessions.searchsorted(session_dates(yahoo, rule))  # en helligdag hører til neste økt
    has_hours = pd.Series(yahoo.isin(seen)).groupby(owner).all()
    whole = has_hours.reindex(range(len(sessions)), fill_value=False).to_numpy()
    return sessions[1:][whole[1:] & whole[:-1]]


def compare(
    broker: pd.DataFrame,
    seen: pd.DatetimeIndex,
    store: SessionBarStore,
    instrument: str,
    rule: SessionRule,
) -> Row:
    chosen = store.get_price_contract(instrument)
    yahoo = store.get_hourly_prices(instrument, contract=chosen[0] if chosen else "")["close"]
    # Den siste økta kan mangle timer: den pågår, eller Yahoo er ikke hentet siden.
    sessions = store.get_prices_ohlc(instrument).iloc[:-1]
    own, truth = true_range(sessions), true_range(build_session_bars(broker, rule))
    covered = covered_sessions(
        pd.DatetimeIndex(sessions.index), pd.DatetimeIndex(yahoo.index), seen, rule
    )
    common = truth.index.intersection(covered)

    both = pd.concat([broker["close"], yahoo], axis=1, join="inner", keys=["megler", "yahoo"])
    atr = compute_atr(sessions)
    return Row(
        sessions=len(common),
        atr_ratio=float(own[common].sum() / truth[common].sum()) if len(common) else float("nan"),
        hours=len(both),
        price_ratio=float((both["megler"] / both["yahoo"]).median()),
        distance=((both["megler"] - both["yahoo"]) / atr).quantile([0.1, 0.5, 0.9]),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repo-mappa.")
    parser.add_argument("--since", default="", help="første dag, ÅÅÅÅ-MM-DD (UTC)")
    args = parser.parse_args(argv)

    config = args.root / "config"
    rule = load_price_bars_config(config / "price_bars.yaml").session
    mapping = yaml.safe_load((config / "bot_whitelist.yaml").read_text(encoding="utf-8"))["mapping"]
    hours = broker_hours(args.root / "data" / "bot" / "candles", args.since)
    if not hours:
        print("Ingen candler fra megleren ennå. De kommer når boten logger inn.")
        return 0

    seen = pd.DatetimeIndex(sorted({hour for bars in hours.values() for hour in bars.index}))
    store = SessionBarStore(args.root / "data" / "bedrock.db", rule)
    print(f"{'':10}{'økter':>7}{'ATR ×':>8}{'timer':>8}{'kurs ×':>9}{'avstand i ATR':>16}")
    for instrument, name in sorted(mapping.items(), key=lambda pair: pair[1]):
        if name not in hours:
            continue
        try:
            row = compare(hours[name], seen, store, instrument, rule)
        except (KeyError, ValueError) as exc:
            print(f"{name:10} mangler timebarer: {exc}")
            continue
        low, middle, high = row.distance
        print(
            f"{name:10}{row.sessions:>7}{row.atr_ratio:>8.2f}{row.hours:>8}{row.price_ratio:>9.3f}"
            f"{middle:>+9.2f} ({low:+.2f} til {high:+.2f})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
