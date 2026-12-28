"""Tester for scripts/archive_bot_feed.py.

Dekker:
- arkivnavn: UTC-tidsstempel fra feed-filas mtime, og at kopien kan leses tilbake
- at byte-likt innhold ikke gir ny arkivfil
- rydding etter alder (nyeste arkivfil og fremmede filer røres ikke)
- at inngangspunktet alltid returnerer 0 med én logglinje — det kalles fra
  signals_bot_regen.sh og skal aldri kunne felle regenereringen
- --before-regen: kallet rett før signals-all, som fanger en feed skrevet av
  andre enn regen-skriptet før den overskrives, og ellers er stille
- selve kroken i signals_bot_regen.sh, kjørt i en sandkasse med stub-bedrock
- skyggefeeden som lages til slutt i samme skript: den kan verken felle,
  forsinke eller endre den ekte
"""

from __future__ import annotations

import gzip
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# scripts/ er ikke et package — last modulen direkte fra fil-stien.
_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "archive_bot_feed.py"
_spec = importlib.util.spec_from_file_location("archive_bot_feed", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
feed = importlib.util.module_from_spec(_spec)
sys.modules["archive_bot_feed"] = feed
_spec.loader.exec_module(feed)

FEED_WRITTEN = datetime(2026, 12, 22, 15, 40, 49, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 22, 17, 0, 0, tzinfo=timezone.utc)
FEED_V1 = b'[\n  {"instrument": "Coffee", "direction": "sell", "score": 10.07}\n]'
FEED_V2 = b'[\n  {"instrument": "Coffee", "direction": "sell", "score": 9.81}\n]'


def _write_feed(path: Path, content: bytes, written: datetime) -> None:
    """Skriv feed-fila og sett mtime, slik signals-all ville etterlatt den."""
    path.write_bytes(content)
    os.utime(path, (written.timestamp(), written.timestamp()))


def _put_archive(archive_dir: Path, stamp: datetime, content: bytes = FEED_V1) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    path = archive_dir / feed.archive_name(stamp)
    path.write_bytes(gzip.compress(content))
    return path


def _names(archive_dir: Path) -> list[str]:
    return sorted(p.name for p in archive_dir.iterdir())


# ---------------------------------------------------------------------
# Navn
# ---------------------------------------------------------------------


def test_archive_name_utc_timestamp() -> None:
    assert feed.archive_name(FEED_WRITTEN) == "signals_bot_20261222T154049Z.json.gz"


def test_archive_name_local_time_converted_to_utc() -> None:
    oslo_winter = timezone(timedelta(hours=1))
    local = datetime(2026, 12, 22, 16, 40, 49, tzinfo=oslo_winter)
    assert feed.archive_name(local) == "signals_bot_20261222T154049Z.json.gz"


def test_parse_archive_name_own_name_roundtrips() -> None:
    assert feed.parse_archive_name(feed.archive_name(FEED_WRITTEN)) == FEED_WRITTEN


@pytest.mark.parametrize(
    "name",
    [
        "signals_bot.json",
        "signals_bot_latest.json.gz",
        "signals_bot_20261222.json.gz",
        "signals_bot_2026122T154049Z.json.gz",
        "signals_bot_20261322T154049Z.json.gz",
        "signals_bot_20261222T154049Z.json",
        ".signals_bot_abc123.tmp",
        "monitor_2026-12-22.json",
    ],
)
def test_parse_archive_name_foreign_name_returns_none(name: str) -> None:
    assert feed.parse_archive_name(name) is None


def test_archive_feed_first_run_names_copy_after_feed_mtime(tmp_path: Path) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "_meta" / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)

    written = feed.archive_feed(source, archive_dir)

    assert written == archive_dir / "signals_bot_20261222T154049Z.json.gz"
    assert _names(archive_dir) == ["signals_bot_20261222T154049Z.json.gz"]
    assert gzip.decompress(written.read_bytes()) == FEED_V1
    assert source.read_bytes() == FEED_V1  # kilden røres ikke


# ---------------------------------------------------------------------
# Likt innhold hoppes over
# ---------------------------------------------------------------------


def test_archive_feed_identical_content_skips_write(tmp_path: Path) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    feed.archive_feed(source, archive_dir)

    # Samme innhold skrevet på nytt en time senere (ny mtime) er fortsatt likt.
    _write_feed(source, FEED_V1, FEED_WRITTEN + timedelta(hours=1))
    written = feed.archive_feed(source, archive_dir)

    assert written is None
    assert _names(archive_dir) == ["signals_bot_20261222T154049Z.json.gz"]


def test_archive_feed_changed_content_writes_new_file(tmp_path: Path) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    feed.archive_feed(source, archive_dir)

    _write_feed(source, FEED_V2, FEED_WRITTEN + timedelta(hours=1))
    written = feed.archive_feed(source, archive_dir)

    assert written == archive_dir / "signals_bot_20261222T164049Z.json.gz"
    assert _names(archive_dir) == [
        "signals_bot_20261222T154049Z.json.gz",
        "signals_bot_20261222T164049Z.json.gz",
    ]
    assert feed.read_archive(archive_dir / "signals_bot_20261222T154049Z.json.gz") == FEED_V1
    assert feed.read_archive(archive_dir / "signals_bot_20261222T164049Z.json.gz") == FEED_V2


def test_archive_feed_changed_content_same_mtime_gets_later_name(tmp_path: Path) -> None:
    """Nytt innhold med samme (eller eldre) mtime skal ikke overskrive forrige arkivfil."""
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    feed.archive_feed(source, archive_dir)

    _write_feed(source, FEED_V2, FEED_WRITTEN - timedelta(minutes=5))
    written = feed.archive_feed(source, archive_dir)

    assert written == archive_dir / "signals_bot_20261222T154050Z.json.gz"
    assert feed.read_archive(archive_dir / "signals_bot_20261222T154049Z.json.gz") == FEED_V1
    assert feed.read_archive(written) == FEED_V2
    # Neste kjøring uten endring er igjen et hopp — arkivet vokser ikke.
    assert feed.archive_feed(source, archive_dir) is None


def test_archive_feed_corrupt_newest_archive_writes_new_copy(tmp_path: Path) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    broken = _put_archive(archive_dir, FEED_WRITTEN)
    broken.write_bytes(b"ikke gzip")

    written = feed.archive_feed(source, archive_dir)

    assert written == archive_dir / "signals_bot_20261222T154050Z.json.gz"
    assert feed.read_archive(written) == FEED_V1


# ---------------------------------------------------------------------
# Rydding etter alder
# ---------------------------------------------------------------------


def test_prune_archives_removes_only_files_older_than_retention(tmp_path: Path) -> None:
    archive_dir = tmp_path / "feed_archive"
    too_old = _put_archive(archive_dir, NOW - timedelta(days=90, seconds=1))
    on_limit = _put_archive(archive_dir, NOW - timedelta(days=90))
    recent = _put_archive(archive_dir, NOW - timedelta(days=1))
    foreign = archive_dir / "notat.txt"
    foreign.write_text("ikke vår fil")
    tmp_file = archive_dir / ".signals_bot_abc123.tmp"
    tmp_file.write_bytes(b"")

    removed = feed.prune_archives(archive_dir, now=NOW)

    assert feed.RETENTION_DAYS == 90
    assert removed == 1
    assert not too_old.exists()
    assert on_limit.exists()
    assert recent.exists()
    assert foreign.exists()
    assert tmp_file.exists()


def test_prune_archives_only_old_files_keeps_newest(tmp_path: Path) -> None:
    archive_dir = tmp_path / "feed_archive"
    older = _put_archive(archive_dir, NOW - timedelta(days=200))
    newest = _put_archive(archive_dir, NOW - timedelta(days=120))

    removed = feed.prune_archives(archive_dir, now=NOW)

    assert removed == 1
    assert not older.exists()
    assert newest.exists()


def test_prune_archives_custom_retention_days(tmp_path: Path) -> None:
    archive_dir = tmp_path / "feed_archive"
    eight_days = _put_archive(archive_dir, NOW - timedelta(days=8))
    six_days = _put_archive(archive_dir, NOW - timedelta(days=6))
    _put_archive(archive_dir, NOW)

    assert feed.prune_archives(archive_dir, now=NOW, retention_days=7) == 1
    assert not eight_days.exists()
    assert six_days.exists()


def test_prune_archives_nonpositive_retention_raises(tmp_path: Path) -> None:
    archive_dir = tmp_path / "feed_archive"
    kept = _put_archive(archive_dir, NOW - timedelta(days=200))
    _put_archive(archive_dir, NOW)

    with pytest.raises(ValueError):
        feed.prune_archives(archive_dir, now=NOW, retention_days=0)
    assert kept.exists()


def test_prune_archives_missing_directory_removes_nothing(tmp_path: Path) -> None:
    assert feed.prune_archives(tmp_path / "finnes_ikke", now=NOW) == 0


def test_main_unchanged_feed_still_prunes_old_archives(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    real_now = datetime.now(timezone.utc)
    old = _put_archive(archive_dir, real_now - timedelta(days=91), FEED_V2)
    newest = _put_archive(archive_dir, real_now - timedelta(hours=2), FEED_V1)
    _write_feed(source, FEED_V1, real_now - timedelta(hours=2))

    rc = feed.main(["--source", str(source), "--archive-dir", str(archive_dir)])

    assert rc == 0
    assert capsys.readouterr().out.splitlines() == [
        "[archive_bot_feed] uendret feed, ingen ny arkivfil, slettet 1 eldre enn 90 dager"
    ]
    assert not old.exists()
    assert _names(archive_dir) == [newest.name]


# ---------------------------------------------------------------------
# Feil skal aldri felle regenereringen
# ---------------------------------------------------------------------


def test_main_missing_source_returns_zero_with_one_log_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    archive_dir = tmp_path / "feed_archive"

    rc = feed.main(["--source", str(tmp_path / "mangler.json"), "--archive-dir", str(archive_dir)])

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert "FEIL, ingen arkivkopi" in captured.err
    assert not archive_dir.exists()


def test_main_archive_dir_is_a_file_returns_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signals_bot.json"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    blocker = tmp_path / "feed_archive"
    blocker.write_text("en fil der mappa skulle vært")

    rc = feed.main(["--source", str(source), "--archive-dir", str(blocker)])

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert blocker.read_text() == "en fil der mappa skulle vært"


def test_main_failed_rename_returns_zero_and_leaves_no_partial_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    # En mappe med arkivets navn får rename til å feile etter at tmp-fila er skrevet.
    (archive_dir / feed.archive_name(FEED_WRITTEN)).mkdir(parents=True)

    rc = feed.main(["--source", str(source), "--archive-dir", str(archive_dir)])

    assert rc == 0
    assert len(capsys.readouterr().err.splitlines()) == 1
    assert _names(archive_dir) == ["signals_bot_20261222T154049Z.json.gz"]
    assert feed.list_archives(archive_dir) == []


def test_main_failed_pruning_still_archives_with_one_log_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ryddingen kommer etter kopien — feiler den, er arkivfila likevel lagret."""
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    old = _put_archive(archive_dir, FEED_WRITTEN - timedelta(days=400), FEED_V2)

    rc = feed.main(
        ["--source", str(source), "--archive-dir", str(archive_dir), "--retention-days", "0"]
    )

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert "lagret signals_bot_20261222T154049Z.json.gz, men ryddingen feilet" in captured.err
    assert old.exists()
    assert feed.read_archive(archive_dir / "signals_bot_20261222T154049Z.json.gz") == FEED_V1


def test_main_success_archives_and_reports_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)

    first = feed.main(["--source", str(source), "--archive-dir", str(archive_dir)])
    second = feed.main(["--source", str(source), "--archive-dir", str(archive_dir)])

    captured = capsys.readouterr()
    assert (first, second) == (0, 0)
    assert captured.err == ""
    assert captured.out.splitlines() == [
        "[archive_bot_feed] lagret signals_bot_20261222T154049Z.json.gz",
        "[archive_bot_feed] uendret feed, ingen ny arkivfil",
    ]
    assert _names(archive_dir) == ["signals_bot_20261222T154049Z.json.gz"]


# ---------------------------------------------------------------------
# --before-regen: kallet rett før signals-all
#
# En manuell `bedrock signals-all --bot-only` skriver feeden uten å gå via
# regen-skriptet. Kallet før neste regen lagrer en slik versjon før den
# overskrives. Er feeden allerede arkivert, er kallet stille, så det fortsatt
# blir én logglinje per regen.
# ---------------------------------------------------------------------


def test_main_before_regen_unarchived_feed_saved_under_own_timestamp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _put_archive(archive_dir, FEED_WRITTEN, FEED_V1)  # forrige regen
    written_by_other = FEED_WRITTEN + timedelta(minutes=15, seconds=41)
    _write_feed(source, FEED_V2, written_by_other)

    rc = feed.main(["--source", str(source), "--archive-dir", str(archive_dir), "--before-regen"])

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""
    assert captured.out.splitlines() == [
        "[archive_bot_feed] lagret signals_bot_20261222T155630Z.json.gz før regen "
        "(versjon som ikke var arkivert)"
    ]
    assert feed.read_archive(archive_dir / feed.archive_name(written_by_other)) == FEED_V2
    assert feed.read_archive(archive_dir / feed.archive_name(FEED_WRITTEN)) == FEED_V1


def test_main_before_regen_unchanged_feed_is_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    _put_archive(archive_dir, FEED_WRITTEN, FEED_V1)

    rc = feed.main(["--source", str(source), "--archive-dir", str(archive_dir), "--before-regen"])

    captured = capsys.readouterr()
    assert rc == 0
    assert (captured.out, captured.err) == ("", "")
    assert _names(archive_dir) == ["signals_bot_20261222T154049Z.json.gz"]


def test_main_before_regen_missing_source_is_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Aller første regen: feeden finnes ikke før signals-all har skrevet den."""
    archive_dir = tmp_path / "feed_archive"

    rc = feed.main(
        [
            "--source",
            str(tmp_path / "mangler.json"),
            "--archive-dir",
            str(archive_dir),
            "--before-regen",
        ]
    )

    captured = capsys.readouterr()
    assert rc == 0
    assert (captured.out, captured.err) == ("", "")
    assert not archive_dir.exists()


def test_main_before_regen_leaves_pruning_to_the_call_after_regen(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signals_bot.json"
    archive_dir = tmp_path / "feed_archive"
    real_now = datetime.now(timezone.utc)
    old = _put_archive(archive_dir, real_now - timedelta(days=91), FEED_V2)
    newest = _put_archive(archive_dir, real_now - timedelta(hours=2), FEED_V1)
    _write_feed(source, FEED_V1, real_now - timedelta(hours=2))

    rc = feed.main(["--source", str(source), "--archive-dir", str(archive_dir), "--before-regen"])

    captured = capsys.readouterr()
    assert rc == 0
    assert (captured.out, captured.err) == ("", "")
    assert _names(archive_dir) == sorted([old.name, newest.name])


def test_main_before_regen_failure_returns_zero_with_one_log_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signals_bot.json"
    _write_feed(source, FEED_V1, FEED_WRITTEN)
    blocker = tmp_path / "feed_archive"
    blocker.write_text("en fil der mappa skulle vært")

    rc = feed.main(["--source", str(source), "--archive-dir", str(blocker), "--before-regen"])

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert "FEIL før regen, ingen arkivkopi" in captured.err


# ---------------------------------------------------------------------
# Kroken i scripts/signals_bot_regen.sh
#
# Kjører en kopi av det ekte skriptet der REPO, låsene og DIRTY peker inn i
# tmp_path og `bedrock` er en stub. Skyggeskriptet er en tom fil til testen
# legger inn noe annet. Den ekte regenereringen, låsene i /tmp og data/ røres
# aldri.
# ---------------------------------------------------------------------

_REGEN_SCRIPT = _SCRIPT_PATH.with_name("signals_bot_regen.sh")
_STUB_BEDROCK = """#!/usr/bin/env bash
# Stand-in for `bedrock signals-all`: skriver en feed, eller feiler hvis fila `fail` finnes.
# Finnes fila `next_feed`, blir den feeden — med innhold og mtime, som om
# signals-all skrev den da.
repo="$(cd "$(dirname "$0")/../.." && pwd)"
[[ -f "$repo/fail" ]] && exit 1
if [[ -f "$repo/next_feed" ]]; then
    cp -p "$repo/next_feed" "$repo/data/signals_bot.json"
else
    printf '[{"instrument": "Coffee"}]\\n' > "$repo/data/signals_bot.json"
fi
"""
_STUB_HANGING_ARCHIVER = """#!/usr/bin/env bash
[[ "$1" == *archive_bot_feed.py ]] && exec sleep 30
exit 0
"""

requires_shell_tools = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("bash", "flock", "timeout")),
    reason="krever bash, flock og timeout",
)


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def _make_regen_sandbox(
    tmp_path: Path, archive_timeout: str | None = None, shadow_timeout: str | None = None
) -> tuple[Path, Path]:
    """Returnerer (skript, repo) for en sandkasse-kopi av signals_bot_regen.sh."""
    repo = tmp_path / "repo"
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "data").mkdir()
    shutil.copy(_SCRIPT_PATH, repo / "scripts" / "archive_bot_feed.py")
    (repo / "scripts" / "shadow_bot_feed.py").touch()
    _write_executable(repo / ".venv" / "bin" / "bedrock", _STUB_BEDROCK)
    _write_executable(
        repo / ".venv" / "bin" / "python", f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n'
    )

    swaps = {
        "REPO": f'"{repo}"',
        "LOCK": f'"{tmp_path}/regen.lock"',
        "DIRTY": f'"{tmp_path}/regen.dirty"',
        "SHADOW_LOCK": f'"{tmp_path}/shadow.lock"',
        "COALESCE_SECONDS": "0",
    }
    if archive_timeout is not None:
        swaps["ARCHIVE_TIMEOUT_SECONDS"] = archive_timeout
    if shadow_timeout is not None:
        swaps["SHADOW_TIMEOUT_SECONDS"] = shadow_timeout
    text = _REGEN_SCRIPT.read_text()
    for variable, value in swaps.items():
        line = f"{variable}={value}"
        text, count = re.subn(rf"(?m)^{variable}=.*$", lambda _match, line=line: line, text)
        assert count == 1, f"fant ikke nøyaktig én linje {variable}=... i signals_bot_regen.sh"
    # Sikring: kopien skal ikke kunne røre den ekte regenereringen.
    assert "/home/pc/bedrock" not in text
    assert "/tmp/bedrock-" not in text

    script = tmp_path / "regen.sh"
    _write_executable(script, text)
    return script, repo


def _run_regen(script: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(script)], capture_output=True, text=True, timeout=60, check=False)


@requires_shell_tools
def test_regen_hook_successful_run_archives_feed(tmp_path: Path) -> None:
    script, repo = _make_regen_sandbox(tmp_path)

    result = _run_regen(script)

    archives = feed.list_archives(repo / "data" / "_meta" / "feed_archive")
    assert result.returncode == 0, result.stderr
    assert len(archives) == 1
    assert feed.read_archive(archives[0][1]) == (repo / "data" / "signals_bot.json").read_bytes()
    assert result.stdout.splitlines() == [f"[archive_bot_feed] lagret {archives[0][1].name}"]


@requires_shell_tools
def test_regen_hook_unchanged_feed_second_run_logs_one_line(tmp_path: Path) -> None:
    """Kallet før signals-all er stille når feeden allerede er arkivert."""
    script, repo = _make_regen_sandbox(tmp_path)

    first = _run_regen(script)
    second = _run_regen(script)  # stubben skriver samme innhold på nytt

    archives = feed.list_archives(repo / "data" / "_meta" / "feed_archive")
    assert (first.returncode, second.returncode) == (0, 0)
    assert len(archives) == 1
    assert first.stdout.splitlines() == [f"[archive_bot_feed] lagret {archives[0][1].name}"]
    assert second.stdout.splitlines() == ["[archive_bot_feed] uendret feed, ingen ny arkivfil"]
    assert (first.stderr, second.stderr) == ("", "")


@requires_shell_tools
def test_regen_hook_feed_written_by_other_writer_archived_before_overwrite(tmp_path: Path) -> None:
    """Regen, direkte skriving, regen: alle tre versjonene skal ligge i arkivet.

    En manuell `bedrock signals-all --bot-only` skriver feeden uten å gå via
    regen-skriptet. Den versjonen handler boten på til neste regen, og den
    skal ikke overskrives uten spor.
    """
    script, repo = _make_regen_sandbox(tmp_path)
    live_feed = repo / "data" / "signals_bot.json"
    archive_dir = repo / "data" / "_meta" / "feed_archive"
    # Nær nåtid, så ryddingen (90 dager) aldri tar filene.
    regen_1 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=3)
    other_writer = regen_1 + timedelta(minutes=15, seconds=41)
    regen_2 = regen_1 + timedelta(minutes=24, seconds=46)
    feed_other = b'[\n  {"instrument": "Coffee", "direction": "buy", "score": 7.5}\n]'

    _write_feed(repo / "next_feed", FEED_V1, regen_1)
    first = _run_regen(script)
    _write_feed(live_feed, feed_other, other_writer)  # utenom regen-skriptet
    _write_feed(repo / "next_feed", FEED_V2, regen_2)
    second = _run_regen(script)

    archived = [(path.name, feed.read_archive(path)) for _, path in feed.list_archives(archive_dir)]
    assert (first.returncode, second.returncode) == (0, 0)
    assert archived == [
        (feed.archive_name(regen_1), FEED_V1),
        (feed.archive_name(other_writer), feed_other),
        (feed.archive_name(regen_2), FEED_V2),
    ]
    assert first.stdout.splitlines() == [f"[archive_bot_feed] lagret {feed.archive_name(regen_1)}"]
    assert second.stdout.splitlines() == [
        f"[archive_bot_feed] lagret {feed.archive_name(other_writer)} før regen "
        "(versjon som ikke var arkivert)",
        f"[archive_bot_feed] lagret {feed.archive_name(regen_2)}",
    ]


@requires_shell_tools
def test_regen_hook_feed_from_other_writer_archived_even_when_signals_all_fails(
    tmp_path: Path,
) -> None:
    script, repo = _make_regen_sandbox(tmp_path)
    live_feed = repo / "data" / "signals_bot.json"
    written = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    _write_feed(live_feed, FEED_V1, written)
    (repo / "fail").touch()

    result = _run_regen(script)

    archives = feed.list_archives(repo / "data" / "_meta" / "feed_archive")
    assert result.returncode != 0  # signals-all feilet, som før
    assert [path.name for _, path in archives] == [feed.archive_name(written)]
    assert live_feed.read_bytes() == FEED_V1


@requires_shell_tools
def test_regen_hook_missing_archive_script_swallowed_with_one_log_line_per_call(
    tmp_path: Path,
) -> None:
    script, repo = _make_regen_sandbox(tmp_path)
    (repo / "scripts" / "archive_bot_feed.py").unlink()

    result = _run_regen(script)

    lines = (result.stdout + result.stderr).splitlines()
    assert result.returncode == 0
    assert len(lines) == 2  # ett kall før og ett etter signals-all
    assert "arkivering av feeden før regen feilet" in lines[0]
    assert "arkivering av feeden feilet" in lines[1]
    assert (repo / "data" / "signals_bot.json").exists()  # selve regenereringen gikk bra


@requires_shell_tools
def test_regen_hook_hanging_archiver_cut_off_by_timeout(tmp_path: Path) -> None:
    script, repo = _make_regen_sandbox(tmp_path, archive_timeout="0.3")
    _write_executable(repo / ".venv" / "bin" / "python", _STUB_HANGING_ARCHIVER)

    started = time.monotonic()
    result = _run_regen(script)
    elapsed = time.monotonic() - started

    lines = (result.stdout + result.stderr).splitlines()
    assert result.returncode == 0
    assert len(lines) == 2  # ett kall før og ett etter signals-all
    assert all("exit 124" in line for line in lines)
    assert (repo / "data" / "signals_bot.json").exists()  # regenereringen ble ikke stoppet
    assert elapsed < 10  # langt under stubbens 30 s


@requires_shell_tools
def test_regen_hook_failed_signals_all_still_fails_without_archiving(tmp_path: Path) -> None:
    """Kroken endrer ikke eksisterende oppførsel: feiler signals-all, feiler skriptet."""
    script, repo = _make_regen_sandbox(tmp_path)
    (repo / "fail").touch()

    result = _run_regen(script)

    assert result.returncode != 0
    assert not (repo / "data" / "_meta").exists()


# ---------------------------------------------------------------------
# Skyggefeeden til slutt i signals_bot_regen.sh
# ---------------------------------------------------------------------


def _write_shadow_script(repo: Path, body: str) -> None:
    (repo / "scripts" / "shadow_bot_feed.py").write_text(body)


@requires_shell_tools
def test_shadow_runs_after_the_real_feed_is_archived(tmp_path: Path) -> None:
    script, repo = _make_regen_sandbox(tmp_path)
    _write_shadow_script(
        repo,
        f"""
import pathlib
data = pathlib.Path({str(repo / "data")!r})
print("støy fra motoren")
print("skygge:", (data / "signals_bot.json").exists(), len(list((data / "_meta" / "feed_archive").iterdir())))
""",
    )

    result = _run_regen(script)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[1:] == ["skygge: True 1"]  # bare siste linje


@requires_shell_tools
def test_shadow_does_not_hold_the_lock_of_the_real_feed(tmp_path: Path) -> None:
    """En ny regen skal kunne lage den ekte feeden mens skyggen regner."""
    script, repo = _make_regen_sandbox(tmp_path)
    started, finish = tmp_path / "skygge_i_gang", tmp_path / "skygge_ferdig"
    _write_shadow_script(
        repo,
        f"""
import pathlib, time
pathlib.Path({str(started)!r}).touch()
for _ in range(400):
    if pathlib.Path({str(finish)!r}).exists():
        break
    time.sleep(0.05)
""",
    )

    first = subprocess.Popen([str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(400):
            if started.exists():
                break
            time.sleep(0.05)
        assert started.exists()
        _write_feed(repo / "next_feed", FEED_V2, FEED_WRITTEN)
        second = _run_regen(script)
        assert first.poll() is None  # skyggen regner fortsatt
    finally:
        finish.touch()
        first.wait(timeout=30)

    assert second.returncode == 0, second.stderr
    assert (repo / "data" / "signals_bot.json").read_bytes() == FEED_V2


@requires_shell_tools
@pytest.mark.parametrize(
    ("body", "timeout", "expected"),
    [
        ("raise RuntimeError('ingen kurs')", None, "(exit 1, ignorert): RuntimeError: ingen kurs"),
        ("import time; time.sleep(30)", "0.5", "(exit 124, ignorert):"),
    ],
    ids=["feiler", "henger"],
)
def test_shadow_failure_is_one_line_and_does_not_fail_the_regen(
    tmp_path: Path, body: str, timeout: str | None, expected: str
) -> None:
    script, repo = _make_regen_sandbox(tmp_path, shadow_timeout=timeout)
    _write_shadow_script(repo, body)

    started = time.monotonic()
    result = _run_regen(script)

    assert result.returncode == 0
    assert (repo / "data" / "signals_bot.json").exists()
    lines = result.stdout.splitlines()
    assert len(lines) == 2  # arkivlinja og denne
    assert lines[1].startswith("[signals_bot_regen] skyggefeeden feilet")
    assert expected in lines[1]
    assert time.monotonic() - started < 15


@requires_shell_tools
def test_regen_does_not_fail_when_the_shadow_lock_cannot_be_opened(tmp_path: Path) -> None:
    script, repo = _make_regen_sandbox(tmp_path)
    (tmp_path / "shadow.lock").mkdir()  # kan ikke åpnes for skriving
    _write_shadow_script(repo, "print('skygge')")

    result = _run_regen(script)

    assert result.returncode == 0
    assert (repo / "data" / "signals_bot.json").exists()
    assert "skygge" not in result.stdout.split()


@requires_shell_tools
def test_shadow_yields_to_everything_else(tmp_path: Path) -> None:
    """Motoren og Yahoo-hentingen skal ikke ta prosessortid fra boten."""
    script, repo = _make_regen_sandbox(tmp_path)
    _write_shadow_script(repo, "import os; print('nice', os.nice(0))")

    assert _run_regen(script).stdout.splitlines()[-1] == f"nice {min(os.nice(0) + 10, 19)}"


@requires_shell_tools
def test_no_shadow_when_the_real_feed_failed(tmp_path: Path) -> None:
    script, repo = _make_regen_sandbox(tmp_path)
    (repo / "fail").touch()
    marker = tmp_path / "skygge_kjørte"
    _write_shadow_script(repo, f"import pathlib; pathlib.Path({str(marker)!r}).touch()")

    assert _run_regen(script).returncode != 0
    assert not marker.exists()
