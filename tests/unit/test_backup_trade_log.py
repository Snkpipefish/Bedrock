"""Tester for scripts/backup_trade_log.py.

Dekker:
- validering av kilden (gyldig JSON med entries-liste) og exit-kode
- atomisk skriving: midlertidig fil + rename, eldre kopi urørt når noe feiler
- regelen for ny kopi samme dag (byttes bare ut med minst like mange entries)
- krympet logg: færre entries enn nyeste gyldige kopi gir advarsel og
  skrivebordsvarsel, også når krympingen skjedde siden i går
- rydding til de 30 nyeste, og at siste gyldige kopi og siste fulle kopi
  før en krymping aldri slettes
- at ugyldig kilde lar eldre kopier være i fred
- diskplass-vakten (ledig plass leses via en injisert funksjon)
- valg av målmappe (--dest, BEDROCK_BACKUP_DIR, standard) og vern mot repoet
"""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import stat
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

# scripts/ er ikke et package — last modulen direkte fra fil-stien.
_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "backup_trade_log.py"
_spec = importlib.util.spec_from_file_location("backup_trade_log", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
backup = importlib.util.module_from_spec(_spec)
sys.modules["backup_trade_log"] = backup
_spec.loader.exec_module(backup)

TODAY = date(2026, 12, 22)
REAL_DEFAULT_DEST = backup.DEFAULT_DEST
PLENTY_GB = 100.0


class _FixedDate(date):
    """date der today() alltid er TODAY, så main() gir forutsigbare filnavn."""

    @classmethod
    def today(cls) -> _FixedDate:
        return cls(TODAY.year, TODAY.month, TODAY.day)


@pytest.fixture(autouse=True)
def _isolate_from_real_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ingen test skal lese den ekte loggen, skrive til ~/bedrock-backup eller varsle."""
    monkeypatch.setattr(backup, "REPO_ROOT", tmp_path / "repo")
    monkeypatch.setattr(backup, "DEFAULT_SOURCE", tmp_path / "ingen_kilde.json")
    monkeypatch.setattr(backup, "DEFAULT_DEST", tmp_path / "standard-dest")
    monkeypatch.setattr(backup, "NOTIFY_SEND", str(tmp_path / "ingen-notify-send"))
    monkeypatch.setattr(backup, "date", _FixedDate)
    monkeypatch.delenv(backup.DEST_ENV_VAR, raising=False)


def _log_bytes(n_entries: int, marker: str = "") -> bytes:
    """En handelslogg med samme form som den ekte (entries + last_updated)."""
    entries = [
        {
            "timestamp": f"2026-12-{i % 28 + 1:02d} 04:05 timezone.utc",
            "result": "win",
            "signal": {"instrument": "Gold", "position_id": 1000 + i},
        }
        for i in range(n_entries)
    ]
    payload = {"entries": entries, "last_updated": f"2026-12-22 04:05 timezone.utc{marker}"}
    return json.dumps(payload, indent=2).encode()


def _write_log(path: Path, n_entries: int, marker: str = "") -> bytes:
    raw = _log_bytes(n_entries, marker)
    path.write_bytes(raw)
    return raw


def _put_copy(dest: Path, day: date, raw: bytes) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / backup.backup_name(day)
    path.write_bytes(raw)
    return path


def _snapshot(dest: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(dest.iterdir())}


def _run_main(args: list[str], free_gb: float = PLENTY_GB) -> tuple[int, list[tuple[str, str]]]:
    """Kjør main med falsk diskleser og falsk varsler. Returnerer (exit-kode, varsler)."""
    sent: list[tuple[str, str]] = []
    rc = backup.main(
        args,
        free_bytes_reader=lambda _path: int(free_gb * backup.BYTES_PER_GB),
        notifier=lambda title, body: sent.append((title, body)),
    )
    return rc, sent


# ---------------------------------------------------------------------
# Validering av kilden
# ---------------------------------------------------------------------


def test_count_entries_valid_log_returns_count() -> None:
    assert backup.count_entries(_log_bytes(7)) == 7
    assert backup.count_entries(b'{"entries": []}') == 0


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b'{"entries": [{"result": "win"}',
        b"[]",
        b'{"last_updated": "2026-12-22 04:05 timezone.utc"}',
        b'{"entries": {"0": {}}}',
        b'{"entries": null}',
        b"\xff\xfe\x00 ikke tekst",
    ],
    ids=["tom", "avkuttet", "liste", "uten-entries", "entries-objekt", "entries-null", "binær"],
)
def test_count_entries_invalid_log_raises(raw: bytes) -> None:
    with pytest.raises(backup.InvalidLogError):
        backup.count_entries(raw)


def test_main_valid_source_copies_bytes_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    raw = _write_log(source, 12)

    rc, sent = _run_main(["--source", str(source), "--dest", str(dest)])

    assert rc == 0
    assert sent == []
    assert _snapshot(dest) == {"signal_log_2026-12-22.json": raw}
    assert "kopierte 12 entries" in capsys.readouterr().out
    assert source.read_bytes() == raw  # kilden røres ikke


def test_main_invalid_source_exits_nonzero_with_clear_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signal_log.json"
    source.write_bytes(b'{"entries": [{"result": "win"}')  # avkuttet midt i skriving
    dest = tmp_path / "backup"

    rc, _ = _run_main(["--source", str(source), "--dest", str(dest)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "FEIL" in err
    assert str(source) in err
    assert "ikke gyldig JSON" in err
    assert not dest.exists()


def test_main_missing_source_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = tmp_path / "backup"

    rc, _ = _run_main(["--source", str(tmp_path / "mangler.json"), "--dest", str(dest)])

    assert rc == 1
    assert "kan ikke leses" in capsys.readouterr().err
    assert not dest.exists()


def test_backup_name_one_file_per_day() -> None:
    assert backup.backup_name(TODAY) == "signal_log_2026-12-22.json"
    assert backup.parse_backup_name("signal_log_2026-12-22.json") == TODAY


# ---------------------------------------------------------------------
# Atomisk skriving
# ---------------------------------------------------------------------


def test_write_atomic_complete_temp_file_renamed_into_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "signal_log_2026-12-22.json"
    data = _log_bytes(5)
    seen: list[tuple[Path, Path, bytes]] = []
    real_replace = os.replace

    def spy(src: str, dst: Path) -> None:
        seen.append((Path(src), Path(dst), Path(src).read_bytes()))
        real_replace(src, dst)

    monkeypatch.setattr(backup.os, "replace", spy)
    backup.write_atomic(target, data)

    assert len(seen) == 1
    tmp_file, renamed_to, content_at_rename = seen[0]
    assert renamed_to == target
    assert tmp_file.parent == target.parent  # samme filsystem → rename er atomisk
    assert tmp_file.name != target.name
    assert content_at_rename == data  # hele innholdet er skrevet før rename
    assert target.read_bytes() == data
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


def test_backup_copy_and_directory_are_private(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 3)

    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert stat.S_IMODE(result.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(dest.stat().st_mode) == 0o700


def test_main_failed_write_keeps_existing_copy_and_removes_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 9)
    old_raw = _log_bytes(4, marker=" gammel")
    existing = _put_copy(dest, TODAY, old_raw)

    def disk_full(src: str, dst: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(backup.os, "replace", disk_full)
    rc, _ = _run_main(["--source", str(source), "--dest", str(dest)])

    assert rc == 1
    assert "FEIL" in capsys.readouterr().err
    assert _snapshot(dest) == {existing.name: old_raw}  # gammel kopi hel, ingen tmp-fil igjen


# ---------------------------------------------------------------------
# Ny kopi samme dag
# ---------------------------------------------------------------------


def test_backup_same_day_more_entries_replaces_copy(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 10)
    backup.backup_trade_log(source, dest, today=TODAY)

    newer = _write_log(source, 11)
    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.written is True
    assert (result.source_entries, result.existing_entries) == (11, 10)
    assert result.path.read_bytes() == newer
    assert [p.name for p in backup.list_backups(dest)] == ["signal_log_2026-12-22.json"]


def test_backup_same_day_equal_entries_replaces_copy(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 10)
    backup.backup_trade_log(source, dest, today=TODAY)

    updated = _write_log(source, 10, marker=" oppdatert")
    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.written is True
    assert result.path.read_bytes() == updated


def test_backup_same_day_fewer_entries_keeps_copy(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    morning = _write_log(source, 10)
    backup.backup_trade_log(source, dest, today=TODAY)

    _write_log(source, 9)
    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.written is False
    assert (result.source_entries, result.existing_entries) == (9, 10)
    assert result.path.read_bytes() == morning


def test_backup_same_day_corrupt_copy_is_replaced(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    raw = _write_log(source, 2)
    _put_copy(dest, TODAY, b'{"entries": [')

    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.written is True
    assert result.existing_entries is None
    assert result.path.read_bytes() == raw


def test_backup_next_day_fewer_entries_gets_own_copy(tmp_path: Path) -> None:
    """Regelen gjelder bare samme dag — en ny dag får alltid sin egen kopi."""
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    yesterday_raw = _write_log(source, 10)
    backup.backup_trade_log(source, dest, today=TODAY - timedelta(days=1))

    today_raw = _write_log(source, 8)
    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.written is True
    assert _snapshot(dest) == {
        "signal_log_2026-12-21.json": yesterday_raw,
        "signal_log_2026-12-22.json": today_raw,
    }


# ---------------------------------------------------------------------
# Krympet logg
#
# Boten legger bare til entries. Mangler fila når en trade åpnes, starter
# den en ny logg med {"entries": []} — gyldig JSON, men handlene er borte.
# Færre entries enn nyeste gyldige kopi skal derfor varsles, uansett om
# kopien er fra i dag eller fra en tidligere dag.
# ---------------------------------------------------------------------


def test_backup_fewer_entries_than_yesterdays_copy_is_reported_as_shrunk(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    yesterdays_copy = _put_copy(dest, TODAY - timedelta(days=1), _log_bytes(400))
    _write_log(source, 1)

    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.shrunk is True
    assert (result.previous, result.previous_entries) == (yesterdays_copy, 400)
    assert result.existing_entries is None  # ingen kopi i dag fra før
    assert result.written is True


@pytest.mark.parametrize(
    ("copy_entries", "source_entries"), [(10, 11), (10, 10), (0, 0)], ids=["vekst", "likt", "tom"]
)
def test_backup_at_least_as_many_entries_as_newest_copy_is_not_shrunk(
    tmp_path: Path, copy_entries: int, source_entries: int
) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    yesterdays_copy = _put_copy(dest, TODAY - timedelta(days=1), _log_bytes(copy_entries))
    _write_log(source, source_entries)

    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.shrunk is False
    assert (result.previous, result.previous_entries) == (yesterdays_copy, copy_entries)


def test_backup_first_run_without_copies_is_not_shrunk(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    _write_log(source, 3)

    result = backup.backup_trade_log(source, tmp_path / "backup", today=TODAY)

    assert result.shrunk is False
    assert (result.previous, result.previous_entries) == (None, None)


def test_backup_shrunk_compares_with_newest_valid_copy_when_newest_is_corrupt(
    tmp_path: Path,
) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    last_valid = _put_copy(dest, TODAY - timedelta(days=2), _log_bytes(50))
    _put_copy(dest, TODAY - timedelta(days=1), b'{"entries": [')
    _write_log(source, 3)

    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.shrunk is True
    assert (result.previous, result.previous_entries) == (last_valid, 50)


def test_backup_same_day_kept_copy_is_shrunk_even_when_a_later_dated_copy_is_smaller(
    tmp_path: Path,
) -> None:
    """En beholdt dagskopi skal alltid gi krympe-varsel, også etter feil klokke."""
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    todays_copy = _put_copy(dest, TODAY, _log_bytes(10))
    _put_copy(dest, TODAY + timedelta(days=1), _log_bytes(3))  # datert fram i tid
    _write_log(source, 5)

    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.written is False
    assert result.shrunk is True
    assert (result.previous, result.previous_entries) == (todays_copy, 10)


def test_main_shrunk_since_yesterday_warns_notifies_and_keeps_yesterdays_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    full_raw = _log_bytes(400)
    full_copy = _put_copy(dest, TODAY - timedelta(days=1), full_raw)
    shrunk_raw = _write_log(source, 1)

    rc, sent = _run_main(["--source", str(source), "--dest", str(dest)])

    captured = capsys.readouterr()
    assert rc == 0
    assert _snapshot(dest) == {
        "signal_log_2026-12-21.json": full_raw,  # gårsdagens fulle kopi står urørt
        "signal_log_2026-12-22.json": shrunk_raw,  # en ny dag får fortsatt sin egen kopi
    }
    assert "ADVARSEL, handelsloggen har krympet" in captured.err
    assert "har 1 entries, nyeste kopi har 400" in captured.err
    assert f"Siste fulle kopi: {full_copy}" in captured.err
    assert len(sent) == 1
    title, body = sent[0]
    assert title == "Bedrock: handelsloggen har krympet"
    assert str(source) in body
    assert "har 1 entries, nyeste kopi har 400" in body
    assert f"Siste fulle kopi: {full_copy}" in body


def test_main_shrunk_same_day_warns_notifies_and_keeps_todays_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 9)
    kept_raw = _log_bytes(10)
    kept_copy = _put_copy(dest, TODAY, kept_raw)

    rc, sent = _run_main(["--source", str(source), "--dest", str(dest)])

    captured = capsys.readouterr()
    assert rc == 0
    assert _snapshot(dest) == {"signal_log_2026-12-22.json": kept_raw}
    assert "ADVARSEL, handelsloggen har krympet" in captured.err
    assert "har 9 entries, nyeste kopi har 10" in captured.err
    assert "beholder dagens kopi" in captured.out
    assert "kopierte" not in captured.out
    assert len(sent) == 1
    assert f"Siste fulle kopi: {kept_copy}" in sent[0][1]


@pytest.mark.parametrize(
    ("copy_entries", "source_entries"), [(10, 11), (10, 10)], ids=["vekst", "likt"]
)
def test_main_log_not_shrunk_does_not_warn_or_notify(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], copy_entries: int, source_entries: int
) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _put_copy(dest, TODAY - timedelta(days=1), _log_bytes(copy_entries))
    _write_log(source, source_entries)

    rc, sent = _run_main(["--source", str(source), "--dest", str(dest)])

    captured = capsys.readouterr()
    assert rc == 0
    assert sent == []
    assert captured.err == ""
    assert f"kopierte {source_entries} entries" in captured.out


def test_main_shrunk_log_copy_named_in_warning_survives_keep_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Kopien advarselen peker på skal ikke ryddes bort i samme kjøring."""
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    full_raw = _log_bytes(400)
    full_copy = _put_copy(dest, TODAY - timedelta(days=1), full_raw)
    _write_log(source, 1)

    rc, sent = _run_main(["--source", str(source), "--dest", str(dest), "--keep", "1"])

    assert rc == 0
    assert len(sent) == 1
    assert f"Siste fulle kopi: {full_copy}" in capsys.readouterr().err
    assert full_copy.read_bytes() == full_raw


def test_backup_shrunk_log_last_full_copy_survives_later_pruning(tmp_path: Path) -> None:
    """Uten vern ville siste fulle kopi blitt ryddet bort 30 netter etter krympingen."""
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    start = TODAY - timedelta(days=40)
    full_raw = _write_log(source, 400)
    backup.backup_trade_log(source, dest, today=start)

    for night in range(1, 41):  # loggen ble borte, og boten startet en ny
        _write_log(source, night)
        result = backup.backup_trade_log(source, dest, today=start + timedelta(days=night))
        assert result.shrunk is (night == 1)  # varsles én gang, natta etter krympingen

    copies = backup.list_backups(dest)
    assert len(copies) == 31  # de 30 nyeste + siste fulle kopi
    assert copies[0].name == backup.backup_name(start)
    assert copies[0].read_bytes() == full_raw
    assert copies[1].name == backup.backup_name(TODAY - timedelta(days=29))


# ---------------------------------------------------------------------
# Rydding: de 30 nyeste beholdes
# ---------------------------------------------------------------------


def test_backup_more_than_30_copies_prunes_oldest(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 40)
    for age in range(1, 35):  # 34 eldre kopier
        _put_copy(dest, TODAY - timedelta(days=age), _log_bytes(40 - age))

    result = backup.backup_trade_log(source, dest, today=TODAY)

    names = [p.name for p in backup.list_backups(dest)]
    assert backup.KEEP_COPIES == 30
    assert len(names) == 30
    assert names[-1] == "signal_log_2026-12-22.json"
    assert names[0] == backup.backup_name(TODAY - timedelta(days=29))
    assert sorted(p.name for p in result.removed) == [
        backup.backup_name(TODAY - timedelta(days=age)) for age in range(34, 29, -1)
    ]


def test_backup_exactly_30_copies_prunes_nothing(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 5)
    for age in range(1, 30):  # 29 eldre + dagens = 30
        _put_copy(dest, TODAY - timedelta(days=age), _log_bytes(5))

    result = backup.backup_trade_log(source, dest, today=TODAY)

    assert result.removed == ()
    assert len(backup.list_backups(dest)) == 30


def test_prune_backups_foreign_files_untouched(tmp_path: Path) -> None:
    dest = tmp_path / "backup"
    for age in range(4):
        _put_copy(dest, TODAY - timedelta(days=age), _log_bytes(1))
    foreign = [
        "signal_log.json",
        "signal_log.json.bak-20261109T163939",
        "signal_log_20261222.json",
        "signal_log_2026-13-01.json",
        "signal_log_2026-12-22.json.gz",
        ".signal_log_abc123.tmp",
        "notat.txt",
    ]
    for name in foreign:
        (dest / name).write_bytes(b"fremmed fil")

    removed = backup.prune_backups(dest, keep=2)

    assert [p.name for p in removed] == ["signal_log_2026-12-19.json", "signal_log_2026-12-20.json"]
    assert [p.name for p in backup.list_backups(dest)] == [
        "signal_log_2026-12-21.json",
        "signal_log_2026-12-22.json",
    ]
    for name in foreign:
        assert (dest / name).read_bytes() == b"fremmed fil"


def test_prune_backups_newest_copies_invalid_keeps_last_valid(tmp_path: Path) -> None:
    """Er alle de nyeste ødelagt, skal den nyeste gyldige overleve ryddingen."""
    dest = tmp_path / "backup"
    for age in range(30):  # de 30 nyeste er ødelagt
        _put_copy(dest, TODAY - timedelta(days=age), b'{"entries": [')
    broken_old = _put_copy(dest, TODAY - timedelta(days=30), b"")
    last_valid = _put_copy(dest, TODAY - timedelta(days=31), _log_bytes(6))
    older_valid = _put_copy(dest, TODAY - timedelta(days=32), _log_bytes(5))

    removed = backup.prune_backups(dest, keep=30)

    assert last_valid.exists()
    assert not broken_old.exists()
    assert not older_valid.exists()
    assert sorted(removed) == sorted([broken_old, older_valid])
    assert len(backup.list_backups(dest)) == 31


def test_prune_backups_last_full_copy_before_shrink_is_kept(tmp_path: Path) -> None:
    """En kopi med flere entries enn alle nyere kopier slettes aldri."""
    dest = tmp_path / "backup"
    older_full = _put_copy(dest, TODAY - timedelta(days=32), _log_bytes(399))
    last_full = _put_copy(dest, TODAY - timedelta(days=31), _log_bytes(400))
    first_shrunk = _put_copy(dest, TODAY - timedelta(days=30), _log_bytes(1))
    for age in range(30):  # de 30 nyeste: loggen etter krympingen
        _put_copy(dest, TODAY - timedelta(days=age), _log_bytes(31 - age))

    removed = backup.prune_backups(dest, keep=30)

    assert sorted(removed) == sorted([older_full, first_shrunk])
    assert last_full.exists()
    assert len(backup.list_backups(dest)) == 31


def test_prune_backups_old_full_copy_removed_once_log_has_outgrown_it(tmp_path: Path) -> None:
    dest = tmp_path / "backup"
    old_full = _put_copy(dest, TODAY - timedelta(days=31), _log_bytes(40))
    for age in range(30):  # nyeste kopi har igjen 40 entries
        _put_copy(dest, TODAY - timedelta(days=age), _log_bytes(40 - age))

    removed = backup.prune_backups(dest, keep=30)

    assert removed == (old_full,)
    assert len(backup.list_backups(dest)) == 30


def test_prune_backups_keep_below_one_raises(tmp_path: Path) -> None:
    dest = tmp_path / "backup"
    only = _put_copy(dest, TODAY, _log_bytes(1))

    with pytest.raises(ValueError):
        backup.prune_backups(dest, keep=0)
    assert only.exists()


def test_main_keep_option_overrides_number_of_copies(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 3)
    for age in range(1, 6):
        _put_copy(dest, TODAY - timedelta(days=age), _log_bytes(3))

    rc, _ = _run_main(["--source", str(source), "--dest", str(dest), "--keep", "2"])

    assert rc == 0
    assert [p.name for p in backup.list_backups(dest)] == [
        "signal_log_2026-12-21.json",
        "signal_log_2026-12-22.json",
    ]


def test_main_keep_zero_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    _write_log(source, 3)

    with pytest.raises(SystemExit) as excinfo:
        _run_main(["--source", str(source), "--dest", str(tmp_path / "backup"), "--keep", "0"])
    assert excinfo.value.code == 2
    assert not (tmp_path / "backup").exists()


# ---------------------------------------------------------------------
# Ugyldig kilde lar eldre kopier være i fred
# ---------------------------------------------------------------------


@pytest.mark.parametrize("bad_source", [b"", b'{"entries": [', b"[]", None], ids=str)
def test_main_invalid_source_leaves_old_copies_alone(
    tmp_path: Path, bad_source: bytes | None
) -> None:
    source = tmp_path / "signal_log.json"
    if bad_source is not None:  # None = kilden mangler helt
        source.write_bytes(bad_source)
    dest = tmp_path / "backup"
    for age in range(36):  # flere enn 30, og dagens kopi finnes
        _put_copy(dest, TODAY - timedelta(days=age), _log_bytes(50 - age))
    before = _snapshot(dest)

    rc, _ = _run_main(["--source", str(source), "--dest", str(dest)])

    assert rc == 1
    assert len(before) == 36
    assert _snapshot(dest) == before


# ---------------------------------------------------------------------
# Diskplass-vakt
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("free_gb", "expect_ok"),
    [(100.0, True), (5.01, True), (5.0, True), (4.99, False), (0.0, False)],
)
def test_check_disk_space_default_threshold_is_5_gb(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], free_gb: float, expect_ok: bool
) -> None:
    asked: list[Path] = []
    sent: list[tuple[str, str]] = []

    def reader(path: Path) -> int:
        asked.append(path)
        return int(free_gb * backup.BYTES_PER_GB)

    ok = backup.check_disk_space(
        tmp_path, free_bytes_reader=reader, notifier=lambda t, b: sent.append((t, b))
    )

    err = capsys.readouterr().err
    assert backup.MIN_FREE_GB == 5.0
    assert ok is expect_ok
    assert asked == [tmp_path]
    assert len(sent) == (0 if expect_ok else 1)
    assert ("ADVARSEL" in err) is (not expect_ok)


def test_check_disk_space_low_disk_message_names_numbers(tmp_path: Path) -> None:
    sent: list[tuple[str, str]] = []

    backup.check_disk_space(
        tmp_path,
        free_bytes_reader=lambda _path: int(3.2 * backup.BYTES_PER_GB),
        notifier=lambda t, b: sent.append((t, b)),
    )

    title, body = sent[0]
    assert title == "Bedrock: lite diskplass"
    assert "3.20 GB ledig" in body
    assert "grense 5 GB" in body


def test_main_low_disk_notifies_and_still_copies(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    raw = _write_log(source, 4)

    rc, sent = _run_main(["--source", str(source), "--dest", str(dest)], free_gb=1.5)

    assert rc == 0
    assert len(sent) == 1
    assert backup.list_backups(dest)[0].read_bytes() == raw


def test_main_low_disk_notifies_even_when_source_invalid(tmp_path: Path) -> None:
    source = tmp_path / "signal_log.json"
    source.write_bytes(b"")

    rc, sent = _run_main(["--source", str(source), "--dest", str(tmp_path / "b")], free_gb=0.2)

    assert rc == 1
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("free_gb", "min_free_gb", "expect_notified"),
    [(8.0, "10", True), (3.0, "2", False), (3.0, "3", False), (2.99, "3", True)],
)
def test_main_min_free_gb_option_overrides_threshold(
    tmp_path: Path, free_gb: float, min_free_gb: str, expect_notified: bool
) -> None:
    source = tmp_path / "signal_log.json"
    _write_log(source, 1)
    args = ["--source", str(source), "--dest", str(tmp_path / "b"), "--min-free-gb", min_free_gb]

    rc, sent = _run_main(args, free_gb=free_gb)

    assert rc == 0
    assert (len(sent) == 1) is expect_notified


def test_main_unreadable_disk_usage_still_copies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signal_log.json"
    dest = tmp_path / "backup"
    _write_log(source, 2)

    def broken_reader(path: Path) -> int:
        raise OSError(errno.EIO, "Input/output error")

    rc = backup.main(
        ["--source", str(source), "--dest", str(dest)],
        free_bytes_reader=broken_reader,
        notifier=lambda _t, _b: None,
    )

    assert rc == 0
    assert "fikk ikke lest ledig diskplass" in capsys.readouterr().err
    assert len(backup.list_backups(dest)) == 1


def test_send_desktop_notification_missing_notify_send_does_not_raise(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # NOTIFY_SEND peker på en fil som ikke finnes (autouse-fixturen).
    backup.send_desktop_notification("Bedrock: lite diskplass", "test")

    assert "fikk ikke sendt skrivebordsvarsel" in capsys.readouterr().err


def test_free_bytes_real_filesystem_returns_positive_int(tmp_path: Path) -> None:
    assert backup.free_bytes(tmp_path) > 0


# ---------------------------------------------------------------------
# Målmappe
# ---------------------------------------------------------------------


def test_resolve_dest_default_is_bedrock_backup_in_home() -> None:
    assert Path.home() / "bedrock-backup" == REAL_DEFAULT_DEST
    assert backup.resolve_dest(None, {}) == backup.DEFAULT_DEST
    assert backup.resolve_dest(None, {backup.DEST_ENV_VAR: "  "}) == backup.DEFAULT_DEST


def test_resolve_dest_env_variable_overrides_default(tmp_path: Path) -> None:
    assert backup.DEST_ENV_VAR == "BEDROCK_BACKUP_DIR"
    assert backup.resolve_dest(None, {"BEDROCK_BACKUP_DIR": str(tmp_path / "env")}) == (
        tmp_path / "env"
    )


def test_resolve_dest_cli_wins_over_env_variable(tmp_path: Path) -> None:
    env = {"BEDROCK_BACKUP_DIR": str(tmp_path / "env")}
    assert backup.resolve_dest(tmp_path / "cli", env) == tmp_path / "cli"


def test_main_dest_from_env_variable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "signal_log.json"
    _write_log(source, 2)
    monkeypatch.setenv("BEDROCK_BACKUP_DIR", str(tmp_path / "fra-env"))

    rc, _ = _run_main(["--source", str(source)])

    assert rc == 0
    assert len(backup.list_backups(tmp_path / "fra-env")) == 1
    assert not (tmp_path / "standard-dest").exists()


def test_main_dest_inside_repo_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "signal_log.json"
    _write_log(source, 2)
    inside = backup.REPO_ROOT / "data" / "bot" / "backup"  # REPO_ROOT er tmp_path/repo her

    rc, _ = _run_main(["--source", str(source), "--dest", str(inside)])

    assert rc == 1
    assert "utenfor" in capsys.readouterr().err
    assert not inside.exists()
