"""Tester for `scripts/bot_reconcile_watch.py` (bot-vakten) og unit-filene.

Dekker:
- market_open: kantene fre 22:00 / søn 23:00, vinter, sommer og begge
  sommertidsskift
- decide: frisk bot, gammel reconcile, nettopp våknet, bot failed/inactive,
  stengt marked, egne terskler
- track_read_error + decide_read_error: vakten varsler om egen lesefeil når
  den har vart i mer enn 25 våkne minutter
- should_send + sperre-fila: høyst ett varsel per 60 min
- leserne rundt journalctl/systemctl/notify-send med falsk subprocess, også
  journalctl sine advarsler om journalfiler den hopper over
- main: varsler én gang, dry-run sender ingenting, leveringsfeil prøves igjen,
  lesefeil varsles med egen sperre
- koblingen mot boten: loggmerket og reconcile-intervallet vakten bygger på
- systemd/bedrock-bot-watch.{service,timer}
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "bot_reconcile_watch.py"
SERVICE_PATH = REPO_ROOT / "systemd" / "bedrock-bot-watch.service"
TIMER_PATH = REPO_ROOT / "systemd" / "bedrock-bot-watch.timer"
BOT_EXIT_SOURCE = REPO_ROOT / "src" / "bedrock" / "bot" / "exit.py"
BOT_CLIENT_SOURCE = REPO_ROOT / "src" / "bedrock" / "bot" / "ctrader_client.py"

# scripts/ er ikke et package — last modulen direkte fra fil-stien.
_spec = importlib.util.spec_from_file_location("bot_reconcile_watch", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
watch = importlib.util.module_from_spec(_spec)
sys.modules["bot_reconcile_watch"] = watch
_spec.loader.exec_module(watch)

OSLO = ZoneInfo("Europe/Oslo")

# Tirsdag 22. des 2026 kl. 17:00 i Oslo — midt i åpent marked.
NOW = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)
LONG_AWAKE = NOW - timedelta(hours=5)
FRESH = NOW - timedelta(minutes=10)
SATURDAY = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# market_open
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("utc", "expected", "oslo_weekday", "oslo_clock"),
    [
        # Vintertid (UTC+1)
        ("2026-12-22 12:00", True, 1, "13:00"),
        ("2026-12-19 12:00", False, 5, "13:00"),
        ("2026-12-18 20:59", True, 4, "21:59"),
        ("2026-12-18 21:00", False, 4, "22:00"),
        ("2026-12-20 21:59", False, 6, "22:59"),
        ("2026-12-20 22:00", True, 6, "23:00"),
        # Sommertid (UTC+2)
        ("2026-07-03 19:59", True, 4, "21:59"),
        ("2026-07-03 20:00", False, 4, "22:00"),
        ("2026-07-05 20:59", False, 6, "22:59"),
        ("2026-07-05 21:00", True, 6, "23:00"),
    ],
)
def test_market_open_weekly_edges(
    utc: str, expected: bool, oslo_weekday: int, oslo_clock: str
) -> None:
    moment = _utc(utc)
    local = moment.astimezone(OSLO)
    # Vokter selve testdataene: riktig ukedag og klokkeslett i Oslo.
    assert (local.weekday(), local.strftime("%H:%M")) == (oslo_weekday, oslo_clock)
    assert watch.market_open(moment) is expected


@pytest.mark.parametrize(
    ("utc", "expected", "oslo_clock"),
    [
        ("2026-03-27 20:59", True, "21:59"),  # fredag, fortsatt vintertid
        ("2026-03-27 21:00", False, "22:00"),
        ("2026-03-29 00:59", False, "01:59"),  # søndag, minuttet før klokka stilles fram
        ("2026-03-29 01:00", False, "03:00"),
        ("2026-03-29 20:59", False, "22:59"),  # søndag kveld, nå sommertid
        ("2026-03-29 21:00", True, "23:00"),  # med fast UTC+1 ville dette vært 22:00 = stengt
    ],
)
def test_market_open_spring_dst_weekend(utc: str, expected: bool, oslo_clock: str) -> None:
    moment = _utc(utc)
    assert moment.astimezone(OSLO).strftime("%H:%M") == oslo_clock
    assert watch.market_open(moment) is expected


@pytest.mark.parametrize(
    ("utc", "expected", "oslo_clock"),
    [
        ("2026-10-23 19:59", True, "21:59"),  # fredag, fortsatt sommertid
        ("2026-10-23 20:00", False, "22:00"),
        ("2026-10-25 00:30", False, "02:30"),  # søndag, første gang klokka er 02:30
        ("2026-10-25 01:30", False, "02:30"),  # andre gang, etter at klokka er stilt tilbake
        ("2026-10-25 21:00", False, "22:00"),  # med fast UTC+2 ville dette vært 23:00 = åpent
        ("2026-10-25 21:59", False, "22:59"),
        ("2026-10-25 22:00", True, "23:00"),
    ],
)
def test_market_open_autumn_dst_weekend(utc: str, expected: bool, oslo_clock: str) -> None:
    moment = _utc(utc)
    assert moment.astimezone(OSLO).strftime("%H:%M") == oslo_clock
    assert watch.market_open(moment) is expected


def test_market_open_other_timezone_same_answer() -> None:
    """Svaret avhenger av øyeblikket, ikke av hvilken tidssone det er oppgitt i."""
    friday_close = _utc("2026-12-18 21:00")
    assert watch.market_open(friday_close.astimezone(ZoneInfo("Asia/Tokyo"))) is False
    assert watch.market_open((friday_close - timedelta(minutes=1)).astimezone(OSLO)) is True


def test_market_open_naive_datetime_raises() -> None:
    with pytest.raises(ValueError):
        watch.market_open(datetime(2026, 12, 22, 12, 0))


# ---------------------------------------------------------------------------
# decide
# ---------------------------------------------------------------------------


def test_decide_healthy_bot_gives_no_alert() -> None:
    assert watch.decide(NOW, LONG_AWAKE, FRESH, "active") is None


def test_decide_stale_reconcile_alerts_with_age_and_commands() -> None:
    alert = watch.decide(NOW, LONG_AWAKE, NOW - timedelta(minutes=37), "active")

    assert alert is not None
    assert alert.kind == watch.KIND_STALE
    assert alert.title == "Bedrock-bot: ingen reconcile på 37 min"
    assert "22.12 kl. 16:23" in alert.body  # Oslo-tid
    assert "journalctl --user -u bedrock-bot -n 50" in alert.body
    assert "systemctl --user restart bedrock-bot" in alert.body


def test_decide_reconcile_exactly_at_limit_gives_no_alert() -> None:
    assert watch.decide(NOW, LONG_AWAKE, NOW - timedelta(minutes=25), "active") is None


def test_decide_reconcile_one_second_past_limit_alerts() -> None:
    last = NOW - timedelta(minutes=25, seconds=1)
    alert = watch.decide(NOW, LONG_AWAKE, last, "active")
    assert alert is not None
    assert alert.kind == watch.KIND_STALE


def test_decide_no_reconcile_in_journal_alerts() -> None:
    alert = watch.decide(NOW, LONG_AWAKE, None, "active")
    assert alert is not None
    assert alert.kind == watch.KIND_STALE
    assert "ingen reconcile i journalen" in alert.title
    assert watch.LOOK_COMMAND in alert.body
    assert watch.RESTART_COMMAND in alert.body


def test_decide_days_old_reconcile_shows_days_and_hours() -> None:
    alert = watch.decide(NOW, LONG_AWAKE, NOW - timedelta(days=5, hours=8, minutes=3), "active")
    assert alert is not None
    assert alert.title == "Bedrock-bot: ingen reconcile på 5 d 8 t"


def test_decide_just_woke_up_gives_no_alert() -> None:
    """Boten bruker inntil ca. 17 min på å bli klar etter oppvåkning."""
    slept_through = NOW - timedelta(hours=6)
    for awake_minutes in (0, 5, 17, 19):
        awake_since = NOW - timedelta(minutes=awake_minutes)
        assert watch.decide(NOW, awake_since, slept_through, "active") is None
    almost = NOW - timedelta(minutes=19, seconds=59)
    assert watch.decide(NOW, almost, slept_through, "active") is None


def test_decide_awake_exactly_min_time_alerts() -> None:
    awake_since = NOW - timedelta(minutes=20)
    alert = watch.decide(NOW, awake_since, NOW - timedelta(hours=6), "active")
    assert alert is not None
    assert alert.kind == watch.KIND_STALE


def test_decide_bot_recovered_after_wake_gives_no_alert() -> None:
    """Våknet for 22 min siden, reconcile kom etter 17 min: alt i orden."""
    awake_since = NOW - timedelta(minutes=22)
    assert watch.decide(NOW, awake_since, NOW - timedelta(minutes=5), "active") is None


def test_decide_market_closed_gives_no_alert() -> None:
    awake_since = SATURDAY - timedelta(hours=5)
    last = SATURDAY - timedelta(hours=10)
    assert watch.decide(SATURDAY, awake_since, last, "active") is None
    assert watch.decide(SATURDAY, awake_since, last, "failed") is None
    assert watch.decide(SATURDAY, awake_since, None, "inactive") is None


def test_decide_bot_failed_alerts_even_with_fresh_reconcile() -> None:
    alert = watch.decide(NOW, LONG_AWAKE, NOW - timedelta(minutes=3), "failed")

    assert alert is not None
    assert alert.kind == watch.KIND_DOWN
    assert alert.title == "Bedrock-bot kjører ikke (failed)"
    assert "for 3 min siden" in alert.body
    assert "journalctl --user -u bedrock-bot -n 50" in alert.body
    assert "systemctl --user restart bedrock-bot" in alert.body


def test_decide_bot_failed_without_any_reconcile_alerts() -> None:
    alert = watch.decide(NOW, LONG_AWAKE, None, "failed")
    assert alert is not None
    assert alert.kind == watch.KIND_DOWN
    assert "ingen reconcile" in alert.body


def test_decide_bot_failed_just_after_wake_gives_no_alert() -> None:
    awake_since = NOW - timedelta(minutes=10)
    assert watch.decide(NOW, awake_since, NOW - timedelta(hours=6), "failed") is None


def test_decide_bot_inactive_with_fresh_reconcile_gives_no_alert() -> None:
    """En bevisst stopp som startes igjen straks skal ikke gi varsel."""
    assert watch.decide(NOW, LONG_AWAKE, NOW - timedelta(minutes=4), "inactive") is None


def test_decide_bot_inactive_with_stale_reconcile_names_the_state() -> None:
    alert = watch.decide(NOW, LONG_AWAKE, NOW - timedelta(minutes=40), "inactive")
    assert alert is not None
    assert alert.kind == watch.KIND_STALE
    assert "inactive" in alert.body


@pytest.mark.parametrize("state", ["activating", "deactivating", "reloading", "ukjent"])
def test_decide_transitional_state_follows_reconcile_rule(state: str) -> None:
    assert watch.decide(NOW, LONG_AWAKE, FRESH, state) is None
    alert = watch.decide(NOW, LONG_AWAKE, NOW - timedelta(minutes=30), state)
    assert alert is not None
    assert alert.kind == watch.KIND_STALE


def test_decide_custom_thresholds_are_respected() -> None:
    last = NOW - timedelta(minutes=37)
    awake_since = NOW - timedelta(minutes=10)

    assert watch.decide(NOW, awake_since, last, "active") is None
    assert (
        watch.decide(NOW, awake_since, last, "active", min_awake=timedelta(minutes=5)) is not None
    )
    assert (
        watch.decide(NOW, LONG_AWAKE, last, "active", max_reconcile_age=timedelta(minutes=45))
        is None
    )


def test_decide_naive_now_raises() -> None:
    naive = datetime(2026, 12, 22, 16, 0)
    with pytest.raises(ValueError):
        watch.decide(naive, naive, naive, "active")


@pytest.mark.parametrize(
    ("span", "expected"),
    [
        (timedelta(seconds=30), "0 min"),
        (timedelta(minutes=37, seconds=59), "37 min"),
        (timedelta(hours=2, minutes=6), "2 t 6 min"),
        (timedelta(hours=23, minutes=59), "23 t 59 min"),
        (timedelta(days=5, hours=8, minutes=30), "5 d 8 t"),
        (timedelta(seconds=-5), "0 min"),
    ],
)
def test_format_duration_cases(span: timedelta, expected: str) -> None:
    assert watch.format_duration(span) == expected


# ---------------------------------------------------------------------------
# Vaktens egen lesefeil: track_read_error + decide_read_error
# ---------------------------------------------------------------------------

SINCE = watch.STATE_READ_ERROR_SINCE
JOURNAL_ERROR = "journalctl feilet (exit 1): Failed to open journal: Bad message"


def test_track_read_error_first_failure_starts_at_zero() -> None:
    state: dict[str, Any] = {}

    assert watch.track_read_error(state, 50_000.0) == timedelta(0)
    assert state == {SINCE: 50_000.0}


def test_track_read_error_later_failure_counts_from_first() -> None:
    state: dict[str, Any] = {SINCE: 50_000.0, "last_sent": "urørt"}

    assert watch.track_read_error(state, 51_560.0) == timedelta(minutes=26)
    assert state == {SINCE: 50_000.0, "last_sent": "urørt"}


def test_track_read_error_start_from_earlier_boot_restarts() -> None:
    """Monoton klokke starter på null ved boot. En lagret verdi som er større
    enn klokka nå, er fra før en omstart."""
    state: dict[str, Any] = {SINCE: 90_000.0}

    assert watch.track_read_error(state, 120.0) == timedelta(0)
    assert state == {SINCE: 120.0}


@pytest.mark.parametrize("stored", ["50000", None, True, -1.0, float("nan"), [50_000.0]])
def test_track_read_error_invalid_stored_start_restarts(stored: Any) -> None:
    state: dict[str, Any] = {SINCE: stored}

    assert watch.track_read_error(state, 60_000.0) == timedelta(0)
    assert state == {SINCE: 60_000.0}


def test_decide_read_error_short_failure_gives_no_alert() -> None:
    for minutes in (0, 5, 20, 25):
        assert watch.decide_read_error(NOW, timedelta(minutes=minutes), JOURNAL_ERROR) is None


def test_decide_read_error_past_limit_alerts_with_reason_and_command() -> None:
    alert = watch.decide_read_error(NOW, timedelta(minutes=31), JOURNAL_ERROR)

    assert alert is not None
    assert alert.kind == watch.KIND_READ_ERROR
    assert alert.title == "Bot-vakten får ikke lest status"
    assert "feilet i 31 min" in alert.body
    assert JOURNAL_ERROR in alert.body
    assert "journalctl --user -u bedrock-bot-watch -n 20" in alert.body


def test_decide_read_error_one_second_past_limit_alerts() -> None:
    alert = watch.decide_read_error(NOW, timedelta(minutes=25, seconds=1), JOURNAL_ERROR)
    assert alert is not None
    assert alert.kind == watch.KIND_READ_ERROR


def test_decide_read_error_market_closed_gives_no_alert() -> None:
    assert watch.decide_read_error(SATURDAY, timedelta(hours=9), JOURNAL_ERROR) is None


def test_decide_read_error_custom_limit_is_respected() -> None:
    failing_for = timedelta(minutes=31)

    assert (
        watch.decide_read_error(NOW, failing_for, JOURNAL_ERROR, max_age=timedelta(minutes=45))
        is None
    )
    assert (
        watch.decide_read_error(NOW, timedelta(minutes=6), JOURNAL_ERROR, max_age=timedelta(0))
        is not None
    )


def test_decide_read_error_multiline_reason_is_put_on_one_line() -> None:
    """Tilgangs-hintet fra journalctl går over tre linjer med innrykk."""
    hint = (
        "journalctl feilet (exit 1): Hint: You are currently not seeing messages\n"
        "      Users in groups 'adm', 'systemd-journal' can see all messages.\n"
        "      Pass -q to turn off this notice."
    )

    alert = watch.decide_read_error(NOW, timedelta(minutes=40), hint)

    assert alert is not None
    assert "not seeing messages Users in groups" in alert.body
    assert alert.body.count("\n") == 2  # varighet, årsak, kommando


def test_decide_read_error_naive_now_raises() -> None:
    with pytest.raises(ValueError):
        watch.decide_read_error(datetime(2026, 12, 22, 16, 0), timedelta(hours=1), JOURNAL_ERROR)


# ---------------------------------------------------------------------------
# Gjentaks-sperre
# ---------------------------------------------------------------------------

HOUR = timedelta(minutes=60)


def test_should_send_never_sent_before() -> None:
    assert watch.should_send(NOW, None, HOUR) is True


def test_should_send_within_hour_is_held_back() -> None:
    assert watch.should_send(NOW, NOW - timedelta(minutes=5), HOUR) is False
    assert watch.should_send(NOW, NOW - timedelta(minutes=59, seconds=59), HOUR) is False


def test_should_send_after_hour_repeats() -> None:
    assert watch.should_send(NOW, NOW - timedelta(minutes=60), HOUR) is True
    assert watch.should_send(NOW, NOW - timedelta(hours=7), HOUR) is True


def test_should_send_timestamp_in_future_is_ignored() -> None:
    """Er klokka stilt tilbake, skal en gammel sperre ikke stenge for varsel."""
    assert watch.should_send(NOW, NOW + timedelta(days=2), HOUR) is True


def test_state_file_missing_is_empty_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert watch.load_state(tmp_path / "finnes-ikke.json") == {}
    assert capsys.readouterr().err == ""


def test_state_file_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "ny-mappe" / "bot_reconcile_watch.json"
    state = {watch.STATE_BOT_SENT: NOW.isoformat(), "kind": watch.KIND_STALE, SINCE: 50_000.5}

    watch.save_state(path, state)

    loaded = watch.load_state(path)
    assert loaded == state
    assert watch.sent_time(loaded, watch.STATE_BOT_SENT) == NOW
    assert not path.with_name(path.name + ".tmp").exists()


@pytest.mark.parametrize("content", [b"ikke json", b"[]", b'"tekst"', b"", b"\xff\xfe{}"])
def test_state_file_corrupt_is_reported_as_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes
) -> None:
    """None skiller «ødelagt» fra «mangler» ({}), så main() kan skrive fila på nytt."""
    path = tmp_path / "state.json"
    path.write_bytes(content)

    assert watch.load_state(path) is None
    assert "kunne ikke lese" in capsys.readouterr().err


def test_state_file_unreadable_path_is_reported_as_none(tmp_path: Path) -> None:
    blocker = tmp_path / "er-en-fil"
    blocker.write_text("x", encoding="utf-8")
    assert watch.load_state(blocker / "state.json") is None


def test_sent_time_missing_key_means_never_sent(capsys: pytest.CaptureFixture[str]) -> None:
    state = {watch.STATE_BOT_SENT: NOW.isoformat()}

    assert watch.sent_time({}, watch.STATE_BOT_SENT) is None
    assert watch.sent_time(state, watch.STATE_READ_ERROR_SENT) is None
    assert watch.sent_time(state, watch.STATE_BOT_SENT) == NOW
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "value",
    [
        5,
        "i går",
        "2026-12-22T16:00:00",  # uten tidssone
        ["2026-12-22T16:00:00+00:00"],
    ],
)
def test_sent_time_invalid_value_means_never_sent(
    capsys: pytest.CaptureFixture[str], value: Any
) -> None:
    assert watch.sent_time({watch.STATE_BOT_SENT: value}, watch.STATE_BOT_SENT) is None
    assert "ugyldig last_sent" in capsys.readouterr().err


def test_default_state_path_uses_runtime_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert watch.default_state_path() == tmp_path / "bedrock" / "bot_reconcile_watch.json"


def test_default_state_path_falls_back_to_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert (
        watch.default_state_path() == tmp_path / ".cache" / "bedrock" / "bot_reconcile_watch.json"
    )


# ---------------------------------------------------------------------------
# Lesere (falsk subprocess — ingen ekte journalctl/systemctl/notify-send)
# ---------------------------------------------------------------------------


class FakeRun:
    """Erstatter subprocess.run og husker kommandoene."""

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[list[str]] = []
        self.raises: BaseException | None = None

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, self.stderr)


def _fake_run(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> FakeRun:
    fake = FakeRun(**kwargs)
    monkeypatch.setattr(watch.subprocess, "run", fake)
    return fake


def _fake_clocks(monkeypatch: pytest.MonkeyPatch, boottime: float, monotonic: float) -> None:
    values = {watch.time.CLOCK_BOOTTIME: boottime, watch.time.CLOCK_MONOTONIC: monotonic}
    real = watch.time.clock_gettime

    def fake(clock: int) -> float:
        return values[clock] if clock in values else real(clock)

    monkeypatch.setattr(watch.time, "clock_gettime", fake)


def test_read_last_reconcile_parses_journal_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    line = json.dumps(
        {
            "MESSAGE": "2026-12-22 17:05:45,765 INFO bedrock.bot.exit: [RECONCILE] 5 åpne posisjoner funnet.",
            "__REALTIME_TIMESTAMP": "1797955545765878",
            "__MONOTONIC_TIMESTAMP": "72926922138",
        }
    )
    fake = _fake_run(monkeypatch, stdout=line + "\n")

    moment = watch.read_last_reconcile()

    assert moment == datetime.fromtimestamp(1797955545.765878, tz=timezone.utc)
    assert moment is not None and moment.tzinfo is not None
    cmd = fake.calls[0]
    assert cmd[0].endswith("journalctl")
    assert "--user" in cmd
    assert "--unit=bedrock-bot.service" in cmd
    assert r"--grep=\[RECONCILE\]" in cmd
    assert "--lines=1" in cmd
    assert "--output=json" in cmd


@pytest.mark.parametrize("returncode", [1, 0])
def test_read_last_reconcile_no_match_gives_none(
    monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    """journalctl --grep uten treff: exit 1 (exit 0 i eldre systemd), ingen utskrift."""
    _fake_run(monkeypatch, returncode=returncode)
    assert watch.read_last_reconcile() is None


def test_read_last_reconcile_journal_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_run(monkeypatch, returncode=1, stderr="Failed to open journal: Permission denied")
    with pytest.raises(watch.ReadError):
        watch.read_last_reconcile()


def test_read_last_reconcile_access_hint_is_not_read_as_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Annen tekst på stderr enn advarsler om hoppede filer er en lesefeil, her
    hintet om manglende tilgang. (journalctl skriver det bare uten
    --output=json, så dette er et vern mot endret oppførsel, ikke dagens.)"""
    hint = "Hint: You are currently not seeing messages from other users and the system."
    _fake_run(monkeypatch, returncode=1, stderr=hint)
    with pytest.raises(watch.ReadError):
        watch.read_last_reconcile()


# Advarslene journalctl (systemd 255) skriver for journalfiler den hopper over.
# Den leser resten som normalt, så dette er ikke lesefeil.
JOURNAL_DIR = "/var/log/journal/0123456789abcdef0123456789abcdef"
SKIPPED_FILE_WARNINGS = [
    f"Journal file {JOURNAL_DIR}/system@0006-ce33.journal~ is truncated, ignoring file.",
    f"Journal file {JOURNAL_DIR}/user-1000@0006-87f6.journal~ corrupted, ignoring file.",
    (
        f"Journal file {JOURNAL_DIR}/system.journal uses an unsupported feature, ignoring file.\n"
        f"Use SYSTEMD_LOG_LEVEL=debug journalctl --file={JOURNAL_DIR}/system.journal"
        " to see the details."
    ),
    f"Too many journal files (limit is at 7168) in scope, ignoring file '{JOURNAL_DIR}/x.journal'.",
    (
        f"An error was encountered while opening journal file or directory {JOURNAL_DIR}/x.journal,"
        " ignoring file: Input/output error"
    ),
]
TRUNCATED_WARNING = SKIPPED_FILE_WARNINGS[0]
ACCESS_HINT = (
    "Hint: You are currently not seeing messages from other users and the system.\n"
    "      Users in groups 'adm', 'systemd-journal' can see all messages.\n"
    "      Pass -q to turn off this notice."
)


@pytest.mark.parametrize("warning", SKIPPED_FILE_WARNINGS)
def test_read_last_reconcile_skipped_journal_file_is_not_a_read_error(
    monkeypatch: pytest.MonkeyPatch, warning: str
) -> None:
    """En kuttet eller skadet journalfil gir en advarsel på stderr, og
    journalctl leser resten. Ingen treff er da fortsatt «ingen treff»."""
    _fake_run(monkeypatch, returncode=1, stderr=warning + "\n")
    assert watch.read_last_reconcile() is None


def test_read_last_reconcile_several_skipped_journal_files_is_not_a_read_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_run(monkeypatch, returncode=1, stderr="\n".join(SKIPPED_FILE_WARNINGS) + "\n")
    assert watch.read_last_reconcile() is None


def test_read_last_reconcile_match_with_skipped_journal_file_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = json.dumps({"MESSAGE": "[RECONCILE] 4", "__REALTIME_TIMESTAMP": "1797955545765878"})
    _fake_run(monkeypatch, stdout=line + "\n", stderr=TRUNCATED_WARNING + "\n")

    moment = watch.read_last_reconcile()

    assert moment == datetime.fromtimestamp(1797955545.765878, tz=timezone.utc)


def test_read_last_reconcile_skipped_file_plus_access_hint_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Står det noe mer enn advarselen på stderr, er det fortsatt en lesefeil."""
    _fake_run(monkeypatch, returncode=1, stderr=f"{TRUNCATED_WARNING}\n{ACCESS_HINT}\n")

    with pytest.raises(watch.ReadError) as excinfo:
        watch.read_last_reconcile()

    # Feilteksten viser den egentlige feilen, ikke advarselen om fila.
    assert "not seeing messages" in str(excinfo.value)
    assert "ignoring file" not in str(excinfo.value)


def test_read_last_reconcile_no_readable_journal_files_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slik svarer journalctl --output=json når ingen journalfil kan åpnes."""
    stderr = "No journal files were opened due to insufficient permissions.\n"
    _fake_run(monkeypatch, returncode=1, stderr=stderr)

    with pytest.raises(watch.ReadError) as excinfo:
        watch.read_last_reconcile()

    assert "insufficient permissions" in str(excinfo.value)


@pytest.mark.parametrize("returncode", [2, 127, -9])
def test_read_last_reconcile_unexpected_exit_code_without_text_raises(
    monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    """Bare exit 0 og 1 kan bety «ingen treff»."""
    _fake_run(monkeypatch, returncode=returncode)
    with pytest.raises(watch.ReadError):
        watch.read_last_reconcile()


def test_read_last_reconcile_unexpected_exit_code_with_skipped_file_warning_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_run(monkeypatch, returncode=2, stderr=TRUNCATED_WARNING + "\n")

    with pytest.raises(watch.ReadError) as excinfo:
        watch.read_last_reconcile()

    assert "is truncated" in str(excinfo.value)  # den eneste teksten som finnes å vise


def test_read_last_reconcile_invalid_json_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_run(monkeypatch, stdout="-- No entries --\n")
    with pytest.raises(watch.ReadError):
        watch.read_last_reconcile()


def test_read_last_reconcile_missing_timestamp_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_run(monkeypatch, stdout='{"MESSAGE": "[RECONCILE] 5"}\n')
    with pytest.raises(watch.ReadError):
        watch.read_last_reconcile()


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired(cmd="journalctl", timeout=20),
        FileNotFoundError("journalctl"),
    ],
)
def test_read_last_reconcile_command_failure_raises(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    fake = _fake_run(monkeypatch)
    fake.raises = error
    with pytest.raises(watch.ReadError):
        watch.read_last_reconcile()


def test_read_awake_seconds_since_last_sleep_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Våken-tid = monoton klokke nå minus monoton klokke på nyeste dvale-linje."""
    _fake_clocks(monkeypatch, boottime=90_000.0, monotonic=50_000.0)
    line = json.dumps({"MESSAGE": "PM: suspend exit", "__MONOTONIC_TIMESTAMP": "49400000000"})
    fake = _fake_run(monkeypatch, stdout=line + "\n")

    assert watch.read_awake_seconds() == pytest.approx(600.0)
    cmd = fake.calls[0]
    assert "--boot" in cmd
    assert "--identifier=kernel" in cmd
    assert "--identifier=systemd-sleep" in cmd
    assert any(arg.startswith("--grep=") and "PM: suspend" in arg for arg in cmd)


def test_read_awake_seconds_right_after_wake_is_small(monkeypatch: pytest.MonkeyPatch) -> None:
    """Timeren fyrer i det maskinen våkner: nyeste linje er «suspend entry» fra
    før dvalen. Monoton klokke sto stille mens maskinen sov, så linja er bare
    sekunder gammel selv om det har gått timer på veggklokka."""
    _fake_clocks(monkeypatch, boottime=90_000.0, monotonic=50_003.0)
    line = json.dumps(
        {"MESSAGE": "PM: suspend entry (deep)", "__MONOTONIC_TIMESTAMP": "50000000000"}
    )
    _fake_run(monkeypatch, stdout=line + "\n")

    assert watch.read_awake_seconds() == pytest.approx(3.0)


def test_read_awake_seconds_no_sleep_since_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_clocks(monkeypatch, boottime=73_170.5, monotonic=73_170.5)
    _fake_run(monkeypatch, returncode=1)
    assert watch.read_awake_seconds() == pytest.approx(73_170.5)


def test_read_awake_seconds_no_sleep_since_boot_and_skipped_journal_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Booten har ingen dvale-linje, og en gammel journalfil er kuttet etter en
    hard avslutning. Vakten skal regne fra boot, ikke gi opp hver kjøring til
    maskinen har sovet én gang."""
    _fake_clocks(monkeypatch, boottime=76_800.0, monotonic=76_800.0)
    _fake_run(monkeypatch, returncode=1, stderr=TRUNCATED_WARNING + "\n")
    assert watch.read_awake_seconds() == pytest.approx(76_800.0)


def test_read_awake_seconds_never_negative(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_clocks(monkeypatch, boottime=100.0, monotonic=50.0)
    line = json.dumps({"MESSAGE": "PM: suspend exit", "__MONOTONIC_TIMESTAMP": "60000000"})
    _fake_run(monkeypatch, stdout=line + "\n")
    assert watch.read_awake_seconds() == 0.0


def test_read_awake_seconds_journal_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_clocks(monkeypatch, boottime=100.0, monotonic=50.0)
    _fake_run(monkeypatch, returncode=1, stderr="Hint: You are currently not seeing messages")
    with pytest.raises(watch.ReadError):
        watch.read_awake_seconds()


def test_sleep_pattern_matches_lines_from_this_machine() -> None:
    """Linjene slik de står i journalen på pc-probook (kjerne + systemd-sleep)."""
    for line in (
        "PM: suspend entry (deep)",
        "PM: suspend exit",
        "Performing sleep operation 'suspend'...",
        "System returned from sleep operation 'suspend'.",
    ):
        assert re.search(watch.SLEEP_PATTERN, line), line
    for line in (
        "printk: Suspending console(s) (use no_console_suspend to debug)",
        "PM: hibernation: Registered nosave memory: [mem 0x00000000-0x00000fff]",
        "Lockdown: systemd-logind: hibernation is restricted; see man kernel_lockdown.7",
    ):
        assert not re.search(watch.SLEEP_PATTERN, line), line


def test_read_bot_state_returns_active_state(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_run(monkeypatch, stdout="failed\n")

    assert watch.read_bot_state() == "failed"
    cmd = fake.calls[0]
    assert cmd[0].endswith("systemctl")
    assert cmd[1:4] == ["--user", "show", "bedrock-bot.service"]
    assert "--property=ActiveState" in cmd


def test_read_bot_state_command_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_run(monkeypatch, returncode=1, stderr="Failed to connect to bus")
    with pytest.raises(watch.ReadError):
        watch.read_bot_state()


def test_read_bot_state_empty_output_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_run(monkeypatch, stdout="\n")
    with pytest.raises(watch.ReadError):
        watch.read_bot_state()


def test_send_alert_calls_notify_send(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_run(monkeypatch)
    alert = watch.Alert(watch.KIND_STALE, "Tittel", "Linje 1\nLinje 2")

    watch.send_alert(alert)

    cmd = fake.calls[0]
    assert cmd[0] == "/usr/bin/notify-send"
    assert "--urgency=critical" in cmd
    assert "--app-name=bedrock" in cmd
    assert cmd[-2:] == ["Tittel", "Linje 1\nLinje 2"]


def test_send_alert_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_run(monkeypatch, returncode=1, stderr="No notification daemon")
    with pytest.raises(watch.NotifyError):
        watch.send_alert(watch.Alert(watch.KIND_DOWN, "Tittel", "Tekst"))


def test_send_alert_missing_binary_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_run(monkeypatch)
    fake.raises = FileNotFoundError("notify-send")
    with pytest.raises(watch.NotifyError):
        watch.send_alert(watch.Alert(watch.KIND_DOWN, "Tittel", "Tekst"))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


class FakeWorld:
    """Styrer det main() leser og klokkene den bruker, og samler varslene den sender."""

    def __init__(self) -> None:
        self.wall = NOW  # veggklokka: tirsdag, åpent marked
        self.monotonic = 50_000.0  # CLOCK_MONOTONIC: går bare mens maskinen er våken
        self.awake_seconds = 5 * 3600.0
        self.reconcile_age: timedelta | None = timedelta(minutes=10)
        self.bot_state = "active"
        self.awake_error: str | None = None
        self.read_error: str | None = None
        self.state_error: str | None = None
        self.notify_error: str | None = None
        self.sent: list[Any] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(watch, "_now", lambda: self.wall)
        monkeypatch.setattr(watch, "read_awake_seconds", self._awake_seconds)
        monkeypatch.setattr(watch, "read_last_reconcile", self._last_reconcile)
        monkeypatch.setattr(watch, "read_bot_state", self._bot_state)
        monkeypatch.setattr(watch, "send_alert", self._send)
        real_clock = watch.time.clock_gettime

        def fake_clock(clock: int) -> float:
            return self.monotonic if clock == watch.time.CLOCK_MONOTONIC else real_clock(clock)

        monkeypatch.setattr(watch.time, "clock_gettime", fake_clock)

    def pass_time(self, awake: timedelta, asleep: timedelta = timedelta(0)) -> None:
        """La det gå tid. Dvale flytter veggklokka, men ikke den monotone."""
        self.wall += awake + asleep
        self.monotonic += awake.total_seconds()

    def _awake_seconds(self) -> float:
        if self.awake_error is not None:
            raise watch.ReadError(self.awake_error)
        return self.awake_seconds

    def _last_reconcile(self) -> datetime | None:
        if self.read_error is not None:
            raise watch.ReadError(self.read_error)
        if self.reconcile_age is None:
            return None
        return self.wall - self.reconcile_age

    def _bot_state(self) -> str:
        if self.state_error is not None:
            raise watch.ReadError(self.state_error)
        return self.bot_state

    def _send(self, alert: Any) -> None:
        if self.notify_error is not None:
            raise watch.NotifyError(self.notify_error)
        self.sent.append(alert)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FakeWorld:
    fake = FakeWorld()
    fake.install(monkeypatch)
    return fake


def _run_main(tmp_path: Path, *extra: str) -> int:
    return watch.main(["--state-file", str(tmp_path / "state.json"), *extra])


def _stored(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))


FIVE_MIN = timedelta(minutes=5)


def _run_every_five_minutes(world: FakeWorld, tmp_path: Path, runs: int, *extra: str) -> list[int]:
    """Kjør main() `runs` ganger, slik timeren gjør: fem våkne minutter etter hver."""
    codes = []
    for _ in range(runs):
        codes.append(_run_main(tmp_path, *extra))
        world.pass_time(awake=FIVE_MIN)
    return codes


def test_main_healthy_bot_exits_zero_without_alert(
    world: FakeWorld, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run_main(tmp_path) == 0
    assert world.sent == []
    assert not (tmp_path / "state.json").exists()
    captured = capsys.readouterr()
    assert captured.out == ""  # stille når alt er i orden
    assert captured.err == ""


def test_main_stale_reconcile_alerts_once_then_holds_back(world: FakeWorld, tmp_path: Path) -> None:
    world.reconcile_age = timedelta(minutes=40)

    assert _run_main(tmp_path) == 0
    assert _run_main(tmp_path) == 0
    assert _run_main(tmp_path) == 0

    assert len(world.sent) == 1
    assert world.sent[0].kind == watch.KIND_STALE
    assert _stored(tmp_path) == {
        watch.STATE_BOT_SENT: NOW.isoformat(),
        "kind": watch.KIND_STALE,
        "title": "Bedrock-bot: ingen reconcile på 40 min",
    }


def test_main_changed_alert_kind_is_also_held_back(world: FakeWorld, tmp_path: Path) -> None:
    """Sperren er felles: død bot som nettopp er startet (active, gammel
    reconcile) skal ikke gi et nytt varsel minuttet etter det forrige."""
    world.bot_state = "failed"
    world.reconcile_age = timedelta(days=13)
    assert _run_main(tmp_path) == 0

    world.bot_state = "active"
    assert _run_main(tmp_path) == 0

    assert [alert.kind for alert in world.sent] == [watch.KIND_DOWN]


def test_main_repeats_after_repeat_interval(world: FakeWorld, tmp_path: Path) -> None:
    world.reconcile_age = timedelta(minutes=40)
    assert _run_main(tmp_path) == 0

    # Flytt forrige varsel 61 min bakover i sperre-fila.
    state_path = tmp_path / "state.json"
    stored = json.loads(state_path.read_text(encoding="utf-8"))
    earlier = datetime.fromisoformat(stored["last_sent"]) - timedelta(minutes=61)
    stored["last_sent"] = earlier.isoformat()
    state_path.write_text(json.dumps(stored), encoding="utf-8")

    assert _run_main(tmp_path) == 0
    assert len(world.sent) == 2


def test_main_repeat_after_option_overrides_default(world: FakeWorld, tmp_path: Path) -> None:
    world.reconcile_age = timedelta(minutes=40)
    assert _run_main(tmp_path, "--repeat-after-min", "0") == 0
    assert _run_main(tmp_path, "--repeat-after-min", "0") == 0
    assert len(world.sent) == 2


def test_main_threshold_options_override_defaults(world: FakeWorld, tmp_path: Path) -> None:
    world.reconcile_age = timedelta(minutes=40)
    world.awake_seconds = 10 * 60.0

    assert _run_main(tmp_path) == 0  # våken bare 10 min
    assert world.sent == []
    assert _run_main(tmp_path, "--max-reconcile-age-min", "45", "--min-awake-min", "5") == 0
    assert world.sent == []  # 40 min er innenfor 45
    assert _run_main(tmp_path, "--min-awake-min", "5") == 0
    assert len(world.sent) == 1


def test_main_just_woke_up_gives_no_alert(world: FakeWorld, tmp_path: Path) -> None:
    world.reconcile_age = timedelta(hours=6)
    world.awake_seconds = 3.0
    assert _run_main(tmp_path) == 0
    assert world.sent == []


def test_main_bot_failed_alerts(world: FakeWorld, tmp_path: Path) -> None:
    world.bot_state = "failed"
    assert _run_main(tmp_path) == 0
    assert [alert.kind for alert in world.sent] == [watch.KIND_DOWN]


def test_main_dry_run_sends_nothing_and_writes_no_state(
    world: FakeWorld, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world.reconcile_age = timedelta(minutes=40, seconds=30)

    assert _run_main(tmp_path, "--dry-run") == 0

    assert world.sent == []
    assert not (tmp_path / "state.json").exists()
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert "ingen reconcile på 40 min" in out


def test_main_notify_failure_exits_one_and_retries_next_run(
    world: FakeWorld, tmp_path: Path
) -> None:
    world.reconcile_age = timedelta(minutes=40)
    world.notify_error = "ingen varslingstjeneste"

    assert _run_main(tmp_path) == 1
    assert not (tmp_path / "state.json").exists()

    world.notify_error = None
    assert _run_main(tmp_path) == 0
    assert len(world.sent) == 1


def test_main_state_file_unwritable_exits_one_after_alert(
    world: FakeWorld, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Varselet er levert, men sperren kan ikke lagres: det skal synes."""
    world.reconcile_age = timedelta(minutes=40)
    blocker = tmp_path / "er-en-fil"
    blocker.write_text("x", encoding="utf-8")

    assert watch.main(["--state-file", str(blocker / "state.json")]) == 1

    assert len(world.sent) == 1
    captured = capsys.readouterr()
    assert "varslet" in captured.out
    assert "kunne ikke skrive" in captured.err


def test_main_journal_unreadable_exits_one_without_alert(
    world: FakeWorld, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world.read_error = "journalctl feilet"

    assert _run_main(tmp_path) == 1

    assert world.sent == []
    assert "FEIL: journalctl feilet" in capsys.readouterr().err
    # Første feil er ført inn, så varigheten kan måles ved neste kjøring.
    assert _stored(tmp_path) == {SINCE: 50_000.0}


def test_main_read_error_up_to_limit_gives_no_alert(world: FakeWorld, tmp_path: Path) -> None:
    world.read_error = JOURNAL_ERROR

    codes = _run_every_five_minutes(world, tmp_path, runs=6)  # etter 0, 5, …, 25 min

    assert codes == [1] * 6
    assert world.sent == []


def test_main_read_error_past_limit_alerts_about_the_watcher(
    world: FakeWorld, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Uten dette varselet ville en vakt som ikke får lest journalen gått ut
    med 1 hvert 5. minutt i dagevis uten at noe vises på skjermen."""
    world.read_error = JOURNAL_ERROR

    codes = _run_every_five_minutes(world, tmp_path, runs=7)  # den siste etter 30 min

    assert codes == [1] * 7  # lesefeilen gir exit 1 også når varselet er levert
    assert [alert.kind for alert in world.sent] == [watch.KIND_READ_ERROR]
    alert = world.sent[0]
    assert alert.title == "Bot-vakten får ikke lest status"
    assert "feilet i 30 min" in alert.body
    assert JOURNAL_ERROR in alert.body
    assert "journalctl --user -u bedrock-bot-watch -n 20" in alert.body
    assert "varslet: Bot-vakten får ikke lest status" in capsys.readouterr().out


def test_main_read_error_limit_follows_max_reconcile_age_option(
    world: FakeWorld, tmp_path: Path
) -> None:
    world.read_error = JOURNAL_ERROR

    _run_every_five_minutes(world, tmp_path, 7, "--max-reconcile-age-min", "45")  # til 30 min
    assert world.sent == []

    assert _run_main(tmp_path, "--max-reconcile-age-min", "10") == 1
    assert [alert.kind for alert in world.sent] == [watch.KIND_READ_ERROR]


def test_main_read_error_alert_repeats_only_after_an_hour(world: FakeWorld, tmp_path: Path) -> None:
    world.read_error = JOURNAL_ERROR

    _run_every_five_minutes(world, tmp_path, runs=18)  # første varsel etter 30 min, så til 85 min
    assert len(world.sent) == 1

    assert _run_main(tmp_path) == 1  # 90 min: en time siden forrige varsel
    assert len(world.sent) == 2
    assert "feilet i 1 t 30 min" in world.sent[1].body


def test_main_read_error_is_forgotten_when_reading_works_again(
    world: FakeWorld, tmp_path: Path
) -> None:
    world.read_error = JOURNAL_ERROR
    _run_every_five_minutes(world, tmp_path, runs=5)  # feilet i 20 min
    assert SINCE in _stored(tmp_path)

    world.read_error = None
    assert _run_every_five_minutes(world, tmp_path, runs=1) == [0]
    assert SINCE not in _stored(tmp_path)

    world.read_error = JOURNAL_ERROR
    _run_every_five_minutes(world, tmp_path, runs=5)  # ny feil, regnes fra null
    assert world.sent == []


def test_main_read_error_counts_awake_time_only(world: FakeWorld, tmp_path: Path) -> None:
    """Én feil rett før dvale og én i det maskinen våkner er to enkeltfeil,
    ikke en feil som har vart hele natta."""
    world.read_error = JOURNAL_ERROR
    assert _run_main(tmp_path) == 1

    world.pass_time(awake=timedelta(seconds=2), asleep=timedelta(hours=8))
    assert _run_main(tmp_path) == 1
    world.pass_time(awake=FIVE_MIN)
    _run_every_five_minutes(world, tmp_path, runs=4)  # 5–20 våkne minutter etter oppvåkning
    assert world.sent == []

    assert _run_main(tmp_path) == 1  # 25 min og 2 s våken tid med lesefeil
    assert [alert.kind for alert in world.sent] == [watch.KIND_READ_ERROR]


def test_main_read_error_start_from_earlier_boot_restarts(world: FakeWorld, tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text(json.dumps({SINCE: 90_000.0}), encoding="utf-8")
    world.read_error = JOURNAL_ERROR
    world.monotonic = 120.0  # to minutter etter boot

    assert _run_main(tmp_path) == 1

    assert world.sent == []
    assert _stored(tmp_path) == {SINCE: 120.0}


def test_main_read_error_market_closed_waits_for_market_open(
    world: FakeWorld, tmp_path: Path
) -> None:
    world.read_error = JOURNAL_ERROR
    world.wall = SATURDAY

    codes = _run_every_five_minutes(world, tmp_path, runs=10)
    assert codes == [1] * 10
    assert world.sent == []

    world.wall = datetime(2026, 12, 20, 22, 5, tzinfo=timezone.utc)  # søndag 23:05 i Oslo
    assert _run_main(tmp_path) == 1
    assert [alert.kind for alert in world.sent] == [watch.KIND_READ_ERROR]


def test_main_awake_time_unreadable_counts_as_read_error(world: FakeWorld, tmp_path: Path) -> None:
    world.awake_error = "journalctl kunne ikke kjøres: timed out"

    codes = _run_every_five_minutes(world, tmp_path, runs=7)

    assert codes == [1] * 7
    assert [alert.kind for alert in world.sent] == [watch.KIND_READ_ERROR]
    assert "timed out" in world.sent[0].body


def test_main_read_error_alert_does_not_hold_back_bot_alert(
    world: FakeWorld, tmp_path: Path
) -> None:
    """Egen sperre: «får ikke lest status» for fem minutter siden skal ikke
    utsette «boten avstemmer ikke» i en time når lesingen virker igjen."""
    world.read_error = JOURNAL_ERROR
    _run_every_five_minutes(world, tmp_path, runs=7)
    assert [alert.kind for alert in world.sent] == [watch.KIND_READ_ERROR]

    world.read_error = None
    world.reconcile_age = timedelta(minutes=40)
    assert _run_main(tmp_path) == 0

    assert [alert.kind for alert in world.sent] == [watch.KIND_READ_ERROR, watch.KIND_STALE]
    stored = _stored(tmp_path)
    assert watch.STATE_READ_ERROR_SENT in stored
    assert watch.STATE_BOT_SENT in stored
    assert SINCE not in stored


def test_main_bot_alert_does_not_hold_back_read_error_alert(
    world: FakeWorld, tmp_path: Path
) -> None:
    world.reconcile_age = timedelta(minutes=40)
    assert _run_every_five_minutes(world, tmp_path, runs=1) == [0]
    assert [alert.kind for alert in world.sent] == [watch.KIND_STALE]

    world.read_error = JOURNAL_ERROR
    _run_every_five_minutes(world, tmp_path, runs=7)  # 35 min etter bot-varselet

    assert [alert.kind for alert in world.sent] == [watch.KIND_STALE, watch.KIND_READ_ERROR]


def test_main_read_error_dry_run_sends_nothing_and_writes_no_state(
    world: FakeWorld, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world.read_error = JOURNAL_ERROR

    assert _run_main(tmp_path, "--dry-run") == 1
    assert not (tmp_path / "state.json").exists()

    # Med en lesefeil som alt har vart i 30 min, viser dry-run varselet.
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({SINCE: world.monotonic - 1800.0}), encoding="utf-8")
    before = state_path.read_text(encoding="utf-8")
    capsys.readouterr()

    assert _run_main(tmp_path, "--dry-run") == 1

    assert world.sent == []
    assert state_path.read_text(encoding="utf-8") == before
    out = capsys.readouterr().out
    assert "lesingen har feilet i 30 min" in out
    assert "DRY-RUN, ville varslet: Bot-vakten får ikke lest status" in out


def test_main_read_error_notify_failure_retries_next_run(world: FakeWorld, tmp_path: Path) -> None:
    world.read_error = JOURNAL_ERROR
    world.notify_error = "ingen varslingstjeneste"

    _run_every_five_minutes(world, tmp_path, runs=7)
    assert world.sent == []
    assert watch.STATE_READ_ERROR_SENT not in _stored(tmp_path)

    world.notify_error = None
    assert _run_main(tmp_path) == 1
    assert [alert.kind for alert in world.sent] == [watch.KIND_READ_ERROR]


def test_main_unit_state_unreadable_still_alerts_on_stale_reconcile(
    world: FakeWorld, tmp_path: Path
) -> None:
    world.state_error = "Failed to connect to bus"
    world.reconcile_age = timedelta(minutes=40)

    assert _run_main(tmp_path) == 1  # lesefeilen skal synes

    assert [alert.kind for alert in world.sent] == [watch.KIND_STALE]
    assert "ukjent" in world.sent[0].body


def test_main_unit_state_unreadable_is_not_tracked_as_read_error(
    world: FakeWorld, tmp_path: Path
) -> None:
    """Uten unit-status ser vakten fortsatt reconcile-alderen. Det er ikke
    «får ikke lest status», uansett hvor lenge det varer."""
    world.state_error = "Failed to connect to bus"

    codes = _run_every_five_minutes(world, tmp_path, runs=8)

    assert codes == [1] * 8
    assert world.sent == []
    assert not (tmp_path / "state.json").exists()


def test_main_healthy_run_leaves_state_file_untouched(
    world: FakeWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({watch.STATE_BOT_SENT: NOW.isoformat()}), encoding="utf-8")

    def refuse(path: Path, state: dict[str, Any]) -> None:
        raise AssertionError("sperre-fila skal ikke skrives når ingenting er endret")

    monkeypatch.setattr(watch, "save_state", refuse)

    assert _run_main(tmp_path) == 0


def test_main_corrupt_state_file_is_rewritten_once(
    world: FakeWorld, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fila leses ved hver kjøring. En ødelagt fil skal ikke gi samme
    advarsel hvert 5. minutt."""
    state_path = tmp_path / "state.json"
    state_path.write_text("ikke json", encoding="utf-8")

    assert _run_main(tmp_path) == 0
    assert "kunne ikke lese" in capsys.readouterr().err
    assert _stored(tmp_path) == {}

    assert _run_main(tmp_path) == 0
    assert capsys.readouterr().err == ""


def test_main_corrupt_state_file_is_left_alone_in_dry_run(world: FakeWorld, tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("ikke json", encoding="utf-8")

    assert _run_main(tmp_path, "--dry-run") == 0

    assert state_path.read_text(encoding="utf-8") == "ikke json"


def test_main_verbose_prints_status_when_healthy(
    world: FakeWorld, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run_main(tmp_path, "--verbose") == 0
    out = capsys.readouterr().out
    assert "marked åpent" in out
    assert "bot active" in out
    assert "ingen varsel" in out


def test_main_negative_threshold_is_rejected(world: FakeWorld, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _run_main(tmp_path, "--min-awake-min", "-1")


# ---------------------------------------------------------------------------
# Skriptet og unit-filene
# ---------------------------------------------------------------------------


def test_script_imports_only_standard_library() -> None:
    """Vakten kjøres med /usr/bin/python3 -I og må ikke trenge .venv."""
    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".")[0])
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}


def test_script_never_restarts_anything() -> None:
    """Vakten varsler bare: ingen systemctl-verb som endrer noe står som
    eget argument i skriptet. (Restart-kommandoen i varselteksten er én
    sammenhengende streng som bare vises til operatøren.)"""
    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
    strings = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for verb in ("start", "stop", "restart", "kill", "enable", "disable", "daemon-reload"):
        assert verb not in strings


def test_bot_still_logs_the_reconcile_marker() -> None:
    """Vakten leter etter «[RECONCILE]» i bot-loggen. Endres loggteksten i
    boten, må vakten endres samtidig."""
    assert f'"{watch.RECONCILE_MARKER} ' in BOT_EXIT_SOURCE.read_text(encoding="utf-8")


def test_reconcile_age_limit_leaves_margin_over_bot_interval() -> None:
    """Terskelen må romme botens reconcile-intervall pluss én vakt-kjøring (5 min)."""
    source = BOT_CLIENT_SOURCE.read_text(encoding="utf-8")
    match = re.search(r"^_RECONCILE_INTERVAL_SEC = (\d+)", source, re.MULTILINE)
    assert match is not None, "fant ikke _RECONCILE_INTERVAL_SEC i ctrader_client.py"
    needed_seconds = int(match.group(1)) + 5 * 60
    assert needed_seconds <= watch.MAX_RECONCILE_AGE_MIN * 60


def test_watched_unit_exists_in_repo() -> None:
    assert (REPO_ROOT / "systemd" / watch.BOT_UNIT).exists()


def _unit_lines(path: Path) -> list[str]:
    assert path.exists(), f"mangler: {path}"
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def test_service_unit_is_oneshot_running_the_script() -> None:
    lines = _unit_lines(SERVICE_PATH)

    assert "[Unit]" in lines
    assert "[Service]" in lines
    assert "Type=oneshot" in lines
    exec_lines = [line for line in lines if line.startswith("ExecStart=")]
    assert exec_lines == [
        "ExecStart=/usr/bin/python3 -I /home/pc/bedrock/scripts/bot_reconcile_watch.py"
    ]
    # Vakten skal ikke lese hemmeligheter og ikke restartes av systemd.
    assert not any(line.startswith(("EnvironmentFile=", "Restart=")) for line in lines)
    # Med timer hvert 5. minutt ville OnFailure= gitt 12 varsler i timen.
    # Skriptet varsler selv om egen lesefeil, gjennom sperren.
    assert not any(line.startswith("OnFailure=") for line in lines)


def test_timer_unit_fires_every_five_minutes() -> None:
    lines = _unit_lines(TIMER_PATH)

    assert "[Timer]" in lines
    assert "OnCalendar=*:0/5" in lines
    assert "Unit=bedrock-bot-watch.service" in lines
    assert "WantedBy=timers.target" in lines
    # Requires= på servicen ville startet den hver gang timeren aktiveres.
    assert not any(line.startswith(("Requires=", "Persistent=")) for line in lines)
