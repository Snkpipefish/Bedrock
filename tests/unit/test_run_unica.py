# pyright: reportArgumentType=false
"""Tester for `unica`-runner + ny/uendret rapport + UI-gruppe (session 112)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import pandas as pd
import pytest

from bedrock.config.fetch import FetcherSpec
from bedrock.config.fetch_runner import all_runner_names, run_fetcher_by_name
from bedrock.data.schemas import UNICA_REPORTS_COLS
from bedrock.data.store import DataStore


@pytest.fixture
def store(tmp_path: Path) -> DataStore:
    return DataStore(tmp_path / "bedrock.db")


@pytest.fixture
def configs_dir(tmp_path: Path) -> tuple[Path, Path]:
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "family_financial.yaml").write_text(
        dedent(
            """\
            aggregation: weighted_horizon
            horizons:
              SWING:
                family_weights: {trend: 1.0}
                max_score: 5.0
                min_score_publish: 0.5
            families:
              trend:
                drivers: [{name: sma200_align, weight: 1.0, params: {tf: D1}}]
            grade_thresholds:
              A_plus: {min_pct_of_max: 0.75, min_families: 1}
              A:      {min_pct_of_max: 0.55, min_families: 1}
              B:      {min_pct_of_max: 0.35, min_families: 1}
            """
        )
    )
    insts = tmp_path / "insts"
    insts.mkdir()
    (insts / "sugar.yaml").write_text(
        dedent(
            """\
            inherits: family_financial
            instrument:
              id: Sugar
              asset_class: softs
              ticker: SB
            """
        )
    )
    return defaults, insts


def _spec() -> FetcherSpec:
    return FetcherSpec(
        module="bedrock.fetch.unica",
        cron="0 21 1,16 * *",
        stale_hours=744,
        table="unica_reports",
        ts_column="report_date",
    )


def _sample_df(date_str: str = "2026-04-15") -> pd.DataFrame:
    row = dict.fromkeys(UNICA_REPORTS_COLS)
    row["report_date"] = date_str
    row["mix_sugar_pct"] = 50.61
    row["mix_sugar_pct_prev"] = 48.08
    row["crush_yoy_pct"] = -2.21
    return pd.DataFrame([row], columns=list(UNICA_REPORTS_COLS))


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_runner_registered() -> None:
    assert "unica" in all_runner_names()


# ---------------------------------------------------------------------------
# Runner happy-path
# ---------------------------------------------------------------------------


def test_runner_writes_rows(store: DataStore, configs_dir) -> None:
    defaults, insts = configs_dir
    with patch("bedrock.fetch.unica.fetch_unica", return_value=_sample_df()):
        result = run_fetcher_by_name(
            "unica",
            store,
            _spec(),
            from_date=date(2024, 1, 1),
            instruments_dir=insts,
            defaults_dir=defaults,
        )
    assert result.ok_count == 1
    assert result.total_rows == 1
    assert store.has_unica_reports()


def test_runner_handles_empty_df(store: DataStore, configs_dir) -> None:
    defaults, insts = configs_dir
    with patch("bedrock.fetch.unica.fetch_unica", return_value=pd.DataFrame()):
        result = run_fetcher_by_name(
            "unica",
            store,
            _spec(),
            from_date=date(2024, 1, 1),
            instruments_dir=insts,
            defaults_dir=defaults,
        )
    assert result.ok_count == 1
    assert result.total_rows == 0


# ---------------------------------------------------------------------------
# Samme rapport hentet på nytt vs. ny rapport
# ---------------------------------------------------------------------------


def _report(report_date: str, position_date: str | None, sugar_yoy: float | None) -> pd.DataFrame:
    df = _sample_df(report_date)
    df["position_date"] = position_date
    df["sugar_production_yoy_pct"] = sugar_yoy
    return df


def _run(store: DataStore, configs_dir, fetched: pd.DataFrame):
    defaults, insts = configs_dir
    with patch("bedrock.fetch.unica.fetch_unica", return_value=fetched) as fetch:
        result = run_fetcher_by_name(
            "unica",
            store,
            _spec(),
            from_date=date(2024, 1, 1),
            instruments_dir=insts,
            defaults_dir=defaults,
        )
    assert result.ok_count == 1
    return result, fetch


def test_runner_stores_new_report_even_when_last_fetch_was_recent(
    store: DataStore, configs_dir
) -> None:
    """Regresjon des 2026: hentet 16., ny rapport 18., hoppet over 19. og 21."""
    today = datetime.now(timezone.utc).date()
    recent = (today - timedelta(days=3)).isoformat()
    store.append_unica_reports(_report(recent, "01/09/2026", -10.29))

    result, fetch = _run(store, configs_dir, _report(today.isoformat(), "01/10/2026", -13.80))

    fetch.assert_called_once()
    assert result.total_rows == 1
    stored = store.get_unica_reports()
    assert stored["position_date"].tolist() == ["01/09/2026", "01/10/2026"]
    assert stored["sugar_production_yoy_pct"].iloc[-1] == -13.80


def test_runner_does_not_store_unchanged_report(store: DataStore, configs_dir) -> None:
    """Samme rapport to uker senere → ingen ny rad, report_date står stille."""
    store.append_unica_reports(_report("2026-11-01", "01/09/2026", -10.29))

    result, _ = _run(store, configs_dir, _report("2026-11-16", "01/09/2026", -10.29))

    assert result.total_rows == 0
    assert store.latest_observation_ts("unica_reports", "report_date") == "2026-11-01"


def test_runner_stores_revised_numbers(store: DataStore, configs_dir) -> None:
    """Samme position_date med endrede tall → ny rad, gammel rad beholdes."""
    store.append_unica_reports(_report("2026-11-01", "01/09/2026", -10.29))

    result, _ = _run(store, configs_dir, _report("2026-11-16", "01/09/2026", -10.50))

    assert result.total_rows == 1
    assert store.get_unica_reports()["sugar_production_yoy_pct"].tolist() == [-10.29, -10.50]


def test_runner_ignores_partial_parse_of_known_report(store: DataStore, configs_dir) -> None:
    """Manglende felt i en kjent rapport er ikke en revisjon."""
    store.append_unica_reports(_report("2026-11-01", "01/09/2026", -10.29))

    result, _ = _run(store, configs_dir, _report("2026-11-16", "01/09/2026", None))

    assert result.total_rows == 0


def test_runner_does_not_let_older_report_become_latest(store: DataStore, configs_dir) -> None:
    store.append_unica_reports(_report("2026-11-01", "01/09/2026", -10.29))

    result, _ = _run(store, configs_dir, _report("2026-11-16", "01/08/2026", -12.11))

    assert result.total_rows == 0


def test_runner_skips_identical_report_without_position_date(store: DataStore, configs_dir) -> None:
    store.append_unica_reports(_report("2026-11-01", "01/09/2026", -10.29))

    result, _ = _run(store, configs_dir, _report("2026-11-16", None, -10.29))

    assert result.total_rows == 0


def test_unchanged_report_becomes_stale(store: DataStore, configs_dir) -> None:
    """Ny henting av samme rapport skal ikke få fetcheren til å se fersk ut."""
    from bedrock.config.fetch import check_staleness, load_fetch_config

    spec = load_fetch_config(Path("config/fetch.yaml")).fetchers["unica"]
    store.append_unica_reports(_report("2026-10-01", "01/08/2026", -12.11))
    _run(store, configs_dir, _report("2026-11-16", "01/08/2026", -12.11))

    status = check_staleness("unica", spec, store, now=datetime(2026, 11, 17, tzinfo=timezone.utc))
    assert status.is_stale


# ---------------------------------------------------------------------------
# UI-gruppe + fetch.yaml
# ---------------------------------------------------------------------------


def test_ui_group_sektor() -> None:
    from bedrock.signal_server.endpoints.ui import _FETCHER_GROUPS, _GROUP_ORDER

    assert _FETCHER_GROUPS["unica"] == "Sektor"
    assert "Sektor" in _GROUP_ORDER


def test_fetch_yaml_has_unica_entry() -> None:
    from bedrock.config.fetch import load_fetch_config

    config = load_fetch_config(Path("config/fetch.yaml"))
    assert "unica" in config.fetchers
    spec = config.fetchers["unica"]
    assert spec.cron == "0 21 1,16 * *"
    assert spec.stale_hours == 744
    assert spec.table == "unica_reports"
    assert spec.ts_column == "report_date"
