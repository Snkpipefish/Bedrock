#!/usr/bin/env python3
"""Lag skyggefeeden: den feeden boten ville fått med riktige dagsbarer.

Bakgrunn: `prices` har mange rader per dag, så ATR og nivåer regnes på få døgn.
Rettingen (én bar per handelsøkt) endrer stopper, størrelser og hvilke setups
som publiseres. Derfor lages feeden med øktbarer ved siden av i en periode, og
de to sammenlignes før boten får den nye.

Hva skriptet gjør rett etter timehentingen av priser, med `shadow: true` i
config/price_bars.yaml:
1. Henter timebarer for instrumentene i bot-feeden (Yahoo, ett kall om gangen).
2. Kjører samme motor som `bedrock signals-all --bot-only`, med øktbarene.
3. Lagrer feeden i data/_meta/shadow_feed/ og en gzip-kopi i arkivet der.

Boten leser aldri herfra. Skriptet kalles fra scripts/signals_bot_regen.sh etter
at den ekte feeden er ferdig, og returnerer alltid 0: skyggen skal aldri kunne
felle eller forsinke den.

Bruk:
    ~/bedrock/.venv/bin/python ~/bedrock/scripts/shadow_bot_feed.py
    ~/bedrock/.venv/bin/python ~/bedrock/scripts/compare_shadow_feed.py
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from collections.abc import Container, Iterable
from datetime import datetime, timezone
from pathlib import Path

from archive_bot_feed import archive_feed, prune_archives

from bedrock.cli.signals_all import _load_bot_whitelist, signals_all_cmd
from bedrock.config.instruments import load_all_instruments
from bedrock.config.price_bars import PriceBarsConfig, load_price_bars_config
from bedrock.data.store import DataStore
from bedrock.fetch.hourly_prices import refresh_hourly_prices

REPO_ROOT = Path(__file__).resolve().parent.parent
LOG_PREFIX = "[shadow_bot_feed]"


def newest_prices(store: DataStore, instruments: Iterable[str]) -> str:
    """Den siste raden i `prices` for hvert instrument, som tekst. Tom når ingen
    har priser."""
    rows = {}
    for instrument in instruments:
        with contextlib.suppress(KeyError):
            close = store.get_prices(instrument, lookback=1)
            rows[instrument] = f"{close.index[0]} {close.iloc[0]}"
    return json.dumps(rows) if rows else ""


def is_due(last_attempt: Path, prices: str, config: PriceBarsConfig, now: datetime) -> bool:
    """Er prisene hentet på nytt siden forrige skygge, og er det lenge nok siden?

    Klokkeslettet i raden sier det ikke. Store deler av uka står det stille på
    midnatt, og bare kursen endres når prisene hentes.
    """
    if not prices or not last_attempt.exists():
        return bool(prices)
    since_last = now.timestamp() - last_attempt.stat().st_mtime
    return (
        since_last >= config.shadow_interval_min * 60
        and last_attempt.read_text(encoding="utf-8") != prices
    )


def refresh_bars(
    root: Path, store: DataStore, whitelist: Container[str], config: PriceBarsConfig, now: datetime
) -> str:
    """Hent timebarer for instrumentene boten handler. Returnerer en kort status."""
    instruments = load_all_instruments(
        root / "config" / "instruments", root / "config" / "defaults"
    )
    tickers = {
        name: ticker
        for name, cfg in instruments.items()
        if name in whitelist and (ticker := cfg.instrument.yahoo_ticker)
    }
    results = refresh_hourly_prices(store, tickers, config, now=now)
    failed = [r.instrument for r in results if r.error is not None]
    status = f"timebarer for {len(results) - len(failed)} av {len(results)}"
    return status + (f" (feilet: {', '.join(failed)})" if failed else "")


def build_feed(root: Path, db_path: Path, output: Path) -> None:
    """Kjør motoren med øktbarene. Samme kode og config som den ekte feeden."""
    config = root / "config"
    args = ["--bot-only", "--d1-bars", "sessions", "--db", str(db_path), "--output", str(output)]
    args += ["--instruments-dir", str(config / "instruments")]
    args += ["--defaults-dir", str(config / "defaults")]
    args += ["--whitelist", str(config / "bot_whitelist.yaml")]
    args += ["--price-bars", str(config / "price_bars.yaml")]
    # Feiler ett instrument, skrives feeden uten det, og kommandoen avslutter.
    with contextlib.suppress(SystemExit):
        signals_all_cmd.main(args=args, standalone_mode=False)


def run(root: Path, now: datetime) -> str | None:
    """Lag og arkiver én skyggefeed. Returnerer logglinja, eller None når skyggen
    er av eller det ikke er tid for den."""
    config = load_price_bars_config(root / "config" / "price_bars.yaml")
    db_path = root / "data" / "bedrock.db"
    out_dir = root / "data" / "_meta" / "shadow_feed"
    output = out_dir / "signals_bot.json"
    last_attempt = out_dir / "last_attempt"
    if not config.shadow:
        return None
    store = DataStore(db_path)
    whitelist = _load_bot_whitelist(root / "config" / "bot_whitelist.yaml")
    prices = newest_prices(store, whitelist)
    if not is_due(last_attempt, prices, config, now):
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    # Før hentingen, så en runde som blir avbrutt også teller.
    last_attempt.write_text(prices, encoding="utf-8")

    bars_status = refresh_bars(root, store, whitelist, config, now)
    build_feed(root, db_path, output)
    summary = json.loads((out_dir / "signals_bot.json.last_run.json").read_text(encoding="utf-8"))
    written = archive_feed(output, out_dir / "archive")
    prune_archives(out_dir / "archive", now=now)

    saved = f"lagret {written.name}" if written is not None else "uendret feed"
    failed = summary["n_instruments_failed"]
    return f"{saved}, {bars_status}" + (f", {failed} instrumenter uten signal" if failed else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repo-mappa.")
    args = parser.parse_args(argv)

    # Skyggen er en måling og skal aldri felle regenereringen: alle feil fanges.
    # Siste linje er den som havner i journalen (scripts/signals_bot_regen.sh).
    try:
        line = run(args.root, datetime.now(timezone.utc))
    except Exception as exc:
        line = "FEIL: " + " ".join(f"{type(exc).__name__}: {exc}".split())
    if line is not None:
        print(f"{LOG_PREFIX} {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
