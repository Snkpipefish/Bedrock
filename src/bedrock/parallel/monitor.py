"""Daglig helsesjekk av datainnhentingen, jobbene og boten.

1. ``fetcher_freshness``: ingen fetcher mangler data eller er eldre enn to
   ganger ``stale_hours`` i ``fetch.yaml``.
2. ``failed_jobs``: ingen bedrock-jobb feilet sist den kjørte. Leses fra
   systemloggen, der systemd fører resultatet av hver jobb.
3. ``bot_process``: boten kjører.

En sjekk som ikke finner det den skal lese, er rød. Fram til 2026-12-29
var det to sjekker her som leste loggfiler ingen skrev, og som derfor alltid
var grønne: ``logs/pipeline.log`` (erstattet av ``failed_jobs``) og loggen til
den gamle scalp_edge-boten (fjernet).

Sjekkene begynte som cutover-kriterier i Fase 12 (PLAN § 12.3). Manuell
inspeksjon av de siste 20 setupene er ikke automatisert, og står som en
påminnelse i tekst-rapporten. Sammenligningen med cot-explorer ligger i
``bedrock.parallel.compare`` og kjøres av ``scripts/compare_signals_daily.py``.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Default-stier (kan overskrives av CLI-flagg)
DEFAULT_DB = Path("data/bedrock.db")
DEFAULT_FETCH_YAML = Path("config/fetch.yaml")

# En jobb som feilet, skal være rød til den har lyktes. Den lengste pausen har
# crop_progress, som ikke går fra desember til april.
JOB_LOG_WINDOW = timedelta(days=150)

_FAILED_RESULTS = frozenset({"failed", "timeout", "dependency", "assert"})
# Rapporten avslutter med feil når den er rød. Uten unntaket ville den funnet
# seg selv dagen etter, og aldri blitt grønn igjen. Varslene kjører bare når en
# annen jobb feiler, og det er den jobben som telles. Boten og serveren går hele
# tiden, og systemd fører dem som vellykket straks de er startet.
_NOT_COUNTED = (
    "bedrock-monitor.service",
    "bedrock-notify@",
    "bedrock-bot.service",
    "bedrock-server.service",
)
# Vakten kjører hvert femte minutt, men systemd logger bare de gangene den
# feiler (`LogLevelMax` i enheten). En eldre feil enn dette er altså rettet.
_WATCH_UNIT = "bedrock-bot-watch.service"
_WATCH_FAILURE_LASTS = timedelta(minutes=15)


@dataclass
class CheckResult:
    """Resultat fra én av delsjekk-funksjonene."""

    name: str
    ok: bool
    detail: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class MonitorReport:
    """Aggregat over alle delsjekker."""

    generated_utc: str
    overall_ok: bool
    checks: list[CheckResult]


# ---------------------------------------------------------------------------
# Sjekk-funksjoner
# ---------------------------------------------------------------------------


def check_fetcher_freshness(
    *,
    fetch_yaml: Path = DEFAULT_FETCH_YAML,
    db: Path = DEFAULT_DB,
    now: datetime | None = None,
) -> CheckResult:
    """PLAN § 12.3 #1 (proxy): alle fetchere kjører i forventet kadens.

    OK når ingen fetchere er ``stale`` eller ``missing``. Aging
    (mellom ``stale_hours`` og ``2 × stale_hours``) er en advarsel
    men ikke fail.
    """
    if not fetch_yaml.exists():
        return CheckResult("fetcher_freshness", False, f"fetch.yaml mangler: {fetch_yaml}")
    if not db.exists():
        return CheckResult("fetcher_freshness", False, f"db mangler: {db}")

    # Lat import for å unngå modul-load ved import av monitor.
    from bedrock.config.fetch import load_fetch_config, status_report
    from bedrock.data.store import DataStore

    cfg = load_fetch_config(fetch_yaml)
    store = DataStore(db)
    statuses = status_report(cfg, store, now=now)

    fresh: list[str] = []
    aging: list[str] = []
    stale: list[str] = []
    missing: list[str] = []
    for status in statuses:
        if not status.has_data or status.age_hours is None:
            missing.append(status.name)
        elif status.age_hours < status.stale_hours:
            fresh.append(status.name)
        elif status.age_hours < 2 * status.stale_hours:
            aging.append(status.name)
        else:
            stale.append(status.name)

    ok = not stale and not missing
    parts: list[str] = []
    if fresh:
        parts.append(f"{len(fresh)} fresh")
    if aging:
        parts.append(f"{len(aging)} aging: {','.join(aging)}")
    if stale:
        parts.append(f"{len(stale)} stale: {','.join(stale)}")
    if missing:
        parts.append(f"{len(missing)} missing: {','.join(missing)}")

    return CheckResult(
        name="fetcher_freshness",
        ok=ok,
        detail="; ".join(parts) or "(ingen fetchere konfigurert)",
        data={
            "fresh": fresh,
            "aging": aging,
            "stale": stale,
            "missing": missing,
        },
    )


@dataclass(frozen=True)
class JobResult:
    """Hvordan én kjøring av en systemd-jobb endte."""

    unit: str  # systemtjenestene er merket « (system)»
    result: str  # systemds JOB_RESULT: done, failed, timeout ...
    at: datetime


def _read_job_results(since: datetime) -> list[JobResult]:
    """Jobbene systemd har fullført siden `since`, eldste først."""
    output = subprocess.run(
        [
            "journalctl",
            "--quiet",
            "--no-pager",
            "--output=json",
            "--output-fields=UNIT,USER_UNIT,JOB_RESULT",
            f"--since=@{int(since.timestamp())}",
            "JOB_TYPE=start",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout
    results: list[JobResult] = []
    for line in output.splitlines():
        entry = json.loads(line)
        if "JOB_RESULT" not in entry:
            continue  # jobben starter, den er ikke ferdig
        # Samme navn kan finnes både hos brukeren og i systemet.
        unit = entry.get("USER_UNIT") or f"{entry.get('UNIT')} (system)"
        at = datetime.fromtimestamp(int(entry["__REALTIME_TIMESTAMP"]) / 1e6, tz=timezone.utc)
        results.append(JobResult(unit, entry["JOB_RESULT"], at))
    return results


def _why_unreadable(exc: Exception) -> str:
    """Hvorfor loggen ikke lot seg lese, uten kommandoen som ble kjørt."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"journalctl svarte ikke innen {exc.timeout:.0f} sekunder"
    if isinstance(exc, subprocess.CalledProcessError):
        said = (exc.stderr or "").strip().partition("\n")[0]
        return said or f"journalctl avsluttet med kode {exc.returncode}"
    return str(exc)


def check_failed_jobs(
    *,
    read_results: Callable[[datetime], Iterable[JobResult]] = _read_job_results,
    now: datetime | None = None,
) -> CheckResult:
    """Ingen bedrock-jobb skal ha feilet sist den kjørte.

    En jobb som feilet og siden har lyktes, regnes som i orden.
    """
    now = now or datetime.now(timezone.utc)
    try:
        results = [r for r in read_results(now - JOB_LOG_WINDOW) if r.at <= now]
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return CheckResult(
            "failed_jobs", False, f"kunne ikke lese systemloggen: {_why_unreadable(exc)}"
        )

    latest = {
        r.unit: r
        for r in results
        if r.unit.startswith("bedrock-")
        and ".service" in r.unit  # timerne som slås på ved oppstart, er ikke jobber
        and not r.unit.startswith(_NOT_COUNTED)
        and not (r.unit == _WATCH_UNIT and now - r.at > _WATCH_FAILURE_LASTS)
    }
    if not latest:
        return CheckResult("failed_jobs", False, "fant ingen bedrock-jobber i systemloggen")
    failed = sorted((r for r in latest.values() if r.result in _FAILED_RESULTS), key=lambda r: r.at)
    listed = ", ".join(f"{r.unit} {r.at.astimezone():%d.%m %H:%M}" for r in failed)
    return CheckResult(
        name="failed_jobs",
        ok=not failed,
        detail=(
            f"{len(failed)} av {len(latest)} jobber feilet sist de kjørte: {listed}"
            if failed
            else f"ingen av {len(latest)} jobber feilet sist de kjørte "
            f"(loggen går tilbake til {results[0].at.astimezone():%d.%m.%Y})"
        ),
        data={"failed": [r.unit for r in failed], "jobs_seen": len(latest)},
    )


def _bedrock_bot_proc_running() -> bool:
    """Sann hvis en `bedrock.bot`-prosess finnes i /proc.

    /proc/<pid>/cmdline er world-readable, så dette fungerer selv når
    monitor kjører som root (system-unit) og boten som user-unit —
    `systemctl --user` svarer ikke på tvers av den grensa. Tåler at
    pid-er forsvinner mellom listing og lesing.
    """
    import os

    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return False
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ")
        except OSError:
            continue
        if b"bedrock.bot" in cmd and b"backfill" not in cmd:
            return True
    return False


def check_bot_process(
    *,
    proc_running: Callable[[], bool] | None = None,
) -> CheckResult:
    """Boten skal kjøre — en død bot betyr null trades og null logging.

    2026-09-05→14: bedrock-bot.service exit-et etter et nettverksbrudd og
    ble liggende død i 9 dager uten at monitor flagget det, fordi ingen
    sjekk så på selve prosessen. Tre posisjoner ble lukket hos megler
    uten at signal_log fikk close-event.
    """
    alive = (proc_running or _bedrock_bot_proc_running)()
    return CheckResult(
        name="bot_process",
        ok=alive,
        detail=(
            "bedrock.bot-prosess kjører"
            if alive
            else "ingen bedrock.bot-prosess funnet — sjekk `systemctl --user status bedrock-bot`"
        ),
        data={"running": alive},
    )


# ---------------------------------------------------------------------------
# Orkestrering + formatering
# ---------------------------------------------------------------------------


def run_monitor(
    *,
    fetch_yaml: Path = DEFAULT_FETCH_YAML,
    db: Path = DEFAULT_DB,
    now: datetime | None = None,
    read_job_results: Callable[[datetime], Iterable[JobResult]] = _read_job_results,
    bot_proc_running: Callable[[], bool] | None = None,
) -> MonitorReport:
    """Kjør alle delsjekker og bygg samlet MonitorReport.

    `read_job_results` og `bot_proc_running` er injiserbare for tester.
    Uten dem leses systemloggen og /proc.
    """
    checks = [
        check_fetcher_freshness(fetch_yaml=fetch_yaml, db=db, now=now),
        check_failed_jobs(read_results=read_job_results, now=now),
        check_bot_process(proc_running=bot_proc_running),
    ]
    resolved_now = (now or datetime.now(timezone.utc)).isoformat()
    return MonitorReport(
        generated_utc=resolved_now,
        overall_ok=all(c.ok for c in checks),
        checks=checks,
    )


def format_monitor_text(report: MonitorReport) -> str:
    """Menneskelesbar tekst-rapport for stdout / e-post / Slack-paste."""
    overall = "OK" if report.overall_ok else "FAIL"
    lines: list[str] = [
        "=== Bedrock parallell-drift monitor ===",
        f"Generated: {report.generated_utc}",
        f"Overall:   {overall}",
        "",
    ]
    for check in report.checks:
        flag = "OK  " if check.ok else "FAIL"
        lines.append(f"  [{flag}] {check.name}: {check.detail}")
    lines.extend(
        [
            "",
            "Manuelt steg ikke automatisert (PLAN § 12.3 #5):",
            "  - Inspiser siste 20 publiserte setups: entry-nivå er reelt,",
            "    TP ved reelt nivå, R:R ≥ horisont-min.",
        ]
    )
    return "\n".join(lines) + "\n"


def format_monitor_json(report: MonitorReport) -> str:
    """Maskinlesbar full audit."""
    return json.dumps(asdict(report), indent=2, default=str)


__all__ = [
    "CheckResult",
    "JobResult",
    "MonitorReport",
    "check_bot_process",
    "check_failed_jobs",
    "check_fetcher_freshness",
    "format_monitor_json",
    "format_monitor_text",
    "run_monitor",
]
