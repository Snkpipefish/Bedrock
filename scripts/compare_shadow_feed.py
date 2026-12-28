#!/usr/bin/env python3
"""Sammenlign skyggefeeden med feeden boten handler på.

Skyggefeeden (scripts/shadow_bot_feed.py) lages rett etter timehentingen av
priser. Hver av dem settes sammen med den siste ekte feeden før den, og tabellen
viser, per instrument og per horisont, hvor mye som ville endret seg:

    begge     setups boten får i begge
    ATR ×     skyggens ATR delt på den ekte (median); stoppene endres like mye
    flyttet   setups i begge der inngangen er flyttet mer enn en kvart ATR
    bare nå   setups boten får nå, men ikke ville fått med skyggen
    bare ny   setups boten bare ville fått med skyggen

Et setup er ett instrument, én retning og én horisont, og telles i hvert par.
Upubliserte er med, for serveren sender også dem til demo-boten. Rundt en
tidel skifter fra en time til den neste også uten skyggen. Feilet hentingen for
et instrument, står det i journallinja fra skyggen, ikke her.

Bruk:
    ~/bedrock/.venv/bin/python ~/bedrock/scripts/compare_shadow_feed.py
    ~/bedrock/.venv/bin/python ~/bedrock/scripts/compare_shadow_feed.py --since 2027-01-04
"""

from __future__ import annotations

import argparse
import json
import sys
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

from archive_bot_feed import DEFAULT_ARCHIVE_DIR, list_archives, read_archive

SHADOW_ARCHIVE_DIR = DEFAULT_ARCHIVE_DIR.parent / "shadow_feed" / "archive"
MOVED_ATR = 0.25

Setup = tuple[str, str, str]  # instrument, retning, horisont


@dataclass
class Row:
    both: int = 0
    atr_ratios: list[float] = field(default_factory=list)
    moved: int = 0
    only_real: int = 0
    only_shadow: int = 0


def pair_archives(
    real_dir: Path, shadow_dir: Path, since: datetime | None = None
) -> list[tuple[Path, Path]]:
    """(ekte, skygge) for hver skyggefeed: den siste ekte feeden før den.

    En uendret feed arkiveres ikke på nytt, så den ekte kan være timer gammel og
    likevel den boten hadde.
    """
    real = list_archives(real_dir)
    stamps = [stamp for stamp, _ in real]
    return [
        (real[at - 1][1], shadow)
        for stamp, shadow in list_archives(shadow_dir)
        if (at := bisect_right(stamps, stamp)) and (since is None or stamp >= since)
    ]


def _setups(path: Path) -> dict[Setup, dict[str, Any]]:
    return {
        (entry["instrument"], entry["direction"], entry["horizon"]): entry["setup"]["setup"]
        for entry in json.loads(read_archive(path) or "[]")
        if entry["setup"]
    }


def compare(pairs: list[tuple[Path, Path]], part: int) -> Mapping[str, Row]:
    """Tellingene per `part` av setupet: 0 er instrument og 2 er horisont."""
    rows: dict[str, Row] = defaultdict(Row)
    for real_path, shadow_path in pairs:
        real, shadow = _setups(real_path), _setups(shadow_path)
        for setup in real.keys() | shadow.keys():
            row = rows[setup[part]]
            if setup not in shadow:
                row.only_real += 1
            elif setup not in real:
                row.only_shadow += 1
            else:
                old, new = real[setup], shadow[setup]
                row.both += 1
                row.atr_ratios.append(new["atr"] / old["atr"])
                row.moved += abs(new["entry"] - old["entry"]) > MOVED_ATR * new["atr"]
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--since", type=datetime.fromisoformat, help="Fra og med dato (UTC).")
    parser.add_argument("--real", type=Path, default=DEFAULT_ARCHIVE_DIR)
    parser.add_argument("--shadow", type=Path, default=SHADOW_ARCHIVE_DIR)
    args = parser.parse_args(argv)

    since = args.since.replace(tzinfo=timezone.utc) if args.since else None
    pairs = pair_archives(args.real, args.shadow, since)
    print(f"{len(pairs)} par av ekte feed og skyggefeed")
    for part in (0, 2):
        print(f"\n{'':12}{'begge':>6}{'ATR ×':>8}{'flyttet':>9}{'bare nå':>9}{'bare ny':>9}")
        for name, row in sorted(compare(pairs, part).items()):
            ratio = f"{median(row.atr_ratios):.2f}" if row.atr_ratios else "–"
            print(
                f"{name:12}{row.both:>6}{ratio:>8}{row.moved:>9}"
                f"{row.only_real:>9}{row.only_shadow:>9}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
