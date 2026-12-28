#!/usr/bin/env python3
"""Sammenligner candlene boten bygger av prismeldingene, med meglerens egne.

Boten skriver begge til data/bot/candles/ (`startup_only.candles.shadow` i
config/bot.yaml). Meglerens på 15 minutter og 1 time kommer ved hver innlogging
og er fasiten. De på 5 minutter hentes ikke, så de står alltid uten fasit.

    .venv/bin/python scripts/check_live_candles.py
    .venv/bin/python scripts/check_live_candles.py --since 2026-12-29 --show 20

Lik sluttkurs i nesten alle viser at candlene er riktige. Hva boten ville gjort
med dem, står i loggen for bekreftelsen og stoppvakten ([BEKREFT-SKYGGE] og
[STOPP-SKYGGE]). Trail og T1 må regnes ut av candlene før `candles.close` settes
til `bid`.

Er sluttkursen ulik, viser skriptet om en annen regel ville truffet: kursen før
den siste (kursen kom alene rett før den nye candlen), eller den første etterpå.

`fikk begge` er andelen av botens candler der den selv fikk kursen både i bunnen
og toppen. Er den lav, sender megleren færre kurser enn candlen bygges av. Da
kan stoppvakten med `close: bid` overse en kurs som var på stoppen. Falt boten
ut mens candlen pågikk, kan den mangle dem av den grunn.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from bedrock.bot.candles import read_candle_log

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FOLDER = REPO_ROOT / "data" / "bot" / "candles"

Row = dict[str, Any]
Key = tuple[str, int, str]  # start, minutter og symbol


def by_source(rows: Iterable[Row]) -> tuple[dict[Key, Row], dict[Key, Row]]:
    """(botens, meglerens) candler."""
    found: dict[str, dict[Key, Row]] = {"bot": {}, "megler": {}}
    for row in rows:
        found[row["src"]][row["t"], row["p"], row["s"]] = row
    return found["bot"], found["megler"]


def same(a: float, b: float) -> bool:
    """Prisene kommer som heltall delt på 10^5."""
    return round(a * 1e5) == round(b * 1e5)


def got_both(row: Row) -> bool:
    """Fikk boten kursene i bunnen og toppen av candlen?"""
    return bool(row["seen"]) and all(map(same, row["seen"], (row["l"], row["h"])))


def _share(hits: Iterable[bool]) -> str:
    found = list(hits)
    return f"{sum(found) / len(found):.1%}" if found else "–"


def describe(ours: dict[Key, Row], broker: dict[Key, Row], show: int) -> list[str]:
    pairs = [(ours[key], broker[key]) for key in sorted(ours.keys() & broker.keys())]
    if not pairs:
        return ["Ingen candler å sammenligne ennå. Meglerens kommer ved neste innlogging."]
    newest = [max(candles)[0] for candles in (ours, broker)]
    lines = ["Nyeste candle: boten {}, megleren {}".format(*newest)]
    lines.append(
        f"{'candle':>8} {'par':>6} {'uten fasit':>11} {'lik close':>10} {'lik topp og bunn':>17}"
        f" {'fikk begge':>11}"
    )
    for period in sorted({key[1] for key in ours}):
        own = [row for row in ours.values() if row["p"] == period]
        group = [(b, m) for b, m in pairs if b["p"] == period]
        close = _share(same(b["c"], m["c"]) for b, m in group)
        shape = _share(same(b["h"], m["h"]) and same(b["l"], m["l"]) for b, m in group)
        lines.append(
            f"{period:>4} min {len(group):>6} {len(own) - len(group):>11} {close:>10} {shape:>17}"
            f" {_share(map(got_both, own)):>11}"
        )

    wrong = [(b, m) for b, m in pairs if not same(b["c"], m["c"])]
    if wrong:
        other = Counter(
            "kursen før den siste"
            if same(b["before"], m["c"])
            else "første kurs etterpå"
            if same(b["bid"], m["c"])
            else "ingen av dem"
            for b, m in wrong
        )
        lines.append(f"Ulik close i {len(wrong)}. Dette ville truffet: ")
        lines[-1] += ", ".join(f"{rule} ({n})" for rule, n in other.most_common())
    for b, m in wrong[:show]:
        lines.append(
            f"  {b['t']} {b['s']} {b['p']} min: boten {b['c']}, megleren {m['c']} "
            f"(før {b['before']}, etterpå {b['bid']})"
        )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--folder", type=Path, default=DEFAULT_FOLDER)
    parser.add_argument("--since", default="", help="første dag, ÅÅÅÅ-MM-DD (UTC)")
    parser.add_argument("--show", type=int, default=10, help="så mange avvik som vises")
    args = parser.parse_args(argv)
    rows = read_candle_log(args.folder, args.since)
    print("\n".join(describe(*by_source(rows), args.show)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
