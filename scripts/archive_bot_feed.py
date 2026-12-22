#!/usr/bin/env python3
"""Arkiver bot-feeden (data/signals_bot.json) ved hver regenerering.

Bakgrunn: data/signals_bot.json er det boten handler på, og den overskrives
omtrent hver time. Uten arkiv kan ingen se i ettertid hva boten fikk.

Hva skriptet gjør:
1. Lagrer en gzip-kopi som data/_meta/feed_archive/signals_bot_<UTC>.json.gz.
   Tidsstempelet er feed-filas mtime (da signals-all skrev den), så navnet
   sier fra når boten fikk akkurat dette innholdet.
2. Hopper over når innholdet er byte-likt nyeste arkivfil.
3. Sletter arkivfiler eldre enn RETENTION_DAYS dager (aldri den nyeste).

Kalles fra scripts/signals_bot_regen.sh to ganger per regenerering:
- Etter hver vellykket signals-all. Skriver nøyaktig én logglinje.
- Rett før signals-all, med --before-regen. En manuell
  `bedrock signals-all --bot-only` skriver feeden uten å gå via
  regen-skriptet. Kallet lagrer en slik versjon før den overskrives.
  Er feeden allerede arkivert (det vanlige), er kallet stille, og det rydder
  ikke.

main() returnerer alltid 0 — arkivering skal aldri kunne felle
regenereringen. Kun standardbiblioteket.

Bruk:
    ~/bedrock/.venv/bin/python ~/bedrock/scripts/archive_bot_feed.py

Se hva boten fikk på et tidspunkt (nyeste fil med tidsstempel før tidspunktet):
    ls ~/bedrock/data/_meta/feed_archive/
    zcat ~/bedrock/data/_meta/feed_archive/signals_bot_20261222T154049Z.json.gz | head -40
"""

from __future__ import annotations

import argparse
import gzip
import os
import re
import sys
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = REPO_ROOT / "data" / "signals_bot.json"
DEFAULT_ARCHIVE_DIR = REPO_ROOT / "data" / "_meta" / "feed_archive"

ARCHIVE_PREFIX = "signals_bot_"
ARCHIVE_SUFFIX = ".json.gz"
TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
# Samme mønster som TIMESTAMP_FORMAT, brukt når mappa leses (regex er mye
# raskere enn strptime når arkivet har et par tusen filer).
_ARCHIVE_NAME_RE = re.compile(
    re.escape(ARCHIVE_PREFIX)
    + r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z"
    + re.escape(ARCHIVE_SUFFIX),
    re.ASCII,
)
RETENTION_DAYS = 90
LOG_PREFIX = "[archive_bot_feed]"


def archive_name(stamp: datetime) -> str:
    """Filnavnet til et arkiv med tidsstempel `stamp` (regnes om til UTC)."""
    utc = stamp.astimezone(timezone.utc)
    return f"{ARCHIVE_PREFIX}{utc.strftime(TIMESTAMP_FORMAT)}{ARCHIVE_SUFFIX}"


def parse_archive_name(name: str) -> datetime | None:
    """UTC-tidsstempelet i et arkivfilnavn, eller None hvis navnet ikke er vårt.

    Bare navn `archive_name` selv kunne ha laget regnes med — det er disse
    filene ryddingen sletter.
    """
    match = _ARCHIVE_NAME_RE.fullmatch(name)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:  # f.eks. måned 13
        return None


def list_archives(archive_dir: Path) -> list[tuple[datetime, Path]]:
    """Arkivfilene i mappa, eldst først. Andre filer ignoreres."""
    found: list[tuple[datetime, Path]] = []
    if not archive_dir.is_dir():
        return found
    with os.scandir(archive_dir) as entries:
        for entry in entries:
            stamp = parse_archive_name(entry.name)
            if stamp is not None and entry.is_file():
                found.append((stamp, Path(entry.path)))
    return sorted(found)


def read_archive(path: Path) -> bytes | None:
    """Innholdet i en arkivfil, eller None hvis den ikke lar seg lese."""
    try:
        return gzip.decompress(path.read_bytes())
    except (OSError, EOFError, zlib.error):
        return None


def prune_archives(
    archive_dir: Path, *, now: datetime, retention_days: int = RETENTION_DAYS
) -> int:
    """Slett arkivfiler eldre enn `retention_days`. Den nyeste slettes aldri."""
    if retention_days < 1:
        raise ValueError("retention_days må være minst 1")
    cutoff = now - timedelta(days=retention_days)
    removed = 0
    for stamp, path in list_archives(archive_dir)[:-1]:
        if stamp < cutoff:
            path.unlink()
            removed += 1
    return removed


def _write_atomic(target: Path, data: bytes) -> None:
    """Skriv via midlertidig fil + rename, så et halvskrevet arkiv aldri får endelig navn."""
    fd, tmp = tempfile.mkstemp(prefix=f".{ARCHIVE_PREFIX}", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        # Finnes bare hvis noe feilet før rename.
        if os.path.exists(tmp):
            os.unlink(tmp)


def archive_feed(source: Path, archive_dir: Path) -> Path | None:
    """Lagre en gzip-kopi av `source` i `archive_dir`.

    Returnerer arkivfila, eller None når innholdet er byte-likt nyeste arkivfil.
    """
    with source.open("rb") as fh:
        raw = fh.read()
        mtime = int(os.fstat(fh.fileno()).st_mtime)

    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(mtime, tz=timezone.utc)
    archives = list_archives(archive_dir)
    if archives:
        newest_stamp, newest_path = archives[-1]
        if read_archive(newest_path) == raw:
            return None
        # Navnet skal alltid være nyere enn forrige arkivfil, også når mtime
        # ikke er det (to skrivinger i samme sekund, klokka stilt tilbake).
        stamp = max(stamp, newest_stamp + timedelta(seconds=1))

    target = archive_dir / archive_name(stamp)
    _write_atomic(target, gzip.compress(raw, mtime=mtime))
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--source", type=Path, default=DEFAULT_SOURCE, help="Feed-fila som arkiveres."
    )
    parser.add_argument(
        "--archive-dir", type=Path, default=DEFAULT_ARCHIVE_DIR, help="Mappa arkivfilene legges i."
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=RETENTION_DAYS,
        help="Arkivfiler eldre enn dette slettes.",
    )
    parser.add_argument(
        "--before-regen",
        action="store_true",
        help=(
            "Kallet rett før signals-all: lagrer feeden hvis den ikke er arkivert "
            "(skrevet av andre enn regen-skriptet). Ellers stille, og uten rydding."
        ),
    )
    args = parser.parse_args(argv)
    stage = " før regen" if args.before_regen else ""

    # Arkivet er et sikkerhetsnett og skal aldri felle regenereringen: alle feil
    # fanges, og det skrives høyst én logglinje uansett utfall.
    try:
        if args.before_regen and not args.source.exists():
            return 0  # aller første regen: signals-all har ikke skrevet feeden ennå
        written = archive_feed(args.source, args.archive_dir)
    except Exception as exc:
        print(
            f"{LOG_PREFIX} FEIL{stage}, ingen arkivkopi: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 0
    if args.before_regen:
        # Bare det uvanlige logges her, så det fortsatt blir én linje per regen.
        # Ryddingen tar kallet etter signals-all.
        if written:
            print(f"{LOG_PREFIX} lagret {written.name}{stage} (versjon som ikke var arkivert)")
        return 0
    message = f"lagret {written.name}" if written else "uendret feed, ingen ny arkivfil"

    # Ryddingen kommer etter kopien, så en feil her aldri koster oss arkivfila.
    try:
        removed = prune_archives(
            args.archive_dir, now=datetime.now(timezone.utc), retention_days=args.retention_days
        )
    except Exception as exc:
        print(
            f"{LOG_PREFIX} {message}, men ryddingen feilet: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 0
    if removed:
        message += f", slettet {removed} eldre enn {args.retention_days} dager"
    print(f"{LOG_PREFIX} {message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
