"""Tester for bedrock.parallel.monitor (daglig helsesjekk).

Jobbresultatene gis inn som liste. Lesingen av systemloggen testes mot
linjer slik journalctl skriver dem.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bedrock.parallel import monitor
from bedrock.parallel.monitor import (
    CheckResult,
    JobResult,
    MonitorReport,
    check_bot_process,
    check_failed_jobs,
    format_monitor_json,
    format_monitor_text,
    run_monitor,
)

NOW = datetime(2026, 12, 29, 5, 30, tzinfo=timezone.utc)


def _job(unit: str, result: str, hours_ago: float) -> JobResult:
    return JobResult(unit, result, NOW - timedelta(hours=hours_ago))


def _check(*jobs: JobResult) -> CheckResult:
    return check_failed_jobs(read_results=lambda _since: jobs, now=NOW)


# ---------------------------------------------------------------------------
# check_failed_jobs
# ---------------------------------------------------------------------------


def test_failed_jobs_all_done_is_ok() -> None:
    result = _check(
        _job("bedrock-monitor-alert.service", "done", 5),
        _job("bedrock-signals-all.service (system)", "done", 3),
    )
    assert result.ok is True
    assert result.data == {"failed": [], "jobs_seen": 2}
    oldest = (NOW - timedelta(hours=5)).astimezone()
    assert f"loggen går tilbake til {oldest:%d.%m.%Y}" in result.detail


def test_failed_jobs_says_which_job_and_when() -> None:
    result = _check(
        _job("bedrock-fetch-prices.service", "done", 5),
        _job("bedrock-fetch-weather.service", "failed", 2),
    )
    assert result.ok is False
    assert result.data["failed"] == ["bedrock-fetch-weather.service"]
    local = (NOW - timedelta(hours=2)).astimezone()
    assert f"bedrock-fetch-weather.service {local:%d.%m %H:%M}" in result.detail


def test_failed_jobs_counts_only_the_last_run() -> None:
    """Feilet og så lyktes er i orden. Lyktes og så feilet er det ikke."""
    recovered = _check(
        _job("bedrock-fetch-prices.service", "failed", 5),
        _job("bedrock-fetch-prices.service", "done", 4),
    )
    broken = _check(
        _job("bedrock-fetch-prices.service", "done", 5),
        _job("bedrock-fetch-prices.service", "failed", 4),
    )
    assert (recovered.ok, broken.ok) == (True, False)


def test_failed_jobs_does_not_look_past_now() -> None:
    result = _check(
        _job("bedrock-fetch-prices.service", "failed", 5),
        _job("bedrock-fetch-prices.service", "done", -1),
    )
    assert result.ok is False


def test_failed_jobs_keeps_user_and_system_job_with_same_name_apart() -> None:
    """bedrock-signals-all finnes begge steder. Den ene kan ikke dekke for den andre."""
    result = _check(
        _job("bedrock-signals-all.service (system)", "failed", 3),
        _job("bedrock-signals-all.service", "done", 2),
    )
    assert result.data["failed"] == ["bedrock-signals-all.service (system)"]


@pytest.mark.parametrize(
    "unit",
    [
        "bedrock-monitor.service (system)",  # feiler når rapporten er rød
        "bedrock-notify@bedrock-fetch-prices.service",  # kjører bare når prisene feiler
        "bedrock-bot.service",  # går hele tiden, har sin egen sjekk
        "bedrock-server.service (system)",
        "bedrock-fetch-prices.timer",  # slås på ved oppstart
        "apt-daily.service (system)",
    ],
)
def test_failed_jobs_counts_only_jobs_that_say_something(unit: str) -> None:
    result = _check(
        _job(unit, "failed", 24),
        _job("bedrock-fetch-prices.service", "done", 5),
    )
    assert result.data == {"failed": [], "jobs_seen": 1}


@pytest.mark.parametrize(("minutes_ago", "ok"), [(7 * 60, True), (5, False)])
def test_failed_jobs_counts_the_bot_watch_only_while_it_fails(minutes_ago: int, ok: bool) -> None:
    """Vakten kjører hvert femte minutt, og bare feilene havner i loggen."""
    result = _check(
        _job("bedrock-fetch-prices.service", "done", 5),
        _job("bedrock-bot-watch.service", "failed", minutes_ago / 60),
    )
    assert result.ok is ok


@pytest.mark.parametrize("outcome", ["timeout", "dependency", "assert"])
def test_failed_jobs_knows_every_way_a_job_can_fail(outcome: str) -> None:
    assert _check(_job("bedrock-fetch-prices.service", outcome, 5)).ok is False


def test_failed_jobs_that_sees_nothing_is_not_green() -> None:
    """De gamle sjekkene leste filer som ikke fantes, og sto alltid grønt."""
    assert _check().ok is False


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (FileNotFoundError("journalctl"), "journalctl"),
        (
            subprocess.CalledProcessError(1, ["journalctl"], stderr="No journal files.\nHint: …"),
            "No journal files.",
        ),
        (subprocess.CalledProcessError(1, ["journalctl"]), "journalctl avsluttet med kode 1"),
        (
            subprocess.TimeoutExpired(["journalctl"], 60),
            "journalctl svarte ikke innen 60 sekunder",
        ),
        (ValueError("Expecting value: line 1"), "Expecting value: line 1"),
    ],
)
def test_failed_jobs_that_cannot_read_the_log_says_why(error: Exception, reason: str) -> None:
    def unreadable(_since: datetime) -> list[JobResult]:
        raise error

    result = check_failed_jobs(read_results=unreadable, now=NOW)
    assert result.ok is False
    assert result.detail == f"kunne ikke lese systemloggen: {reason}"


@pytest.mark.parametrize(
    ("unit", "days_ago"),
    [("bedrock-fetch-weather_monthly.service", 30), ("bedrock-fetch-crop_progress.service", 126)],
)
def test_job_that_failed_and_has_not_run_since_is_red(
    monkeypatch: pytest.MonkeyPatch, unit: str, days_ago: int
) -> None:
    """2. desember 2026 feilet den månedlige værjobben, og den ble ikke kjørt
    igjen før den 19. Da skal sjekken være rød hele tiden. crop_progress står
    stille fra desember til april."""
    failed_at = NOW - timedelta(days=days_ago)
    asked: list[list[str]] = []

    def journalctl(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        asked.append(command)
        [since] = [int(a.removeprefix("--since=@")) for a in command if a.startswith("--since=@")]
        entry = {
            "USER_UNIT": unit,
            "JOB_RESULT": "failed",
            "__REALTIME_TIMESTAMP": str(int(failed_at.timestamp() * 1e6)),
        }
        logged = [entry] if failed_at.timestamp() >= since else []
        return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, logged)), "")

    monkeypatch.setattr(monitor.subprocess, "run", journalctl)
    result = check_failed_jobs(now=NOW)
    assert result.data["failed"] == [unit]
    # Både brukerens og systemets jobber, og bare når de starter.
    assert "JOB_TYPE=start" in asked[0]
    assert not {"--user", "--system"} & set(asked[0])


def test_job_results_are_read_from_the_system_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tre linjer slik journalctl skriver dem, med feltene som brukes."""
    lines = [
        {
            "UNIT": "bedrock-server.service",
            "JOB_TYPE": "start",
            "__REALTIME_TIMESTAMP": "1798564221000000",
            "MESSAGE": "Starting bedrock-server.service...",
        },
        {
            "UNIT": "bedrock-server.service",
            "JOB_TYPE": "start",
            "JOB_RESULT": "done",
            "__REALTIME_TIMESTAMP": "1798564222000000",
        },
        {
            "USER_UNIT": "bedrock-fetch-prices.service",
            "JOB_TYPE": "start",
            "JOB_RESULT": "failed",
            "__REALTIME_TIMESTAMP": "1798564223000000",
        },
    ]

    def journalctl(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, lines)), "")

    monkeypatch.setattr(monitor.subprocess, "run", journalctl)
    assert monitor._read_job_results(NOW) == [
        JobResult(
            "bedrock-server.service (system)",
            "done",
            datetime.fromtimestamp(1798564222, tz=timezone.utc),
        ),
        JobResult(
            "bedrock-fetch-prices.service",
            "failed",
            datetime.fromtimestamp(1798564223, tz=timezone.utc),
        ),
    ]


# ---------------------------------------------------------------------------
# run_monitor (orkestrering)
# ---------------------------------------------------------------------------


def _report(tmp_path: Path) -> MonitorReport:
    return run_monitor(
        fetch_yaml=tmp_path / "no-fetch.yaml",  # → fetcher-check fail
        db=tmp_path / "no-db",
        now=NOW,
        read_job_results=lambda _since: [_job("bedrock-fetch-prices.service", "done", 5)],
        bot_proc_running=lambda: True,
    )


def test_run_monitor_runs_every_check(tmp_path: Path) -> None:
    report = _report(tmp_path)
    assert {c.name: c.ok for c in report.checks} == {
        "fetcher_freshness": False,  # fetch.yaml finnes ikke
        "failed_jobs": True,
        "bot_process": True,
    }
    assert report.overall_ok is False


def test_bot_process_running_is_ok() -> None:
    res = check_bot_process(proc_running=lambda: True)
    assert res.ok is True
    assert res.data == {"running": True}


def test_bot_process_dead_fails_with_hint() -> None:
    """2026-09-05→14: død bot i 9 dager uten varsel. Sjekken skal feile
    og peke operatør til systemctl."""
    res = check_bot_process(proc_running=lambda: False)
    assert res.ok is False
    assert "systemctl --user status bedrock-bot" in res.detail


def test_format_monitor_text_includes_manual_step(tmp_path: Path) -> None:
    text = format_monitor_text(_report(tmp_path))
    assert "Manuelt steg" in text
    assert "20 publiserte setups" in text


def test_format_monitor_json_is_valid_json(tmp_path: Path) -> None:
    out = format_monitor_json(_report(tmp_path))
    parsed = json.loads(out)
    assert "checks" in parsed
    assert isinstance(parsed["checks"], list)
    assert len(parsed["checks"]) == 3
