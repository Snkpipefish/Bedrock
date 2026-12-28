"""E2E-tester for `bedrock.orchestrator.generate_signals`.

Integrasjonsnivå: YAML + DataStore + Engine + setup-generator + hysterese
henger sammen. Bruker ekte drivere (sma200_align) og nok pris-data til
at build_setup faktisk kan finne nivåer.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from textwrap import dedent

import numpy as np
import pandas as pd
import pytest

# Side-effekt: registrer drivere
import bedrock.engine.drivers  # noqa: F401
from bedrock.data.session_bars import SessionRule
from bedrock.data.store import DataStore
from bedrock.orchestrator import generate_signals
from bedrock.orchestrator.score import OrchestratorError
from bedrock.setups.generator import Direction, Horizon, SetupConfig, compute_atr

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _wavy_series(n: int = 300, base: float = 100.0, amplitude: float = 20.0) -> np.ndarray:
    """Bølgete prisserie med lokale topper/bunner (gir swing-nivåer)."""
    t = np.arange(n)
    # Trend + sinus → oppadgående trend med volatilitet
    trend = base + t * 0.3
    oscillation = amplitude * np.sin(t / 8.0)
    return trend + oscillation


@pytest.fixture
def store_with_wavy_prices(tmp_path: Path) -> DataStore:
    """Nok data for SMA200 + swing-detektor."""
    store = DataStore(tmp_path / "bedrock.db")
    n = 300
    ts = pd.date_range("2020-01-01", periods=n, freq="D")
    close = _wavy_series(n)
    df = pd.DataFrame(
        {
            "ts": ts,
            "open": close,
            "high": close + 2.0,
            "low": close - 2.0,
            "close": close,
            "volume": [1000.0] * n,
        }
    )
    store.append_prices("Gold", "D1", df)
    store.append_prices("Corn", "D1", df)
    return store


@pytest.fixture
def minimal_defaults(tmp_path: Path) -> Path:
    d = tmp_path / "defaults"
    d.mkdir()
    (d / "family_financial.yaml").write_text(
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
                drivers:
                  - {name: sma200_align, weight: 1.0, params: {tf: D1}}
            grade_thresholds:
              A_plus: {min_pct_of_max: 0.75, min_families: 1}
              A:      {min_pct_of_max: 0.55, min_families: 1}
              B:      {min_pct_of_max: 0.35, min_families: 1}
            """
        )
    )
    (d / "family_agri.yaml").write_text(
        dedent(
            """\
            aggregation: additive_sum
            max_score: 10
            min_score_publish: 0.5
            families:
              outlook:
                weight: 5
                drivers:
                  - {name: sma200_align, weight: 1.0, params: {tf: D1}}
            grade_thresholds:
              A_plus: {min_score: 8, min_families_active: 1}
              A:      {min_score: 6, min_families_active: 1}
              B:      {min_score: 4, min_families_active: 1}
            """
        )
    )
    return d


@pytest.fixture
def instruments_dir(tmp_path: Path) -> Path:
    d = tmp_path / "instruments"
    d.mkdir()
    return d


def _write_gold(dir_: Path) -> None:
    (dir_ / "gold.yaml").write_text(
        dedent(
            """\
            inherits: family_financial
            instrument:
              id: Gold
              asset_class: metals
              ticker: XAUUSD
            """
        )
    )


def _write_corn(dir_: Path) -> None:
    (dir_ / "corn.yaml").write_text(
        dedent(
            """\
            inherits: family_agri
            instrument:
              id: Corn
              asset_class: grains
              ticker: ZC
            """
        )
    )


# ---------------------------------------------------------------------------
# End-to-end financial
# ---------------------------------------------------------------------------


def test_generate_signals_financial_end_to_end(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    _write_gold(instruments_dir)
    now = datetime(2024, 1, 1, tzinfo=timezone.utc)

    result = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=now,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )

    assert result.instrument == "Gold"
    assert result.run_ts == now
    # SWING × [BUY, SELL] = 2 entries
    assert len(result.entries) == 2
    directions = {e.direction for e in result.entries}
    assert directions == {Direction.BUY, Direction.SELL}
    horizons = {e.horizon for e in result.entries}
    assert horizons == {Horizon.SWING}
    # Etter ADR-006 (session 95b) er score direction-bevisst: BUY-driveren
    # som passer (sma200_align=1.0) flippes til 0.0 for SELL. BUY skal ha
    # positiv score; SELL kan være 0 i denne fixture-en.
    by_dir = {e.direction: e for e in result.entries}
    assert by_dir[Direction.BUY].score > 0
    assert by_dir[Direction.SELL].score >= 0
    # Asymmetri: BUY og SELL har ulik score (kjernen i ADR-006)
    assert by_dir[Direction.BUY].score != by_dir[Direction.SELL].score
    for e in result.entries:
        assert e.grade in {"A_plus", "A", "B", "C"}
        assert e.max_score == 5.0


def test_generate_signals_persists_explain_trace_families(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    """Fase 9 runde 2 session 52: SignalEntry skal bære med seg families
    + active_families fra GroupResult, og round-trippe gjennom
    `model_dump(mode='json')` så signals.json kan eksponere driver-trace
    til UI-modalen.
    """
    _write_gold(instruments_dir)
    now = datetime(2024, 1, 1, tzinfo=timezone.utc)

    result = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=now,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )

    # GOLD-config har én familie ("trend") → families-dict ikke tom
    for entry in result.entries:
        assert entry.families, "families skal være populert fra GroupResult"
        assert "trend" in entry.families
        fam = entry.families["trend"]
        assert fam.name == "trend"
        # Drivers-listen er populert (sma200_align er den eneste i config)
        assert any(d.name == "sma200_align" for d in fam.drivers)
        # active_families ≥ 0 og ≤ antall families totalt
        assert 0 <= entry.active_families <= len(entry.families)

    # Round-trip via model_dump(mode='json') — det formatet
    # signal_server skriver til signals.json via PersistedSignal
    # (extra='allow' fanger ekstra felt).
    dump = result.entries[0].model_dump(mode="json")
    assert "families" in dump
    assert "active_families" in dump
    assert "trend" in dump["families"]
    drivers_dump = dump["families"]["trend"]["drivers"]
    assert isinstance(drivers_dump, list)
    assert all({"name", "value", "weight", "contribution"} <= d.keys() for d in drivers_dump)


def test_generate_signals_with_snapshot_persists_stable_id(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
    tmp_path: Path,
) -> None:
    """To sekvensielle kjøringer → samme setup_id og first_seen uendret."""
    _write_gold(instruments_dir)
    snapshot = tmp_path / "last_run.json"

    first_ts = datetime(2024, 1, 1, tzinfo=timezone.utc)
    first = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=first_ts,
        snapshot_path=snapshot,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )
    assert first.snapshot_written == snapshot
    assert snapshot.exists()

    second_ts = datetime(2024, 1, 2, tzinfo=timezone.utc)
    second = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=second_ts,
        snapshot_path=snapshot,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )

    # For hvert matchende slot: setup_id og first_seen uendret, last_updated oppdatert
    first_buy = next(
        e for e in first.entries if e.direction == Direction.BUY and e.setup is not None
    )
    second_buy = next(
        e for e in second.entries if e.direction == Direction.BUY and e.setup is not None
    )
    assert first_buy.setup is not None
    assert second_buy.setup is not None
    assert first_buy.setup.setup_id == second_buy.setup.setup_id
    assert first_buy.setup.first_seen == second_buy.setup.first_seen
    assert second_buy.setup.last_updated == second_ts


def test_generate_signals_no_setup_found_keeps_entry_with_skip_reason(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    """Hvis build_setup returnerer None, skal entry finnes med
    skip_reason og setup=None. score fortsatt oppgis."""
    _write_gold(instruments_dir)

    # Kjør kun med SELL — på en stigende trend vil BUY finne nivå, SELL
    # trolig ikke (ingen sterk motstand bak pris). Ikke deterministisk,
    # men vi asserter mønsteret: hver entry har enten setup eller
    # skip_reason, aldri begge.
    result = generate_signals(
        "Gold",
        store_with_wavy_prices,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )
    for e in result.entries:
        if e.setup is None:
            assert e.skip_reason is not None
        else:
            assert e.skip_reason is None


# ---------------------------------------------------------------------------
# End-to-end agri
# ---------------------------------------------------------------------------


def test_generate_signals_agri_uses_default_horizons(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    """Sub-fase 12.11: agri default = SWING + MAKRO (SCALP fjernet)."""
    _write_corn(instruments_dir)

    result = generate_signals(
        "Corn",
        store_with_wavy_prices,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )

    # Agri default: 2 horisonter × 2 retninger = 4 entries
    assert len(result.entries) == 4
    horizons = {e.horizon for e in result.entries}
    assert horizons == {Horizon.SWING, Horizon.MAKRO}


def test_generate_signals_agri_score_per_horizon(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    """Sub-fase 12.11: agri scorer 1× per horisont. Test-YAML har ingen
    horisont-tagger på drivere → samme score på SWING og MAKRO (alle
    drivere matcher begge horisontene). Real-world YAML med horisont-
    tagger vil produsere ulik score per horisont."""
    _write_corn(instruments_dir)

    result = generate_signals(
        "Corn",
        store_with_wavy_prices,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )

    buys = [e for e in result.entries if e.direction == Direction.BUY]
    sells = [e for e in result.entries if e.direction == Direction.SELL]
    # Test-YAML uten driver-tagger: alle drivere applicable for begge
    # horisonter → samme score. Real-YAML får ulik score etter filter.
    assert len({e.score for e in buys}) == 1
    assert len({e.score for e in sells}) == 1


# ---------------------------------------------------------------------------
# Horisont- og retnings-filter
# ---------------------------------------------------------------------------


def test_generate_signals_filters_horizons(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    _write_corn(instruments_dir)
    result = generate_signals(
        "Corn",
        store_with_wavy_prices,
        horizons=["SWING"],
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )
    assert len(result.entries) == 2  # 1 horisont × 2 retninger
    assert all(e.horizon == Horizon.SWING for e in result.entries)


def test_generate_signals_filters_directions(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    _write_gold(instruments_dir)
    result = generate_signals(
        "Gold",
        store_with_wavy_prices,
        directions=[Direction.BUY],
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )
    assert len(result.entries) == 1
    assert result.entries[0].direction == Direction.BUY


def test_generate_signals_unknown_horizon_errors(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    _write_gold(instruments_dir)
    with pytest.raises(OrchestratorError, match="not defined"):
        generate_signals(
            "Gold",
            store_with_wavy_prices,
            horizons=["SCALP"],  # finnes ikke i minimal gold-YAML
            instruments_dir=instruments_dir,
            defaults_dir=minimal_defaults,
        )


# ---------------------------------------------------------------------------
# `setup:`-blokk i instrument-YAML → SetupConfig (session 2026-09-05)
# ---------------------------------------------------------------------------


def _write_gold_with_setup_block(dir_: Path, block: str) -> None:
    (dir_ / "gold.yaml").write_text(
        dedent(
            f"""\
            inherits: family_financial
            instrument:
              id: Gold
              asset_class: metals
              ticker: XAUUSD
            setup:
              {block}
            """
        )
    )


def _swing_buy(result_entries: list) -> object:
    return next(
        e for e in result_entries if e.direction == Direction.BUY and e.horizon == Horizon.SWING
    )


def test_generate_signals_setup_block_overrides_generator_defaults(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    """`setup: {min_rr_swing: 9.0}` i YAML → intet SWING-setup der
    defaults gir ett. Med default SWING-SL 1×ATR og TP-vindu 6×ATR er
    maks oppnåelig SWING-R:R 6.0, så et gulv på 9.0 kan aldri nås —
    testen er deterministisk uavhengig av nøyaktig nivå-geometri."""
    now = datetime(2024, 1, 1, tzinfo=timezone.utc)

    # Baseline: defaults gir SWING BUY-setup med R:R < 9
    _write_gold(instruments_dir)
    baseline = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=now,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )
    base_entry = _swing_buy(baseline.entries)
    assert base_entry.setup is not None
    assert base_entry.setup.setup.rr is not None
    assert base_entry.setup.setup.rr < 9.0

    # Overstyring via YAML: samme data, gulv 9.0 → ingen setup
    _write_gold_with_setup_block(instruments_dir, "min_rr_swing: 9.0")
    overridden = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=now,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )
    over_entry = _swing_buy(overridden.entries)
    assert over_entry.setup is None
    assert over_entry.skip_reason is not None
    assert over_entry.published is False
    # Score er upåvirket — setup-blokken rører ikke Engine
    assert over_entry.score == base_entry.score


def test_generate_signals_explicit_setup_config_wins_over_yaml_block(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    """Prioritet: eksplisitt `setup_config`-param > YAML `setup:` > defaults.
    YAML sier 9.0 (umulig), caller sender defaults → setup finnes."""
    now = datetime(2024, 1, 1, tzinfo=timezone.utc)
    _write_gold_with_setup_block(instruments_dir, "min_rr_swing: 9.0")

    result = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=now,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
        setup_config=SetupConfig(),
    )
    assert _swing_buy(result.entries).setup is not None


def test_generate_signals_setup_block_inherited_from_family_default(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
) -> None:
    """`setup:` i family_financial.yaml arves av instrumentet (shallow
    top-level merge) og påvirker generatoren."""
    now = datetime(2024, 1, 1, tzinfo=timezone.utc)
    family = minimal_defaults / "family_financial.yaml"
    family.write_text(family.read_text() + "setup:\n  min_rr_swing: 9.0\n")
    _write_gold(instruments_dir)

    result = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=now,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
    )
    assert _swing_buy(result.entries).setup is None


def test_generate_signals_hysteresis_reverts_stale_entry_on_price_move(
    store_with_wavy_prices: DataStore,
    minimal_defaults: Path,
    instruments_dir: Path,
    tmp_path: Path,
) -> None:
    """E2E geometri-vakt: et snapshot med entry/SL/TP på FEIL side av
    nåpris (som om prisen har løpt gjennom nivåene siden forrige
    kjøring) må ikke overleve hysteresen. Hysterese-bufferne settes
    enormt store slik at forrige verdi alltid ville blitt beholdt uten
    vakten — testen feiler dermed hvis `current_price`/`min_rr` ikke
    sendes inn til `stabilize_setup`."""
    from bedrock.setups.hysteresis import HysteresisConfig, SetupSnapshot
    from bedrock.setups.snapshot import load_snapshot, save_snapshot

    _write_gold(instruments_dir)
    snapshot = tmp_path / "last_run.json"
    close = float(store_with_wavy_prices.get_prices_ohlc("Gold", "D1", 1)["close"].iloc[-1])
    keep_everything = HysteresisConfig(
        entry_atr_multiplier=50.0, sl_atr_multiplier=50.0, tp_atr_multiplier=50.0
    )

    first = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=datetime(2024, 1, 1, tzinfo=timezone.utc),
        snapshot_path=snapshot,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
        hysteresis_config=keep_everything,
    )
    assert any(e.setup is not None for e in first.entries)

    # Plant stale snapshot: alle nivåer på feil side av nåpris
    prev = load_snapshot(snapshot)
    assert prev is not None
    stale_setups = []
    for st in prev.setups:
        s = st.setup
        if s.direction == Direction.BUY:
            upd = {"entry": close + 1.0, "sl": close + 0.5}
            if s.tp is not None:
                upd["tp"] = close - 1.0
        else:
            upd = {"entry": close - 1.0, "sl": close - 0.5}
            if s.tp is not None:
                upd["tp"] = close + 1.0
        stale_setups.append(st.model_copy(update={"setup": s.model_copy(update=upd)}))
    save_snapshot(SetupSnapshot(run_ts=prev.run_ts, setups=stale_setups), snapshot)

    second = generate_signals(
        "Gold",
        store_with_wavy_prices,
        now=datetime(2024, 1, 2, tzinfo=timezone.utc),
        snapshot_path=snapshot,
        instruments_dir=instruments_dir,
        defaults_dir=minimal_defaults,
        hysteresis_config=keep_everything,
    )
    checked = 0
    for e in second.entries:
        if e.setup is None:
            continue
        s = e.setup.setup
        checked += 1
        # Hysteresen fant slotten (first_seen bevart fra kjøring 1)
        assert e.setup.first_seen == datetime(2024, 1, 1, tzinfo=timezone.utc)
        if e.direction == Direction.BUY:
            assert s.entry < close
            assert s.sl < s.entry
            assert s.tp is None or s.tp > close
        else:
            assert s.entry > close
            assert s.sl > s.entry
            assert s.tp is None or s.tp < close
        if s.rr is not None:
            assert s.rr >= SetupConfig().min_rr_for(e.horizon)  # type: ignore[operator]
    assert checked > 0


# ---------------------------------------------------------------------------
# Publisering
# ---------------------------------------------------------------------------


def test_published_flag_reflects_min_score_publish(
    store_with_wavy_prices: DataStore, instruments_dir: Path, tmp_path: Path
) -> None:
    """Høy publish-gulv → published=False selv når setup finnes."""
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
                min_score_publish: 999.0
            families:
              trend:
                drivers:
                  - {name: sma200_align, weight: 1.0, params: {tf: D1}}
            grade_thresholds:
              A_plus: {min_pct_of_max: 0.99, min_families: 1}
              A:      {min_pct_of_max: 0.98, min_families: 1}
              B:      {min_pct_of_max: 0.97, min_families: 1}
            """
        )
    )
    _write_gold(instruments_dir)

    result = generate_signals(
        "Gold",
        store_with_wavy_prices,
        instruments_dir=instruments_dir,
        defaults_dir=defaults,
    )
    assert all(not e.published for e in result.entries)


# ---------------------------------------------------------------------------
# Feil
# ---------------------------------------------------------------------------


def test_generate_signals_insufficient_prices_errors(
    tmp_path: Path, minimal_defaults: Path, instruments_dir: Path
) -> None:
    """Et DataStore med bare 1 bar → tydelig OrchestratorError."""
    store = DataStore(tmp_path / "empty.db")
    df = pd.DataFrame(
        {
            "ts": pd.date_range("2024-01-01", periods=1, freq="D"),
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.0],
            "volume": [1000.0],
        }
    )
    store.append_prices("Gold", "D1", df)

    _write_gold(instruments_dir)

    with pytest.raises(OrchestratorError, match="Ikke nok prisdata"):
        generate_signals(
            "Gold",
            store,
            instruments_dir=instruments_dir,
            defaults_dir=minimal_defaults,
        )


# ---------------------------------------------------------------------------
# Økta som pågår
# ---------------------------------------------------------------------------


def test_session_in_progress_does_not_count_in_the_atr(
    tmp_path: Path, minimal_defaults: Path, instruments_dir: Path
) -> None:
    """Én bar per handelsøkt: den som pågår har knapt rukket å bevege seg. Med
    den i ATR ble stoppene for korte de første timene av hver økt."""
    _write_gold(instruments_dir)
    store = DataStore(tmp_path / "bedrock.db")
    close = _wavy_series(300)
    bars = pd.DataFrame(
        {
            "ts": pd.date_range(end="2026-12-22", periods=len(close), freq="D"),
            "open": close,
            "high": close + 5.0,
            "low": close - 5.0,
            "close": close,
        }
    )
    started = pd.DataFrame({"ts": [pd.Timestamp("2026-12-23")]})
    started[["open", "high", "low", "close"]] = close[-1]
    store.append_prices("Gold", "D1", pd.concat([bars, started]))

    def atr(session_rule: SessionRule | None, day: int = 23, hour: int = 9) -> float:
        result = generate_signals(
            "Gold",
            store,
            horizons=[Horizon.SWING],
            instruments_dir=instruments_dir,
            defaults_dir=minimal_defaults,
            write_snapshot=False,
            now=datetime(2026, 12, day, hour, tzinfo=timezone.utc),
            session_rule=session_rule,
        )
        return next(e.setup.setup.atr for e in result.entries if e.setup is not None)

    finished = compute_atr(bars.set_index("ts"))
    assert atr(SessionRule()) == pytest.approx(finished)
    assert atr(None) < finished
    # Kl. 22 UTC er økta ferdig, og da teller den med en gang.
    assert atr(SessionRule(), hour=21) == pytest.approx(finished)
    assert atr(SessionRule(), hour=22) == pytest.approx(atr(None))
