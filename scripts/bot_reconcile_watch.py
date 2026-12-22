#!/usr/bin/env python3
"""Bot-vakt: desktop-varsel når boten har sluttet å avstemme mot megler.

Frisk bot logger en linje med «[RECONCILE]» omtrent hvert 15. minutt. To
ganger på seks uker var boten ute i dagevis uten at noen fikk vite det (død
11.–24. nov etter token-feil, hengt 14.–19. des med levende prosess). Vakten
kjøres hvert 5. minutt av bedrock-bot-watch.timer og viser et varsel på
skjermen med notify-send. Den restarter aldri noe selv.

Varsler når alt dette stemmer:
  1. Markedet er åpent: søndag 23:00 til fredag 22:00 Europe/Oslo.
  2. Maskinen har vært våken sammenhengende i minst 20 min (siden boot eller
     siste oppvåkning fra dvale). Boten bruker inntil ca. 17 min på å bli
     klar etter oppvåkning.
  3. Boten har ikke logget «[RECONCILE]» de siste 25 min, eller bot-uniten
     står i «failed».

Får vakten ikke lest journalen, kan den ikke vurdere boten. Varer det i mer
enn 25 våkne minutter mens markedet er åpent, varsler den om det i stedet:
«Bot-vakten får ikke lest status».

Hvert av de to varslene vises høyst én gang per 60 min. Tersklene er
konstantene under og kan overstyres fra kommandolinja.

Bruk:
    python3 scripts/bot_reconcile_watch.py                 # vanlig kjøring
    python3 scripts/bot_reconcile_watch.py --dry-run -v    # vis vurderingen, send ingenting

Kun standardbiblioteket, så vakten virker også når .venv er ødelagt.

Exit-kode: 0 = ok (også når varsel er sendt), 1 = vakten fikk ikke lest
status, levert varselet eller skrevet sperre-fila.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BOT_UNIT = "bedrock-bot.service"
RECONCILE_MARKER = "[RECONCILE]"

# Markedet er stengt fra MARKET_CLOSE til MARKET_OPEN i samme uke.
# (ukedag, time, minutt) i MARKET_TZ; mandag = 0, søndag = 6.
MARKET_TZ = ZoneInfo("Europe/Oslo")
MARKET_CLOSE = (4, 22, 0)  # fredag 22:00
MARKET_OPEN = (6, 23, 0)  # søndag 23:00

MIN_AWAKE_MIN = 20.0
MAX_RECONCILE_AGE_MIN = 25.0
REPEAT_AFTER_MIN = 60.0

# ActiveState der det varsles uten å vente på reconcile-alderen. «failed» =
# systemd har gitt opp boten. Andre tilstander går via reconcile-regelen:
# «inactive» er oftest en bevisst stopp som startes igjen straks,
# «activating» er auto-restart.
DOWN_STATES = frozenset({"failed"})
UNKNOWN_STATE = "ukjent"

KIND_DOWN = "bot_nede"
KIND_STALE = "ingen_reconcile"
KIND_READ_ERROR = "lesefeil"

LOOK_COMMAND = "journalctl --user -u bedrock-bot -n 50"
RESTART_COMMAND = "systemctl --user restart bedrock-bot"
WATCH_LOOK_COMMAND = "journalctl --user -u bedrock-bot-watch -n 20"

# Dvale-linjer i denne maskinens journal: kjernen skriver «PM: suspend entry
# (deep)» / «PM: suspend exit», systemd-sleep skriver «Performing sleep
# operation 'suspend'...» / «System returned from sleep operation 'suspend'.»
SLEEP_SOURCES = ("kernel", "systemd-sleep")
SLEEP_PATTERN = r"PM: suspend (entry|exit)|sleep operation"

# journalctl hopper over journalfiler den ikke får lest (kuttet eller skadet
# etter en hard avslutning), skriver én advarsel per fil på stderr og leser
# resten som normalt: «Journal file … is truncated, ignoring file.» Linjer
# med disse tekstene er derfor ikke lesefeil. Den andre teksten er linje to
# i advarselen «… uses an unsupported feature, ignoring file.»
JOURNAL_SKIPPED_FILE_MARKERS = ("ignoring file", "SYSTEMD_LOG_LEVEL=debug journalctl --file=")

JOURNALCTL = "/usr/bin/journalctl"
SYSTEMCTL = "/usr/bin/systemctl"
NOTIFY_SEND = "/usr/bin/notify-send"
COMMAND_TIMEOUT_S = 20.0

STATE_FILE_NAME = "bot_reconcile_watch.json"
# Nøkler i sperre-fila. Varsel om boten og varsel om lesefeil har hver sin
# sperre, så «får ikke lest status» ikke holder tilbake «boten er nede».
STATE_BOT_SENT = "last_sent"
STATE_READ_ERROR_SENT = "read_error_sent"
# CLOCK_MONOTONIC da lesingen begynte å feile. Fjernes når lesingen virker.
STATE_READ_ERROR_SINCE = "read_error_since_monotonic"
LOG_PREFIX = "[bot-vakt]"


@dataclass(frozen=True)
class Alert:
    """Ett varsel. `kind` sier hvilken regel som slo til."""

    kind: str
    title: str
    body: str


class ReadError(RuntimeError):
    """Vakten fikk ikke lest status fra journalctl eller systemctl."""


class NotifyError(RuntimeError):
    """notify-send fikk ikke levert varselet."""


# ---------------------------------------------------------------------------
# Ren logikk
# ---------------------------------------------------------------------------


def _week_minute(point: tuple[int, int, int]) -> int:
    weekday, hour, minute = point
    return (weekday * 24 + hour) * 60 + minute


def market_open(now: datetime) -> bool:
    """Sant fra søndag 23:00 til fredag 22:00 lokal tid (sommertid følger med)."""
    if now.tzinfo is None:
        raise ValueError("now må ha tidssone")
    local = now.astimezone(MARKET_TZ)
    minute = _week_minute((local.weekday(), local.hour, local.minute))
    return not (_week_minute(MARKET_CLOSE) <= minute < _week_minute(MARKET_OPEN))


def format_duration(span: timedelta) -> str:
    """Kort norsk varighet: «37 min», «2 t 6 min», «5 d 8 t»."""
    minutes = max(0, int(span.total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} t {minutes} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} t"


def _clock(moment: datetime) -> str:
    return moment.astimezone(MARKET_TZ).strftime("%d.%m kl. %H:%M")


def decide(
    now: datetime,
    awake_since: datetime,
    last_reconcile: datetime | None,
    bot_state: str,
    *,
    min_awake: timedelta = timedelta(minutes=MIN_AWAKE_MIN),
    max_reconcile_age: timedelta = timedelta(minutes=MAX_RECONCILE_AGE_MIN),
) -> Alert | None:
    """Avgjør om det skal varsles. Leser ingenting selv.

    now, awake_since og last_reconcile må ha tidssone. last_reconcile er None
    når journalen ikke har noen «[RECONCILE]»-linje. bot_state er uniten sin
    ActiveState («active», «failed», …).
    """
    if not market_open(now):
        return None
    if now - awake_since < min_awake:
        return None

    commands = f"Se: {LOOK_COMMAND}\nRestart: {RESTART_COMMAND}"

    if bot_state in DOWN_STATES:
        if last_reconcile is None:
            latest = "Fant ingen reconcile i journalen."
        else:
            age = format_duration(now - last_reconcile)
            latest = f"Siste reconcile for {age} siden ({_clock(last_reconcile)})."
        return Alert(KIND_DOWN, f"Bedrock-bot kjører ikke ({bot_state})", f"{latest}\n{commands}")

    if last_reconcile is None:
        return Alert(
            KIND_STALE,
            "Bedrock-bot: ingen reconcile i journalen",
            f"Fant ingen {RECONCILE_MARKER}-linje fra boten. Bot-uniten er {bot_state}.\n{commands}",
        )
    if now - last_reconcile > max_reconcile_age:
        return Alert(
            KIND_STALE,
            f"Bedrock-bot: ingen reconcile på {format_duration(now - last_reconcile)}",
            f"Siste reconcile {_clock(last_reconcile)}. Bot-uniten er {bot_state}.\n{commands}",
        )
    return None


def track_read_error(state: dict[str, Any], monotonic_now: float) -> timedelta:
    """Før en lesefeil inn i `state` og returner hvor lenge lesingen har feilet.

    Første feil lagrer klokka, og den fjernes når lesingen virker igjen.
    Måles på CLOCK_MONOTONIC, som står stille mens maskinen sover. Da blir to
    feil med en natts dvale imellom ikke til én lang feil.
    """
    since = state.get(STATE_READ_ERROR_SINCE)
    if (
        isinstance(since, (int, float))
        and not isinstance(since, bool)
        and 0 <= since <= monotonic_now
    ):
        return timedelta(seconds=monotonic_now - since)
    # Første feil. Er lagret klokke større enn nå, er fila fra før en omstart
    # (klokka starter på null ved boot), og vi begynner på nytt.
    state[STATE_READ_ERROR_SINCE] = monotonic_now
    return timedelta(0)


def decide_read_error(
    now: datetime,
    failing_for: timedelta,
    error: str,
    *,
    max_age: timedelta = timedelta(minutes=MAX_RECONCILE_AGE_MIN),
) -> Alert | None:
    """Avgjør om det skal varsles om at vakten ikke får lest status.

    failing_for er hvor lenge lesingen har feilet sammenhengende, i våken tid.
    Grensen er den samme som for reconcile-alderen: så lenge kan boten være
    ute uten at vakten ser det.
    """
    if not market_open(now):
        return None
    if failing_for <= max_age:
        return None
    return Alert(
        KIND_READ_ERROR,
        "Bot-vakten får ikke lest status",
        f"Lesingen har feilet i {format_duration(failing_for)}, så boten overvåkes ikke.\n"
        f"{' '.join(error.split())}\nSe: {WATCH_LOOK_COMMAND}",
    )


def should_send(now: datetime, last_sent: datetime | None, repeat_after: timedelta) -> bool:
    """Sant hvis det ikke er varslet de siste `repeat_after`.

    Sperren for bot-varsler gjelder begge typene samlet. Da kommer det ikke et
    nytt varsel bare fordi tilstanden skifter underveis, f.eks. i det
    operatøren starter en død bot og den ennå ikke har rukket sin første
    reconcile.
    """
    if last_sent is None or last_sent > now:  # fram i tid = klokka er stilt
        return True
    return now - last_sent >= repeat_after


# ---------------------------------------------------------------------------
# Sperre-fila: når det sist ble varslet, og om lesingen feiler
# ---------------------------------------------------------------------------


def default_state_path() -> Path:
    """$XDG_RUNTIME_DIR/bedrock/ (tømmes ved omstart), ellers ~/.cache/bedrock/."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime_dir) if runtime_dir else Path.home() / ".cache"
    return base / "bedrock" / STATE_FILE_NAME


def load_state(path: Path) -> dict[str, Any] | None:
    """Det vakten husker mellom kjøringene. {} = ingen fil, None = ødelagt fil."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("ikke et JSON-objekt")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        print(f"{LOG_PREFIX} kunne ikke lese {path} ({exc}) — begynner på nytt", file=sys.stderr)
        return None
    return raw


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def sent_time(state: dict[str, Any], key: str) -> datetime | None:
    """Når varselet under `key` sist ble sendt. Mangler eller ugyldig = aldri."""
    value = state.get(key)
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            raise ValueError("tidspunkt uten tidssone")
    except (TypeError, ValueError) as exc:
        print(
            f"{LOG_PREFIX} ugyldig {key} i sperre-fila ({exc}) — regnes som aldri varslet",
            file=sys.stderr,
        )
        return None
    return moment


# ---------------------------------------------------------------------------
# Tynne lesere rundt journalctl og systemctl
# ---------------------------------------------------------------------------


def _run(cmd: list[str], error: type[RuntimeError] = ReadError) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise error(f"{cmd[0]} kunne ikke kjøres: {exc}") from exc


def _journal_errors(stderr: str) -> str:
    """stderr fra journalctl uten advarslene om journalfiler den hoppet over."""
    lines = (line.strip() for line in stderr.splitlines())
    return "\n".join(
        line
        for line in lines
        if line and not any(marker in line for marker in JOURNAL_SKIPPED_FILE_MARKERS)
    )


def _latest_journal_entry(filters: list[str]) -> dict[str, Any] | None:
    """Nyeste journal-linje som passer filteret, eller None når ingen passer.

    Filteret må inneholde --grep. Da gir journalctl exit 1 uten feilmelding
    når ingenting passer. Advarsler om journalfiler som er hoppet over teller
    ikke som feilmelding. Alt annet uten treff regnes som lesefeil.

    Merk: med --output=json skriver journalctl ikke hintet om manglende
    tilgang til systemjournalen. Mister brukeren den tilgangen, ser det ut
    som «ingen treff».
    """
    res = _run([JOURNALCTL, *filters, "--lines=1", "--output=json", "--no-pager"])
    out = res.stdout.strip()
    err = _journal_errors(res.stderr)
    if res.returncode == 0 and out:
        try:
            entry = json.loads(out.splitlines()[-1])
        except json.JSONDecodeError as exc:
            raise ReadError(f"journalctl ga ugyldig JSON: {exc}") from exc
        if not isinstance(entry, dict):
            raise ReadError("journalctl ga JSON som ikke er et objekt")
        return entry
    if res.returncode in (0, 1) and not out and not err:
        return None
    detail = err or res.stderr.strip()
    raise ReadError(f"journalctl feilet (exit {res.returncode}): {detail[:300]}")


def _micros(entry: dict[str, Any], field: str) -> int:
    try:
        return int(entry[field])
    except (KeyError, TypeError, ValueError) as exc:
        raise ReadError(f"journal-linje mangler {field}") from exc


def read_last_reconcile() -> datetime | None:
    """Tidspunktet for botens nyeste «[RECONCILE]»-linje, eller None."""
    entry = _latest_journal_entry(
        ["--user", f"--unit={BOT_UNIT}", f"--grep={re.escape(RECONCILE_MARKER)}"]
    )
    if entry is None:
        return None
    return datetime.fromtimestamp(_micros(entry, "__REALTIME_TIMESTAMP") / 1e6, tz=timezone.utc)


def read_awake_seconds() -> float:
    """Sekunder maskinen har vært sammenhengende våken.

    Siden boot hvis den ikke har sovet i denne booten, ellers siden nyeste
    dvale-linje. Regnes på CLOCK_MONOTONIC, som står stille mens maskinen
    sover. Da blir svaret riktig også i det timeren fyrer rett etter
    oppvåkning, før «suspend exit» har rukket å komme i journalen: linja
    «suspend entry» fra før dvalen er da bare noen sekunder gammel.
    """
    since_boot = time.clock_gettime(time.CLOCK_BOOTTIME)
    entry = _latest_journal_entry(
        [
            "--boot",
            *[f"--identifier={source}" for source in SLEEP_SOURCES],
            f"--grep={SLEEP_PATTERN}",
        ]
    )
    if entry is None:
        return since_boot
    since_entry = time.clock_gettime(time.CLOCK_MONOTONIC) - (
        _micros(entry, "__MONOTONIC_TIMESTAMP") / 1e6
    )
    return max(0.0, min(since_boot, since_entry))


def read_bot_state() -> str:
    """Bot-uniten sin ActiveState («active», «failed», «inactive», …)."""
    res = _run([SYSTEMCTL, "--user", "show", BOT_UNIT, "--property=ActiveState", "--value"])
    state = res.stdout.strip()
    if res.returncode != 0 or not state:
        raise ReadError(
            f"systemctl show feilet (exit {res.returncode}): {res.stderr.strip()[:300]}"
        )
    return state


def send_alert(alert: Alert) -> None:
    """Vis varselet på skjermen. critical = blir stående til det klikkes bort."""
    cmd = [
        NOTIFY_SEND,
        "--urgency=critical",
        "--app-name=bedrock",
        "--icon=dialog-error",
        alert.title,
        alert.body,
    ]
    res = _run(cmd, NotifyError)
    if res.returncode != 0:
        raise NotifyError(f"notify-send exit {res.returncode}: {res.stderr.strip()[:300]}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _non_negative_minutes(text: str) -> float:
    value = float(text)
    if value < 0:
        raise argparse.ArgumentTypeError("må være 0 eller mer")
    return value


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Desktop-varsel når bedrock-bot har sluttet å avstemme mot megler."
    )
    parser.add_argument(
        "--min-awake-min",
        type=_non_negative_minutes,
        default=MIN_AWAKE_MIN,
        help="minutter maskinen må ha vært våken før vakten kan varsle (default: %(default)s)",
    )
    parser.add_argument(
        "--max-reconcile-age-min",
        type=_non_negative_minutes,
        default=MAX_RECONCILE_AGE_MIN,
        help=(
            "minutter uten [RECONCILE], eller uten at vakten får lest status, "
            "før det varsles (default: %(default)s)"
        ),
    )
    parser.add_argument(
        "--repeat-after-min",
        type=_non_negative_minutes,
        default=REPEAT_AFTER_MIN,
        help="minste antall minutter før samme varsel gjentas (default: %(default)s)",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help=(
            "fil der vakten husker siste varsel og pågående lesefeil "
            "(default: $XDG_RUNTIME_DIR/bedrock/, ellers ~/.cache/bedrock/)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="vis hva vakten ville gjort, men send ikke varsel og skriv ikke sperre-fil",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="skriv status også når alt er i orden"
    )
    return parser.parse_args(argv)


def _status_line(
    now: datetime, awake_since: datetime, last_reconcile: datetime | None, bot_state: str
) -> str:
    reconcile = (
        "ingen reconcile i journalen"
        if last_reconcile is None
        else f"siste reconcile for {format_duration(now - last_reconcile)} siden"
    )
    return (
        f"{LOG_PREFIX} marked {'åpent' if market_open(now) else 'stengt'}, "
        f"våken {format_duration(now - awake_since)}, {reconcile}, bot {bot_state}"
    )


def _assess(
    args: argparse.Namespace, now: datetime, state: dict[str, Any]
) -> tuple[Alert | None, int]:
    """Les status og avgjør. Returnerer (varsel eller None, exit-kode).

    Fører en pågående lesefeil inn i `state` og fjerner den når lesingen virker.
    """
    talk = args.verbose or args.dry_run
    max_reconcile_age = timedelta(minutes=args.max_reconcile_age_min)
    try:
        awake_since = now - timedelta(seconds=read_awake_seconds())
        last_reconcile = read_last_reconcile()
    except ReadError as exc:
        print(f"{LOG_PREFIX} FEIL: {exc}", file=sys.stderr)
        failing_for = track_read_error(state, time.clock_gettime(time.CLOCK_MONOTONIC))
        if talk:
            print(f"{LOG_PREFIX} lesingen har feilet i {format_duration(failing_for)}")
        return decide_read_error(now, failing_for, str(exc), max_age=max_reconcile_age), 1

    state.pop(STATE_READ_ERROR_SINCE, None)  # lesingen virker (igjen)
    exit_code = 0
    try:
        bot_state = read_bot_state()
    except ReadError as exc:
        # Reconcile-regelen gjelder uansett, så vi vurderer videre uten unit-status.
        print(f"{LOG_PREFIX} FEIL: {exc} — vurderer uten unit-status", file=sys.stderr)
        bot_state = UNKNOWN_STATE
        exit_code = 1
    if talk:
        print(_status_line(now, awake_since, last_reconcile, bot_state))
    alert = decide(
        now,
        awake_since,
        last_reconcile,
        bot_state,
        min_awake=timedelta(minutes=args.min_awake_min),
        max_reconcile_age=max_reconcile_age,
    )
    return alert, exit_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    state_path: Path = args.state_file or default_state_path()
    now = _now()
    talk = args.verbose or args.dry_run
    stored = load_state(state_path)
    state = dict(stored or {})

    alert, exit_code = _assess(args, now, state)

    delivered: Alert | None = None
    if alert is None:
        if talk:
            print(f"{LOG_PREFIX} ingen varsel")
    else:
        sent_key = STATE_READ_ERROR_SENT if alert.kind == KIND_READ_ERROR else STATE_BOT_SENT
        last_sent = sent_time(state, sent_key)
        if not should_send(now, last_sent, timedelta(minutes=args.repeat_after_min)):
            if talk and last_sent is not None:
                since = format_duration(now - last_sent)
                print(f"{LOG_PREFIX} holdt tilbake (varslet for {since} siden): {alert.title}")
        elif args.dry_run:
            print(f"{LOG_PREFIX} DRY-RUN, ville varslet: {alert.title}\n{alert.body}")
        else:
            try:
                send_alert(alert)
            except NotifyError as exc:
                # Ikke ført som sendt: neste kjøring prøver igjen.
                print(
                    f"{LOG_PREFIX} FEIL: varsel ikke levert ({exc}): {alert.title}",
                    file=sys.stderr,
                )
                exit_code = 1
            else:
                state.update({sent_key: now.isoformat(), "kind": alert.kind, "title": alert.title})
                delivered = alert

    # Lagre før noe annet, så et levert varsel ikke gjentas om 5 min. En
    # ødelagt fil (stored er None) skrives på nytt selv om ingenting er endret.
    save_error: OSError | None = None
    if state != stored and not args.dry_run:
        try:
            save_state(state_path, state)
        except OSError as exc:
            save_error = exc
    if delivered is not None:
        print(f"{LOG_PREFIX} varslet: {delivered.title}")
    if save_error is not None:
        print(f"{LOG_PREFIX} FEIL: kunne ikke skrive {state_path}: {save_error}", file=sys.stderr)
        return 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
