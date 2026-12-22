#!/usr/bin/env python3
"""Nattlig kopi av handelsloggen (data/bot/signal_log.json) + diskplass-vakt.

Bakgrunn: signal_log.json er den eneste oversikten over handlene og finnes
ett sted. 2026-11-09 gjorde full disk at boten mistet en logg-skriving.
Loggen ligger ikke i git (kontodata, og repoet pushes automatisk til
GitHub), så kopien legges i en mappe utenfor repoet — aldri via git.

Hva skriptet gjør:
1. Diskplass-vakt: er det under MIN_FREE_GB ledig på disken repoet ligger
   på, skrives en advarsel og det sendes skrivebordsvarsel (notify-send).
2. Leser loggen og krever gyldig JSON med en "entries"-liste. Ugyldig
   eller manglende kilde gir exit 1, og eldre kopier røres ikke.
3. Skriver signal_log_<ÅÅÅÅ-MM-DD>.json (lokal dato) via midlertidig fil og
   atomisk rename. Finnes dagens kopi fra før, byttes den bare ut hvis
   kilden har minst like mange entries.
4. Krympe-vakt: boten legger bare til entries. Har kilden færre enn nyeste
   gyldige kopi (uansett dato), skrives en advarsel og det sendes
   skrivebordsvarsel. Typisk årsak: fila ble borte, og boten startet en ny
   logg. En ny dag får likevel sin egen kopi.
5. Beholder de KEEP_COPIES nyeste kopiene. En kopi med flere entries enn
   alle nyere gyldige kopier slettes aldri — det verner siste gyldige kopi,
   og siste fulle kopi etter at loggen har krympet (til loggen har vokst
   forbi den). Etter en krymping kan mappa derfor ha flere filer enn
   KEEP_COPIES.

Kopiene havner i ~/bedrock-backup. Overstyr med --dest eller miljøvariabelen
BEDROCK_BACKUP_DIR (--dest vinner). Kun standardbiblioteket.

Bruk:
    python3 ~/bedrock/scripts/backup_trade_log.py
    python3 ~/bedrock/scripts/backup_trade_log.py --dest /media/pc/usb/bedrock-backup
    BEDROCK_BACKUP_DIR=/media/pc/usb/bedrock-backup python3 ~/bedrock/scripts/backup_trade_log.py

Hente tilbake en kopi (stopp boten først — den skriver loggen):
    cp ~/bedrock-backup/signal_log_2026-12-22.json ~/bedrock/data/bot/signal_log.json
Etter et krympe-varsel kan boten ha startet en ny logg. Da må de nye
entries flettes inn i kopien — en ren cp ville slettet dem.

Kjøres daglig 03:10 av bedrock-backup-tradelog.timer.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = REPO_ROOT / "data" / "bot" / "signal_log.json"
DEFAULT_DEST = Path.home() / "bedrock-backup"
DEST_ENV_VAR = "BEDROCK_BACKUP_DIR"

BACKUP_PREFIX = "signal_log_"
BACKUP_SUFFIX = ".json"
KEEP_COPIES = 30
MIN_FREE_GB = 5.0
BYTES_PER_GB = 1024**3

NOTIFY_SEND = "/usr/bin/notify-send"
NOTIFY_TIMEOUT_SECONDS = 10
LOG_PREFIX = "[backup_trade_log]"

EXIT_OK = 0
EXIT_FAILED = 1

FreeBytesReader = Callable[[Path], int]
Notifier = Callable[[str, str], None]


class InvalidLogError(ValueError):
    """Handelsloggen kan ikke leses som JSON med en entries-liste."""


@dataclass(frozen=True)
class BackupResult:
    """Utfallet av én kopiering."""

    path: Path  # dagens kopi
    source_entries: int
    existing_entries: int | None  # dagens kopi før kjøringen (None = ingen gyldig)
    written: bool  # False = dagens kopi hadde flere entries og ble beholdt
    removed: tuple[Path, ...]  # gamle kopier som ble slettet
    previous: Path | None  # kopien kilden måles mot: nyeste gyldige før kjøringen
    previous_entries: int | None

    @property
    def shrunk(self) -> bool:
        """True når kilden har færre entries enn nyeste gyldige kopi (uansett dato)."""
        return self.previous_entries is not None and self.source_entries < self.previous_entries


def count_entries(raw: bytes) -> int:
    """Antall entries i en handelslogg. Reiser InvalidLogError hvis den er ugyldig."""
    try:
        data = json.loads(raw)
    except ValueError as exc:  # JSONDecodeError og UnicodeDecodeError
        raise InvalidLogError(f"ikke gyldig JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise InvalidLogError(f"toppnivået er {type(data).__name__}, ventet et objekt")
    entries = data.get("entries")
    if not isinstance(entries, list):
        raise InvalidLogError("mangler en 'entries'-liste")
    return len(entries)


def backup_name(day: date) -> str:
    """Filnavnet til kopien for `day`."""
    return f"{BACKUP_PREFIX}{day.isoformat()}{BACKUP_SUFFIX}"


def parse_backup_name(name: str) -> date | None:
    """Datoen i et kopi-filnavn, eller None hvis navnet ikke er vårt."""
    if not (name.startswith(BACKUP_PREFIX) and name.endswith(BACKUP_SUFFIX)):
        return None
    try:
        day = date.fromisoformat(name[len(BACKUP_PREFIX) : -len(BACKUP_SUFFIX)])
    except ValueError:
        return None
    # Bare navn vi selv kunne ha laget regnes med — det er disse som ryddes.
    return day if backup_name(day) == name else None


def list_backups(dest: Path) -> list[Path]:
    """Kopiene i mappa, eldst først. Andre filer ignoreres."""
    if not dest.is_dir():
        return []
    found: list[tuple[date, Path]] = []
    for path in dest.iterdir():
        day = parse_backup_name(path.name)
        if day is not None and path.is_file():
            found.append((day, path))
    return [path for _, path in sorted(found)]


def backup_entries(path: Path) -> int | None:
    """Antall entries i en kopi, eller None hvis den ikke er en gyldig handelslogg."""
    try:
        return count_entries(path.read_bytes())
    except (OSError, InvalidLogError):
        return None


def newest_valid_backup(dest: Path) -> tuple[Path, int] | None:
    """Nyeste gyldige kopi i mappa og antall entries i den, eller None."""
    for path in reversed(list_backups(dest)):
        entries = backup_entries(path)
        if entries is not None:
            return path, entries
    return None


def write_atomic(target: Path, data: bytes) -> None:
    """Skriv via midlertidig fil i samme mappe + atomisk rename.

    Går noe galt underveis (f.eks. full disk), står en eldre kopi med samme
    navn urørt. Fila får modus 0600 — loggen inneholder kontodata.
    """
    fd, tmp = tempfile.mkstemp(prefix=f".{BACKUP_PREFIX}", suffix=".tmp", dir=target.parent)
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


def prune_backups(dest: Path, keep: int = KEEP_COPIES) -> tuple[Path, ...]:
    """Behold de `keep` nyeste kopiene og slett resten.

    En kopi med flere entries enn alle nyere gyldige kopier slettes aldri. Det
    verner siste gyldige kopi når de nyeste er ødelagt, og siste fulle kopi
    etter at loggen har krympet — den spares til loggen har vokst forbi den.
    """
    if keep < 1:
        raise ValueError("keep må være minst 1")
    copies = list_backups(dest)
    doomed = copies[:-keep]
    if not doomed:
        return ()
    spared: set[Path] = set()
    most_entries_in_newer = -1
    for path in reversed(copies):  # nyeste først
        entries = backup_entries(path)
        if entries is not None and entries > most_entries_in_newer:
            most_entries_in_newer = entries
            spared.add(path)
    removed = tuple(path for path in doomed if path not in spared)
    for path in removed:
        path.unlink()
    return removed


def backup_trade_log(
    source: Path, dest: Path, *, today: date | None = None, keep: int = KEEP_COPIES
) -> BackupResult:
    """Kopier handelsloggen til `dest` og rydd gamle kopier.

    Reiser InvalidLogError før noe i `dest` er rørt hvis kilden er ugyldig.
    """
    if keep < 1:
        raise ValueError("keep må være minst 1")
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise InvalidLogError(f"kan ikke leses ({exc})") from exc
    source_entries = count_entries(raw)

    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Leses før dagens kopi eventuelt byttes ut: det er denne kilden måles mot.
    previous, previous_entries = newest_valid_backup(dest) or (None, None)
    target = dest / backup_name(today or date.today())
    existing_entries = backup_entries(target)  # None = ingen kopi i dag, eller den er ødelagt
    # Samme dag: bytt bare ut kopien hvis kilden har minst like mange entries.
    written = existing_entries is None or source_entries >= existing_entries
    if written:
        write_atomic(target, raw)  # nøyaktig de bytene som ble validert
    else:
        # Dagens kopi er normalt også den nyeste. Er den ikke det (en kopi datert
        # fram i tid etter feil klokke), er det likevel dagens kopi kilden er
        # mindre enn — så en beholdt kopi alltid gir krympe-varsel.
        previous, previous_entries = target, existing_entries
    removed = prune_backups(dest, keep)
    return BackupResult(
        path=target,
        source_entries=source_entries,
        existing_entries=existing_entries,
        written=written,
        removed=removed,
        previous=previous,
        previous_entries=previous_entries,
    )


def free_bytes(path: Path) -> int:
    """Ledig plass i byte på disken `path` ligger på."""
    return shutil.disk_usage(path).free


def send_desktop_notification(title: str, body: str) -> None:
    """Skrivebordsvarsel via notify-send. Feiler varselet, logges det bare."""
    command = [
        NOTIFY_SEND,
        "--urgency=critical",
        "--app-name=bedrock",
        "--icon=dialog-warning",
        title,
        body,
    ]
    try:
        subprocess.run(command, check=True, timeout=NOTIFY_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"{LOG_PREFIX} fikk ikke sendt skrivebordsvarsel: {exc}", file=sys.stderr)


def check_disk_space(
    path: Path,
    *,
    min_free_gb: float = MIN_FREE_GB,
    free_bytes_reader: FreeBytesReader = free_bytes,
    notifier: Notifier = send_desktop_notification,
) -> bool:
    """True hvis det er nok ledig plass. Under grensa: advarsel + skrivebordsvarsel."""
    free_gb = free_bytes_reader(path) / BYTES_PER_GB
    if free_gb >= min_free_gb:
        return True
    message = (
        f"{free_gb:.2f} GB ledig på disken med {path} (grense {min_free_gb:g} GB). "
        "Full disk kan gi tapt logg-skriving i boten."
    )
    print(f"{LOG_PREFIX} ADVARSEL, lite diskplass: {message}", file=sys.stderr)
    notifier("Bedrock: lite diskplass", message)
    return False


def warn_shrunk_log(
    source: Path, result: BackupResult, *, notifier: Notifier = send_desktop_notification
) -> None:
    """Advarsel + skrivebordsvarsel: kilden har færre entries enn nyeste gyldige kopi.

    Boten legger bare til entries, så færre enn sist betyr at handler mangler
    i loggen. Kopien som nevnes ryddes ikke bort før loggen har vokst forbi
    den (se prune_backups).
    """
    message = (
        f"{source} har {result.source_entries} entries, nyeste kopi har "
        f"{result.previous_entries}. Boten legger bare til entries, så handler kan mangle "
        f"i loggen. Siste fulle kopi: {result.previous}"
    )
    print(f"{LOG_PREFIX} ADVARSEL, handelsloggen har krympet: {message}", file=sys.stderr)
    notifier("Bedrock: handelsloggen har krympet", message)


def resolve_dest(cli_dest: Path | None, environ: Mapping[str, str]) -> Path:
    """Målmappa: --dest vinner over BEDROCK_BACKUP_DIR, som vinner over ~/bedrock-backup."""
    if cli_dest is not None:
        return cli_dest.expanduser()
    env_dest = environ.get(DEST_ENV_VAR, "").strip()
    if env_dest:
        return Path(env_dest).expanduser()
    return DEFAULT_DEST


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("må være minst 1")
    return value


def main(
    argv: list[str] | None = None,
    *,
    free_bytes_reader: FreeBytesReader = free_bytes,
    notifier: Notifier = send_desktop_notification,
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--source", type=Path, default=DEFAULT_SOURCE, help="Handelsloggen som kopieres."
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=None,
        help=f"Målmappe utenfor repoet (standard: ${DEST_ENV_VAR}, ellers {DEFAULT_DEST}).",
    )
    parser.add_argument(
        "--keep", type=_positive_int, default=KEEP_COPIES, help="Antall kopier som beholdes."
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=MIN_FREE_GB,
        help="Varsle når ledig plass (GB) på disken repoet ligger på er under dette.",
    )
    args = parser.parse_args(argv)

    # Vakten kjøres uansett hvordan kopieringen går — full disk er nettopp når
    # loggen kan være skadet.
    try:
        check_disk_space(
            REPO_ROOT,
            min_free_gb=args.min_free_gb,
            free_bytes_reader=free_bytes_reader,
            notifier=notifier,
        )
    except OSError as exc:
        print(f"{LOG_PREFIX} fikk ikke lest ledig diskplass: {exc}", file=sys.stderr)

    dest = resolve_dest(args.dest, os.environ)
    if dest.resolve().is_relative_to(REPO_ROOT):
        print(
            f"{LOG_PREFIX} FEIL: målmappa {dest} ligger inne i repoet. Kopien må ligge "
            "utenfor — repoet pushes til GitHub og loggen inneholder kontodata.",
            file=sys.stderr,
        )
        return EXIT_FAILED

    try:
        result = backup_trade_log(args.source, dest, keep=args.keep)
    except InvalidLogError as exc:
        print(
            f"{LOG_PREFIX} FEIL: kilden {args.source} er ugyldig — {exc}. "
            "Ingen kopi tatt, eldre kopier er urørt.",
            file=sys.stderr,
        )
        return EXIT_FAILED
    except OSError as exc:
        print(f"{LOG_PREFIX} FEIL: kopieringen til {dest} feilet — {exc}", file=sys.stderr)
        return EXIT_FAILED

    if result.shrunk:
        warn_shrunk_log(args.source, result, notifier=notifier)
    if result.written:
        print(f"{LOG_PREFIX} kopierte {result.source_entries} entries til {result.path}")
    else:
        print(
            f"{LOG_PREFIX} beholder dagens kopi {result.path} ({result.existing_entries} "
            f"entries) — kilden har færre ({result.source_entries})"
        )
    if result.removed:
        print(
            f"{LOG_PREFIX} slettet {len(result.removed)} gamle kopier "
            f"(beholder de {args.keep} nyeste)"
        )
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
