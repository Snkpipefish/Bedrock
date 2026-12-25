"""Tester for bot.safety — datoskifte i daglig tapsteller.

Bakgrunn (gjennomgangen 2026-12-22, funn risk-3): `add_loss` la tapet
på telleren uten å sjekke datoen. Hadde maskinen sovet over UTC-midnatt,
bokførte reconcile tapene på gårsdagens teller, og første 15-minutters
candle etterpå nullstilte alt. 21. sep og 15. okt 2026 passerte telleren
grensen ved oppvåkning, og likevel ble 6 og 3 handler åpnet samme døgn.

Dekker:
- add_loss/adjust_loss ruller datoen FØR tapet legges til
- candle-løkkas `reset_daily_loss_if_new_day()` returnerer True én gang
  per ny dato — også når rulleringen alt er gjort — og rører ikke tapet
- on_rollover og [RESET]-linja: nøyaktig én gang per datoskifte, uansett
  hvem som oppdager det
- adjust_loss klamper til ≥ 0 rett etter skiftet
- vanlig dag uten datoskifte: uendret oppførsel
- datoskiftet følger UTC-datoen, ikke lokal dato
- flere datoskifter på rad, og klokke stilt bakover
- restart: samme UTC-dato laster tapet, gårsdagens fil gir 0
- tap bokført fra on_rollover-callbacken: forsvinner, men med advarsel
- tallene fra 21. sep og 15. okt

Klokka er falsk: `bot.safety.datetime` byttes ut, så ingen test er
avhengig av når på døgnet den kjøres. Naiv `now()` gir lokal tid
(UTC+2), så kode som regner dato fra lokal tid i stedet for UTC blir
oppdaget.
"""

from __future__ import annotations

import itertools
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from bedrock.bot import safety as safety_mod
from bedrock.bot.config import DailyLossConfig
from bedrock.bot.safety import SafetyMonitor

# Søndag kveld: siste candle før lokket lukkes. Mandag ettermiddag:
# maskinen våkner og reconcile bokfører tapene (som 21. sep 2026).
BEFORE_SLEEP = datetime(2026, 9, 20, 22, 45, tzinfo=timezone.utc)
WAKE_UP = datetime(2026, 9, 21, 16, 28, tzinfo=timezone.utc)
DAY_0 = date(2026, 9, 20)
DAY_1 = date(2026, 9, 21)
DAY_2 = date(2026, 9, 22)

BALANCE = 100_000.0  # 2 % → grense 2000

# Botens maskin går på norsk tid: sommertid i september og oktober (UTC+2).
# Fra kl. 22:00 UTC er det derfor alt neste dato lokalt.
LOCAL_UTC_OFFSET = timedelta(hours=2)


class FakeClock:
    """Styrbar UTC-klokke for `bot.safety`."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def set(self, now: datetime) -> None:
        self.now = now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock(BEFORE_SLEEP)

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            if tz is not None:
                return fake.now.astimezone(tz)
            # Naiv now() er lokal tid, ikke UTC. Kode som regner dato fra
            # den, får feil dato mellom kl. 22:00 og 24:00 UTC.
            return (fake.now + LOCAL_UTC_OFFSET).replace(tzinfo=None)

    monkeypatch.setattr(safety_mod, "datetime", _FakeDatetime)
    return fake


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "bot" / "daily_loss_state.json"


@pytest.fixture
def cfg() -> DailyLossConfig:
    return DailyLossConfig(pct_of_balance=2.0, minimum_nok=500)


@pytest.fixture
def rollovers() -> list[tuple[date, date]]:
    return []


@pytest.fixture
def monitor(
    clock: FakeClock, state_path: Path, rollovers: list[tuple[date, date]]
) -> SafetyMonitor:
    """Monitor startet før søvnen (tellerens dato = DAY_0)."""
    return SafetyMonitor(
        state_path=state_path, on_rollover=lambda prev, new: rollovers.append((prev, new))
    )


def _on_disk(state_path: Path) -> dict:
    return json.loads(state_path.read_text(encoding="utf-8"))


def _reset_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "[RESET]" in r.getMessage()]


def _callback_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Advarslene om tap bokført fra on_rollover-callbacken."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "on_rollover-callbacken" in r.getMessage()
    ]


# ─────────────────────────────────────────────────────────────
# add_loss ruller datoen før tapet legges til
# ─────────────────────────────────────────────────────────────


def test_add_loss_after_midnight_counts_on_the_new_day(
    monitor: SafetyMonitor, clock: FakeClock, state_path: Path, cfg: DailyLossConfig
) -> None:
    """Tellerens dato er i går. Tapet skal stå alene på dagens teller,
    grensen skal være passert, og tilstanden skal ligge på disk."""
    monitor.add_loss(700.0)  # tap før søvnen
    assert monitor.daily_loss_date == DAY_0

    clock.set(WAKE_UP)
    monitor.add_loss(2100.0)

    assert monitor.daily_loss == 2100.0  # ikke 2800: gårsdagens tap er ikke med
    assert monitor.daily_loss_date == DAY_1
    assert monitor.daily_loss_exceeded(BALANCE, cfg) is True
    assert _on_disk(state_path) == {"date": "2026-09-21", "daily_loss": 2100.0}


def test_add_loss_after_midnight_does_not_carry_yesterdays_loss(
    monitor: SafetyMonitor, clock: FakeClock, cfg: DailyLossConfig
) -> None:
    """Gårsdagens tap skal ikke låse i dag: 1500 i går + 600 i dag er
    600 på dagens teller, under grensen på 2000."""
    monitor.add_loss(1500.0)
    clock.set(WAKE_UP)
    monitor.add_loss(600.0)
    assert monitor.daily_loss == 600.0
    assert monitor.daily_loss_exceeded(BALANCE, cfg) is False


def test_candle_reset_after_add_loss_rolled_returns_true_once_and_keeps_loss(
    monitor: SafetyMonitor, clock: FakeClock, state_path: Path, cfg: DailyLossConfig
) -> None:
    """Candle-løkka (entry.py) kaller reset etter at add_loss alt har
    rullet datoen: True én gang (så «Grense passert»-flagget åpnes for
    ny dag), tapet står, og neste kall samme dag gir False."""
    clock.set(WAKE_UP)
    monitor.add_loss(2100.0)

    clock.set(WAKE_UP + timedelta(minutes=2))  # første 15m-candle etter oppvåkning
    assert monitor.reset_daily_loss_if_new_day() is True
    assert monitor.daily_loss == 2100.0
    assert monitor.daily_loss_exceeded(BALANCE, cfg) is True
    assert _on_disk(state_path) == {"date": "2026-09-21", "daily_loss": 2100.0}

    clock.set(WAKE_UP + timedelta(minutes=17))  # neste candle
    assert monitor.reset_daily_loss_if_new_day() is False
    assert monitor.daily_loss == 2100.0


def test_candle_reset_after_adjust_loss_rolled_returns_true_once_and_keeps_loss(
    monitor: SafetyMonitor, clock: FakeClock
) -> None:
    clock.set(WAKE_UP)
    monitor.adjust_loss(349.04)  # korrigering kommer før første candle

    assert monitor.reset_daily_loss_if_new_day() is True
    assert monitor.daily_loss == pytest.approx(349.04)
    assert monitor.reset_daily_loss_if_new_day() is False
    assert monitor.daily_loss == pytest.approx(349.04)


@pytest.mark.parametrize("first_call", ["add_loss", "adjust_loss"])
def test_candle_reset_reports_new_day_when_counter_date_was_set_directly(
    first_call: str, clock: FakeClock, state_path: Path, rollovers: list[tuple[date, date]]
) -> None:
    """Samme forløp simulert slik `test_safety.py` og verifikatorens
    skript gjør det: monitoren opprettes i dag, og tellerens dato settes
    rett til i går. Candle-løkka skal fortsatt få True én gang."""
    clock.set(WAKE_UP)
    m = SafetyMonitor(
        state_path=state_path, on_rollover=lambda prev, new: rollovers.append((prev, new))
    )
    m._state.date = DAY_0
    m._state.daily_loss = 700.0

    if first_call == "add_loss":
        m.add_loss(2100.0)
    else:
        m.adjust_loss(2100.0)

    assert (m.daily_loss_date, m.daily_loss) == (DAY_1, 2100.0)
    assert m.reset_daily_loss_if_new_day() is True
    assert m.daily_loss == 2100.0
    assert m.reset_daily_loss_if_new_day() is False
    assert rollovers == [(DAY_0, DAY_1)]


def test_add_loss_after_midnight_holds_in_memory_when_disk_is_full(
    monitor: SafetyMonitor,
    clock: FakeClock,
    cfg: DailyLossConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Full disk (som 9. nov 2026) skal ikke gi unntak ut av add_loss, og
    sperren skal holde i minnet selv om tilstanden ikke kan skrives."""

    def no_space(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    clock.set(WAKE_UP)
    # Bare safety-modulens egen referanse byttes — resten av prosessen er urørt
    monkeypatch.setattr(safety_mod, "tempfile", SimpleNamespace(mkstemp=no_space))
    with caplog.at_level("WARNING", logger="bedrock.bot.safety"):
        monitor.add_loss(2100.0)

    assert any("Kunne ikke skrive daily_loss_state" in r.getMessage() for r in caplog.records)
    assert monitor.daily_loss == 2100.0
    assert monitor.daily_loss_date == DAY_1
    assert monitor.daily_loss_exceeded(BALANCE, cfg) is True
    assert monitor.reset_daily_loss_if_new_day() is True
    assert monitor.daily_loss == 2100.0
    assert monitor.reset_daily_loss_if_new_day() is False


# ─────────────────────────────────────────────────────────────
# on_rollover + [RESET]: nøyaktig én gang per datoskifte
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "order",
    list(itertools.permutations(("add_loss", "adjust_loss", "reset"))),
    ids=lambda order: ">".join(order),
)
def test_rollover_reported_once_whoever_detects_the_new_day(
    order: tuple[str, ...],
    monitor: SafetyMonitor,
    clock: FakeClock,
    rollovers: list[tuple[date, date]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Alle seks rekkefølger av add_loss, adjust_loss og candle-løkkas
    reset etter midnatt: callbacken kalles én gang med (i går, i dag),
    [RESET] logges én gang, candle-løkka får True én gang, og dagens to
    poster står — gårsdagens 300 er borte."""
    monitor.add_loss(300.0)  # i går
    clock.set(WAKE_UP)

    reset_results: list[bool] = []
    with caplog.at_level("INFO", logger="bedrock.bot.safety"):
        for op in order:
            if op == "add_loss":
                monitor.add_loss(100.0)
            elif op == "adjust_loss":
                monitor.adjust_loss(50.0)
            else:
                reset_results.append(monitor.reset_daily_loss_if_new_day())
        reset_results.append(monitor.reset_daily_loss_if_new_day())  # neste candle samme dag

    assert rollovers == [(DAY_0, DAY_1)]
    assert _reset_lines(caplog) == ["[RESET] Daglig tap nullstilt for 2026-09-21"]
    assert reset_results == [True, False]
    assert monitor.daily_loss == 150.0
    assert monitor.daily_loss_date == DAY_1


def test_rollover_callback_sees_yesterdays_state_when_add_loss_detects(
    clock: FakeClock, state_path: Path
) -> None:
    """Callbacken kjører FØR telleren nullstilles, også når det er
    add_loss som oppdager datoskiftet."""
    seen: list[tuple[date, date, date, float]] = []
    holder: list[SafetyMonitor] = []

    def cb(prev: date, new: date) -> None:
        m = holder[0]
        seen.append((prev, new, m.daily_loss_date, m.daily_loss))

    m = SafetyMonitor(state_path=state_path, on_rollover=cb)
    holder.append(m)
    m.add_loss(700.0)
    clock.set(WAKE_UP)
    m.add_loss(2100.0)

    assert seen == [(DAY_0, DAY_1, DAY_0, 700.0)]
    assert m.daily_loss == 2100.0


def test_rollover_callback_exception_in_add_loss_does_not_lose_the_loss(
    clock: FakeClock, state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """add_loss kalles fra reactor-callbacks: en callback som kaster skal
    ikke slippe unntaket ut, og tapet skal bokføres på ny dato likevel."""
    calls: list[tuple[date, date]] = []

    def boom(prev: date, new: date) -> None:
        calls.append((prev, new))
        raise RuntimeError("git-commit feilet")

    m = SafetyMonitor(state_path=state_path, on_rollover=boom)
    clock.set(WAKE_UP)
    with caplog.at_level("ERROR", logger="bedrock.bot.safety"):
        m.add_loss(2100.0)
        m.adjust_loss(-100.0)

    assert calls == [(DAY_0, DAY_1)]  # ikke forsøkt på nytt av adjust_loss
    assert m.daily_loss == 2000.0
    assert m.daily_loss_date == DAY_1
    assert m.reset_daily_loss_if_new_day() is True
    assert m.reset_daily_loss_if_new_day() is False
    assert calls == [(DAY_0, DAY_1)]


def test_rollover_callback_calling_back_into_monitor_does_not_recurse(
    clock: FakeClock, state_path: Path
) -> None:
    """En callback som selv kaller inn i monitoren skal ikke utløse en
    ny rullering (uendelig rekursjon) — fortsatt ett kall per datoskifte."""
    calls: list[tuple[date, date]] = []
    holder: list[SafetyMonitor] = []

    def cb(prev: date, new: date) -> None:
        calls.append((prev, new))
        m = holder[0]
        m.reset_daily_loss_if_new_day()
        m.add_loss(1.0)
        m.adjust_loss(1.0)

    m = SafetyMonitor(state_path=state_path, on_rollover=cb)
    holder.append(m)
    clock.set(WAKE_UP)
    m.add_loss(2100.0)

    assert calls == [(DAY_0, DAY_1)]
    assert m.daily_loss == 2100.0
    assert m.daily_loss_date == DAY_1
    assert m.reset_daily_loss_if_new_day() is True
    assert m.reset_daily_loss_if_new_day() is False
    assert calls == [(DAY_0, DAY_1)]


def test_loss_booked_inside_rollover_callback_is_dropped_with_a_warning(
    clock: FakeClock, state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Kontrakten for on_rollover: callbacken kjører før telleren
    nullstilles, så tap den bokfører havner på gårsdagens teller og er
    borte etter nullstillingen. Hvert slikt kall skal gi en advarsel —
    tapet skal ikke forsvinne stille. Kall utenfor callbacken varsler ikke."""
    seen: list[tuple[date, float]] = []
    holder: list[SafetyMonitor] = []

    def cb(_prev: date, _new: date) -> None:
        m = holder[0]
        m.add_loss(500.0)
        m.adjust_loss(-25.0)
        seen.append((m.daily_loss_date, m.daily_loss))

    m = SafetyMonitor(state_path=state_path, on_rollover=cb)
    holder.append(m)
    with caplog.at_level("WARNING", logger="bedrock.bot.safety"):
        m.add_loss(300.0)  # i går
        m.adjust_loss(-10.0)
        assert _callback_warnings(caplog) == []

        clock.set(WAKE_UP)
        m.add_loss(2100.0)  # oppdager datoskiftet → callbacken kjører
        warned = _callback_warnings(caplog)

        m.add_loss(10.0)  # vanlige kall etterpå
        m.adjust_loss(-10.0)
        assert _callback_warnings(caplog) == warned

    assert seen == [(DAY_0, 765.0)]  # 290 + 500 − 25, på gårsdagens teller
    assert (m.daily_loss_date, m.daily_loss) == (DAY_1, 2100.0)  # de 475 er borte
    assert _on_disk(state_path) == {"date": "2026-09-21", "daily_loss": 2100.0}
    assert len(warned) == 2
    assert "add_loss(500.0) kalt fra on_rollover-callbacken" in warned[0]
    assert "adjust_loss(-25.0) kalt fra on_rollover-callbacken" in warned[1]
    assert all("telleren for 2026-09-20" in w for w in warned)


# ─────────────────────────────────────────────────────────────
# adjust_loss rett etter datoskiftet
# ─────────────────────────────────────────────────────────────


def test_adjust_loss_negative_right_after_date_change_clamps_to_zero(
    monitor: SafetyMonitor, clock: FakeClock, state_path: Path
) -> None:
    """Estimatet ble lagt til i går; den ekte dealen kommer rett over
    midnatt og er mindre. Dagens teller skal stå på 0 — verken negativ
    eller med gårsdagens rest (900 − 400 = 500)."""
    monitor.add_loss(900.0)
    clock.set(datetime(2026, 9, 21, 0, 0, 5, tzinfo=timezone.utc))
    monitor.adjust_loss(-400.0)

    assert monitor.daily_loss == 0.0
    assert monitor.daily_loss_date == DAY_1
    assert _on_disk(state_path) == {"date": "2026-09-21", "daily_loss": 0.0}


def test_adjust_loss_removing_whole_estimate_after_wakeup_gives_zero(
    monitor: SafetyMonitor, clock: FakeClock
) -> None:
    """Oppvåkning: estimatet legges til og trekkes helt ut igjen (tapet
    megleren tok hørte til en tidligere dato). Telleren ender på 0."""
    clock.set(WAKE_UP)
    monitor.add_loss(3398.40)
    monitor.adjust_loss(-3398.40)
    assert monitor.daily_loss == 0.0
    monitor.adjust_loss(-50.0)  # en ekstra korrigering skal heller ikke gi minus
    assert monitor.daily_loss == 0.0
    assert monitor.daily_loss_date == DAY_1


def test_adjust_loss_positive_after_date_change_survives_first_candle(
    monitor: SafetyMonitor, clock: FakeClock, state_path: Path
) -> None:
    monitor.add_loss(900.0)  # i går
    clock.set(WAKE_UP)
    monitor.adjust_loss(349.04)

    assert monitor.daily_loss == pytest.approx(349.04)
    assert monitor.daily_loss_date == DAY_1
    assert monitor.reset_daily_loss_if_new_day() is True
    assert monitor.daily_loss == pytest.approx(349.04)
    assert _on_disk(state_path) == {"date": "2026-09-21", "daily_loss": 349.04}


# ─────────────────────────────────────────────────────────────
# Vanlig dag uten datoskifte: uendret oppførsel
# ─────────────────────────────────────────────────────────────


def test_same_day_behaviour_is_unchanged(
    monitor: SafetyMonitor,
    clock: FakeClock,
    state_path: Path,
    cfg: DailyLossConfig,
    rollovers: list[tuple[date, date]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("INFO", logger="bedrock.bot.safety"):
        monitor.add_loss(1200.0)
        assert monitor.reset_daily_loss_if_new_day() is False
        clock.set(BEFORE_SLEEP + timedelta(minutes=30))  # samme UTC-dato
        monitor.add_loss(900.0)
        assert monitor.daily_loss == 2100.0
        assert monitor.daily_loss_exceeded(BALANCE, cfg) is True

        monitor.adjust_loss(-300.0)  # ekte deal var mindre enn estimatet
        assert monitor.daily_loss == 1800.0
        assert monitor.daily_loss_exceeded(BALANCE, cfg) is False

        monitor.adjust_loss(0.0)  # ingen endring
        monitor.add_loss(-5.0)  # ignoreres med advarsel
        assert monitor.daily_loss == 1800.0

        monitor.adjust_loss(-5000.0)  # klamp
        assert monitor.daily_loss == 0.0
        monitor.add_loss(10.0)
        assert monitor.reset_daily_loss_if_new_day() is False

    assert monitor.daily_loss == 10.0
    assert monitor.daily_loss_date == DAY_0
    assert _on_disk(state_path) == {"date": "2026-09-20", "daily_loss": 10.0}
    assert rollovers == []
    assert _reset_lines(caplog) == []


def test_candle_loop_at_midnight_still_resets_and_reports(
    monitor: SafetyMonitor,
    clock: FakeClock,
    state_path: Path,
    rollovers: list[tuple[date, date]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Boten er våken over midnatt (det vanlige): candle-løkka oppdager
    datoskiftet selv, nullstiller gårsdagens tap og får True én gang."""
    monitor.add_loss(2100.0)
    clock.set(datetime(2026, 9, 21, 0, 0, 0, tzinfo=timezone.utc))
    with caplog.at_level("INFO", logger="bedrock.bot.safety"):
        assert monitor.reset_daily_loss_if_new_day() is True
        assert monitor.reset_daily_loss_if_new_day() is False

    assert monitor.daily_loss == 0.0
    assert monitor.daily_loss_date == DAY_1
    assert _on_disk(state_path) == {"date": "2026-09-21", "daily_loss": 0.0}
    assert rollovers == [(DAY_0, DAY_1)]
    assert _reset_lines(caplog) == ["[RESET] Daglig tap nullstilt for 2026-09-21"]

    # Tap senere samme dag legges oppå, uten ny rullering
    monitor.add_loss(400.0)
    monitor.add_loss(100.0)
    assert monitor.daily_loss == 500.0
    assert rollovers == [(DAY_0, DAY_1)]


def test_ignored_input_after_midnight_leaves_rollover_to_next_caller(
    monitor: SafetyMonitor,
    clock: FakeClock,
    state_path: Path,
    rollovers: list[tuple[date, date]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Negativt add_loss og adjust_loss(0) er fortsatt rene no-ops; neste
    kall ruller datoen som vanlig."""
    monitor.add_loss(700.0)
    clock.set(WAKE_UP)
    with caplog.at_level("INFO", logger="bedrock.bot.safety"):
        monitor.add_loss(-5.0)
        monitor.adjust_loss(0.0)

    # Ingenting ble bokført, så ingenting er rullet: telleren står urørt
    assert (monitor.daily_loss_date, monitor.daily_loss) == (DAY_0, 700.0)
    assert _on_disk(state_path) == {"date": "2026-09-20", "daily_loss": 700.0}
    assert rollovers == []
    assert _reset_lines(caplog) == []

    assert monitor.reset_daily_loss_if_new_day() is True
    assert monitor.daily_loss == 0.0
    assert monitor.daily_loss_date == DAY_1
    assert monitor.reset_daily_loss_if_new_day() is False
    assert rollovers == [(DAY_0, DAY_1)]


# ─────────────────────────────────────────────────────────────
# Datoskiftet følger UTC-datoen, ikke lokal dato
# ─────────────────────────────────────────────────────────────


def test_date_change_follows_utc_date_not_local_date(
    clock: FakeClock,
    state_path: Path,
    rollovers: list[tuple[date, date]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fra kl. 22:00 UTC er det neste dato på botens maskin (norsk
    sommertid). Telleren følger UTC-datoen: ingenting rulles før
    UTC-midnatt, uansett om det er add_loss, adjust_loss eller
    candle-løkka som spør."""
    clock.set(datetime(2026, 9, 20, 21, 59, tzinfo=timezone.utc))  # 23:59 lokal tid
    m = SafetyMonitor(
        state_path=state_path, on_rollover=lambda prev, new: rollovers.append((prev, new))
    )
    m.add_loss(700.0)
    assert m.daily_loss_date == DAY_0

    with caplog.at_level("INFO", logger="bedrock.bot.safety"):
        clock.set(datetime(2026, 9, 20, 22, 0, tzinfo=timezone.utc))  # 00:00 lokal tid, 21. sep
        assert m.reset_daily_loss_if_new_day() is False
        m.add_loss(100.0)
        m.adjust_loss(-50.0)
        assert (m.daily_loss_date, m.daily_loss) == (DAY_0, 750.0)

        clock.set(datetime(2026, 9, 20, 23, 59, 59, tzinfo=timezone.utc))
        m.add_loss(50.0)
        assert m.reset_daily_loss_if_new_day() is False
        assert (m.daily_loss_date, m.daily_loss) == (DAY_0, 800.0)
        assert _on_disk(state_path) == {"date": "2026-09-20", "daily_loss": 800.0}
        assert rollovers == []
        assert _reset_lines(caplog) == []

        clock.set(datetime(2026, 9, 21, 0, 0, 0, tzinfo=timezone.utc))  # UTC-midnatt
        m.add_loss(25.0)

    assert (m.daily_loss_date, m.daily_loss) == (DAY_1, 25.0)
    assert rollovers == [(DAY_0, DAY_1)]
    assert _reset_lines(caplog) == ["[RESET] Daglig tap nullstilt for 2026-09-21"]
    assert m.reset_daily_loss_if_new_day() is True


# ─────────────────────────────────────────────────────────────
# Flere datoskifter på rad, og klokke stilt bakover
# ─────────────────────────────────────────────────────────────


def test_several_date_changes_in_a_row(
    monitor: SafetyMonitor,
    clock: FakeClock,
    state_path: Path,
    rollovers: list[tuple[date, date]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("INFO", logger="bedrock.bot.safety"):
        monitor.add_loss(100.0)  # 20. sep

        # 21. sep: add_loss oppdager skiftet
        clock.set(WAKE_UP)
        monitor.add_loss(200.0)
        assert (monitor.daily_loss_date, monitor.daily_loss) == (DAY_1, 200.0)
        assert monitor.reset_daily_loss_if_new_day() is True
        assert monitor.reset_daily_loss_if_new_day() is False

        # 22. sep: adjust_loss oppdager skiftet
        clock.set(datetime(2026, 9, 22, 3, 0, tzinfo=timezone.utc))
        monitor.adjust_loss(50.0)
        assert (monitor.daily_loss_date, monitor.daily_loss) == (DAY_2, 50.0)
        assert monitor.reset_daily_loss_if_new_day() is True
        assert monitor.reset_daily_loss_if_new_day() is False

        # 23. sep: candle-løkka oppdager skiftet selv
        clock.set(datetime(2026, 9, 23, 0, 0, tzinfo=timezone.utc))
        assert monitor.reset_daily_loss_if_new_day() is True
        assert (monitor.daily_loss_date, monitor.daily_loss) == (date(2026, 9, 23), 0.0)
        assert monitor.reset_daily_loss_if_new_day() is False

        # 26. sep: maskinen har sovet tre døgn — ett skifte, ikke tre
        clock.set(datetime(2026, 9, 26, 7, 15, tzinfo=timezone.utc))
        monitor.add_loss(75.0)
        assert (monitor.daily_loss_date, monitor.daily_loss) == (date(2026, 9, 26), 75.0)
        assert monitor.reset_daily_loss_if_new_day() is True
        assert monitor.reset_daily_loss_if_new_day() is False

    assert rollovers == [
        (DAY_0, DAY_1),
        (DAY_1, DAY_2),
        (DAY_2, date(2026, 9, 23)),
        (date(2026, 9, 23), date(2026, 9, 26)),
    ]
    assert _reset_lines(caplog) == [
        "[RESET] Daglig tap nullstilt for 2026-09-21",
        "[RESET] Daglig tap nullstilt for 2026-09-22",
        "[RESET] Daglig tap nullstilt for 2026-09-23",
        "[RESET] Daglig tap nullstilt for 2026-09-26",
    ]
    assert _on_disk(state_path) == {"date": "2026-09-26", "daily_loss": 75.0}


def test_two_date_changes_between_candles_are_reported_once(
    monitor: SafetyMonitor, clock: FakeClock, rollovers: list[tuple[date, date]]
) -> None:
    """To datoskifter uten candle imellom (tap bokført begge dager):
    candle-løkka får True én gang, og bare siste dags tap står."""
    clock.set(WAKE_UP)
    monitor.add_loss(200.0)
    clock.set(datetime(2026, 9, 22, 5, 0, tzinfo=timezone.utc))
    monitor.add_loss(300.0)

    assert monitor.reset_daily_loss_if_new_day() is True
    assert monitor.reset_daily_loss_if_new_day() is False
    assert (monitor.daily_loss_date, monitor.daily_loss) == (DAY_2, 300.0)
    assert rollovers == [(DAY_0, DAY_1), (DAY_1, DAY_2)]


def test_clock_set_backwards_does_not_reset_or_crash(
    clock: FakeClock,
    state_path: Path,
    rollovers: list[tuple[date, date]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Klokka stilles bakover til en dato eldre enn tellerens: ingen
    nullstilling, ingen callback, ingen krasj. Telleren ruller først
    når klokka passerer tellerens dato."""
    clock.set(WAKE_UP)
    m = SafetyMonitor(
        state_path=state_path, on_rollover=lambda prev, new: rollovers.append((prev, new))
    )
    m.add_loss(500.0)
    assert m.daily_loss_date == DAY_1

    with caplog.at_level("INFO", logger="bedrock.bot.safety"):
        clock.set(datetime(2026, 9, 20, 23, 0, tzinfo=timezone.utc))  # bakover over midnatt
        m.add_loss(100.0)
        m.adjust_loss(-50.0)
        assert m.reset_daily_loss_if_new_day() is False
        assert (m.daily_loss_date, m.daily_loss) == (DAY_1, 550.0)

        clock.set(datetime(2026, 9, 21, 23, 59, tzinfo=timezone.utc))  # tilbake på tellerens dato
        m.add_loss(10.0)
        assert m.reset_daily_loss_if_new_day() is False
        assert (m.daily_loss_date, m.daily_loss) == (DAY_1, 560.0)
        assert rollovers == []
        assert _reset_lines(caplog) == []

        clock.set(datetime(2026, 9, 22, 0, 0, tzinfo=timezone.utc))
        assert m.reset_daily_loss_if_new_day() is True
        assert (m.daily_loss_date, m.daily_loss) == (DAY_2, 0.0)

    assert rollovers == [(DAY_1, DAY_2)]
    assert _on_disk(state_path) == {"date": "2026-09-22", "daily_loss": 0.0}


def test_clock_set_backwards_after_add_loss_rolled_keeps_loss(
    monitor: SafetyMonitor, clock: FakeClock, rollovers: list[tuple[date, date]]
) -> None:
    """add_loss ruller til ny dato, så stilles klokka tilbake over
    midnatt (NTP-justering): tapet står, og candle-løkka får fortsatt
    beskjed om den nye datoen én gang."""
    clock.set(datetime(2026, 9, 21, 0, 0, 3, tzinfo=timezone.utc))
    monitor.add_loss(2100.0)
    clock.set(datetime(2026, 9, 20, 23, 59, 58, tzinfo=timezone.utc))

    assert monitor.reset_daily_loss_if_new_day() is True
    assert monitor.reset_daily_loss_if_new_day() is False
    assert (monitor.daily_loss_date, monitor.daily_loss) == (DAY_1, 2100.0)

    clock.set(datetime(2026, 9, 21, 0, 0, 10, tzinfo=timezone.utc))
    monitor.add_loss(50.0)
    assert monitor.reset_daily_loss_if_new_day() is False
    assert (monitor.daily_loss_date, monitor.daily_loss) == (DAY_1, 2150.0)
    assert rollovers == [(DAY_0, DAY_1)]


# ─────────────────────────────────────────────────────────────
# Restart: formatet på disk er uendret
# ─────────────────────────────────────────────────────────────


def test_restart_same_utc_date_after_wakeup_loads_the_loss(
    monitor: SafetyMonitor, clock: FakeClock, state_path: Path, cfg: DailyLossConfig
) -> None:
    """Boten restarter etter oppvåkning, før første candle: tapet som ble
    bokført etter midnatt skal lastes (fila har dagens dato)."""
    clock.set(WAKE_UP)
    monitor.add_loss(2100.0)
    assert set(_on_disk(state_path)) == {"date", "daily_loss"}  # formatet er uendret

    clock.set(WAKE_UP + timedelta(minutes=1))
    restarted = SafetyMonitor(state_path=state_path)
    assert restarted.daily_loss == 2100.0
    assert restarted.daily_loss_date == DAY_1
    assert restarted.daily_loss_exceeded(BALANCE, cfg) is True
    # Ny prosess har ingen ny dato å melde, og rører ikke tapet
    assert restarted.reset_daily_loss_if_new_day() is False
    assert restarted.daily_loss == 2100.0


def test_restart_late_evening_utc_loads_the_loss_although_local_date_is_tomorrow(
    monitor: SafetyMonitor, clock: FakeClock, state_path: Path, cfg: DailyLossConfig
) -> None:
    """Restart kl. 22:50 UTC — 00:50 lokal tid, altså neste dato på botens
    maskin. Fila har dagens UTC-dato, så tapet skal lastes og stå."""
    monitor.add_loss(2100.0)  # kl. 22:45 UTC
    assert _on_disk(state_path) == {"date": "2026-09-20", "daily_loss": 2100.0}

    clock.set(BEFORE_SLEEP + timedelta(minutes=5))
    restarted = SafetyMonitor(state_path=state_path)
    assert (restarted.daily_loss_date, restarted.daily_loss) == (DAY_0, 2100.0)
    assert restarted.daily_loss_exceeded(BALANCE, cfg) is True
    assert restarted.reset_daily_loss_if_new_day() is False
    assert restarted.daily_loss == 2100.0


def test_restart_with_yesterdays_file_gives_zero(
    monitor: SafetyMonitor, clock: FakeClock, state_path: Path
) -> None:
    monitor.add_loss(2100.0)  # 20. sep
    assert _on_disk(state_path) == {"date": "2026-09-20", "daily_loss": 2100.0}

    clock.set(WAKE_UP)
    restarted = SafetyMonitor(state_path=state_path)
    assert restarted.daily_loss == 0.0
    assert restarted.daily_loss_date == DAY_1
    assert restarted.reset_daily_loss_if_new_day() is False

    restarted.add_loss(50.0)
    assert restarted.daily_loss == 50.0
    assert _on_disk(state_path) == {"date": "2026-09-21", "daily_loss": 50.0}


# ─────────────────────────────────────────────────────────────
# Tallene fra historikken
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("before_sleep", "wake_up", "losses", "balance"),
    [
        pytest.param(
            datetime(2026, 9, 20, 22, 45, tzinfo=timezone.utc),
            datetime(2026, 9, 21, 16, 28, tzinfo=timezone.utc),
            (3398.40, 3376.69, 2411.92, 1416.00),
            481_750.0,  # grense ca. 9 635
            id="2026-09-21",
        ),
        pytest.param(
            datetime(2026, 10, 14, 22, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 15, 4, 31, tzinfo=timezone.utc),
            (7985.17, 2243.65),
            433_650.0,  # grense ca. 8 673
            id="2026-10-15",
        ),
    ],
)
def test_wakeup_losses_from_history_survive_the_first_candle(
    before_sleep: datetime,
    wake_up: datetime,
    losses: tuple[float, ...],
    balance: float,
    clock: FakeClock,
    state_path: Path,
    cfg: DailyLossConfig,
) -> None:
    """21. sep og 15. okt 2026: lost-close-tapene ble bokført ved
    oppvåkning og passerte grensen. Første candle etterpå skal ikke
    slette dem."""
    clock.set(before_sleep)
    m = SafetyMonitor(state_path=state_path)

    clock.set(wake_up)
    for loss in losses:
        m.add_loss(loss)
    total = sum(losses)
    assert m.daily_loss == pytest.approx(total)
    assert m.daily_loss_date == wake_up.date()
    assert m.daily_loss_exceeded(balance, cfg) is True

    clock.set(wake_up + timedelta(minutes=2))  # første 15m-candle
    assert m.reset_daily_loss_if_new_day() is True
    assert m.daily_loss == pytest.approx(total)
    assert m.daily_loss_exceeded(balance, cfg) is True

    for minutes in (17, 32, 47):  # resten av døgnet: fortsatt låst
        clock.set(wake_up + timedelta(minutes=minutes))
        assert m.reset_daily_loss_if_new_day() is False
        assert m.daily_loss_exceeded(balance, cfg) is True
