"""Logisk test: daglig tapsgrense holder etter søvn over UTC-midnatt.

Gitt at boten lever mens maskinen sover over UTC-midnatt, og megleren
stopper ut en posisjon i mellomtiden: når maskinen våkner, bokfører
reconcile tapet (estimert fra prisen nå). Er tapet over dagsgrensen,
skal første 15-minutters candle etterpå IKKE åpne noe nytt — ingen
ALERT og ingen ordre — og «Grense passert» skal stå i loggen.

Før rettingen la `SafetyMonitor.add_loss` tapet på gårsdagens teller,
og candle-løkkas `reset_daily_loss_if_new_day()` slettet det straks
etterpå (21. sep og 15. okt 2026: 6 og 3 handler åpnet etter at grensen
var passert).

Ekte `EntryEngine`, `ExitEngine` og `SafetyMonitor`; megleren er en
`MagicMock`, og klokka i `bot.safety`, `bot.entry` og `bot.exit` er
falsk. Naiv `now()` gir lokal tid (UTC+2), så døgnskiftet testes mot
UTC-datoen og ikke lokal dato. USD-konto, saldo 100 000 → dagsgrense
2 % = 2000.
"""

from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bedrock.bot import entry as entry_mod
from bedrock.bot import exit as exit_mod
from bedrock.bot import safety as safety_mod
from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.entry import EntryEngine
from bedrock.bot.exit import ExitEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import Candle, TradePhase, TradeState

# Tirsdag kveld → onsdag ettermiddag (ingen helge- eller mandagsvakter).
BEFORE_SLEEP = datetime(2026, 9, 22, 22, 45, tzinfo=timezone.utc)
WAKE_UP = datetime(2026, 9, 23, 16, 28, tzinfo=timezone.utc)
FIRST_CANDLE = datetime(2026, 9, 23, 16, 30, tzinfo=timezone.utc)
NEXT_CANDLE = datetime(2026, 9, 23, 16, 45, tzinfo=timezone.utc)
WAKE_DAY = date(2026, 9, 23)

EURUSD = 1  # ferskt kjøpssignal i sonen etter oppvåkning
GOLD = 2  # posisjonen megleren stopper ut mens maskinen sover
SILVER = 3  # posisjon megleren stopper ut mens boten er våken

GOLD_POS = 42
SILVER_POS = 41
GOLD_SIGNAL = "gold-buy-swing"
SILVER_SIGNAL = "silver-buy-swing"
EUR_SIGNAL = "eur-buy-swing"

BALANCE = 100_000.0  # dagsgrense 2 % = 2000

# Botens maskin går på norsk tid: sommertid i september (UTC+2). Kl. 22:45
# UTC, siste candle før søvnen, er det alt neste dato lokalt.
LOCAL_UTC_OFFSET = timedelta(hours=2)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def set(self, now: datetime) -> None:
        self.now = now


@dataclass
class Bot:
    client: MagicMock
    safety: SafetyMonitor
    entry: EntryEngine
    exit: ExitEngine
    active_states: list[TradeState]
    clock: FakeClock
    state_path: Path
    config: ReloadableConfig


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Én felles falsk klokke for safety, entry og exit."""
    fake = FakeClock(BEFORE_SLEEP)

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            if tz is not None:
                return fake.now.astimezone(tz)
            # Naiv now() er lokal tid, ikke UTC. Kode som regner dato fra
            # den, får feil dato mellom kl. 22:00 og 24:00 UTC.
            return (fake.now + LOCAL_UTC_OFFSET).replace(tzinfo=None)

    for mod in (safety_mod, entry_mod, exit_mod):
        monkeypatch.setattr(mod, "datetime", _FakeDatetime)
    return fake


def _make_client() -> MagicMock:
    """Falsk megler: eksponerer det EntryEngine/ExitEngine leser."""
    stub = MagicMock()
    stub.symbol_map = {"EURUSD": EURUSD, "GOLD": GOLD, "SILVER": SILVER}
    stub.last_bid = {EURUSD: 1.0799, GOLD: 2600.0, SILVER: 30.00}
    stub.last_ask = {EURUSD: 1.0801, GOLD: 2600.5, SILVER: 30.03}
    stub.symbol_info = {
        EURUSD: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000},
        GOLD: {"lot_size": 10_000, "min_volume": 100, "step_volume": 100},
        SILVER: {"lot_size": 500_000, "min_volume": 5000, "step_volume": 5000},
    }
    stub.symbol_price_digits = {EURUSD: 5, GOLD: 2, SILVER: 3}
    stub.symbol_digits = {EURUSD: 5, GOLD: 2, SILVER: 3}
    stub.symbol_pip = {}
    stub.spread_history = {
        EURUSD: deque([0.0002] * 15, maxlen=20),
        GOLD: deque([0.5] * 15, maxlen=20),
        SILVER: deque([0.03] * 15, maxlen=20),
    }
    stub.price_feed_sids = {}
    stub.account_balance = BALANCE
    return stub


def _open_log_entry(signal_id: str, instrument: str, position_id: int, entry: float) -> dict:
    return {
        "timestamp": "2026-09-21 10:00 timezone.utc",
        "closed_at": None,
        "result": None,
        "exit_reason": None,
        "signal": {
            "id": signal_id,
            "instrument": instrument,
            "direction": "BUY",
            "entry": entry,
            "horizon": "SWING",
            "position_id": position_id,
        },
    }


def _gold_position() -> TradeState:
    """GOLD kjøp 80 oz @ 2600, SL 2580 (−1R = −1600)."""
    return TradeState(
        signal_id=GOLD_SIGNAL,
        symbol_id=GOLD,
        instrument="GOLD",
        direction="buy",
        entry_price=2600.0,
        stop_price=2580.0,
        t1_price=2660.0,
        full_volume=8000,
        remaining_volume=8000,
        position_id=GOLD_POS,
        phase=TradePhase.IN_TRADE,
        horizon="SWING",
    )


def _silver_position() -> TradeState:
    return TradeState(
        signal_id=SILVER_SIGNAL,
        symbol_id=SILVER,
        instrument="SILVER",
        direction="buy",
        entry_price=30.00,
        stop_price=29.50,
        t1_price=31.50,
        full_volume=500_000,
        remaining_volume=500_000,
        position_id=SILVER_POS,
        phase=TradePhase.IN_TRADE,
        horizon="SWING",
    )


def _start_bot(tmp_path: Path, clock: FakeClock, *, positions: list[TradeState]) -> Bot:
    """Start «prosessen»: ekte motorer rundt en falsk megler. Loggen får
    én åpen linje per posisjon hvis den ikke finnes fra før (restart)."""
    cfg = BotConfig().reloadable
    cfg.sizing.account_currency = "USD"  # USD-konto → quote→konto-kurs 1.0 uten USDNOK-feed
    client = _make_client()
    log_path = tmp_path / "signal_log.json"
    state_path = tmp_path / "daily_loss_state.json"
    if not log_path.exists():
        entries = [
            _open_log_entry(s.signal_id, s.instrument, s.position_id or 0, s.entry_price)
            for s in positions
        ]
        log_path.write_text(json.dumps({"entries": entries}), encoding="utf-8")

    active_states: list[TradeState] = list(positions)
    safety = SafetyMonitor(state_path=state_path)
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=cfg,
        active_states=active_states,
        stats_path=tmp_path / "stats.json",
        trade_log_path=log_path,
    )
    entry.on_symbols_ready(client)
    exit_engine = ExitEngine(
        client=client,
        safety=safety,
        config=cfg,
        active_states=active_states,
        entry=entry,
        trade_log_path=log_path,
    )
    entry.set_manage_open_positions(exit_engine.manage_open_positions)

    # Indikatorer slik at bekreftelsen gir 3/3 på EURUSD-candelen under
    entry.ema9[EURUSD] = [1.0800, 1.0805]
    entry.atr14[EURUSD] = [0.0010]
    entry.atr14_5m[EURUSD] = 0.0010
    return Bot(
        client=client,
        safety=safety,
        entry=entry,
        exit=exit_engine,
        active_states=active_states,
        clock=clock,
        state_path=state_path,
        config=cfg,
    )


def _publish_eurusd_signal(bot: Bot) -> None:
    """Fersk signal-batch med et EURUSD-kjøp som ligger i entry-sonen."""
    signal = {
        "id": EUR_SIGNAL,
        "instrument": "EURUSD",
        "direction": "buy",
        "status": "watchlist",
        "alert_level": 1.0800,
        "stop": 1.0780,
        "t1": 1.0860,
        "entry_zone": [1.0795, 1.0805],
        "horizon": "SWING",
        "grade": "A",
        "horizon_config": {},
    }
    bot.entry.on_signals(
        {
            "signals": [signal],
            "global_state": {},
            "rules": {},
            "signals_generated_at": bot.clock.now.isoformat(),
        }
    )


def _close_eurusd_candle(bot: Bot, when: datetime) -> None:
    """Lukket 15m-candle på EURUSD som bekrefter kjøpet (3/3)."""
    bot.clock.set(when)
    bot.entry._on_candle_closed(
        EURUSD,
        Candle(open=1.0802, high=1.0807, low=1.0800, close=1.0807, volume=1, timestamp=when),
    )


def _broker_position(state: TradeState) -> MagicMock:
    """Posisjonen slik megleren lister den i reconcile-svaret."""
    pos = MagicMock()
    pos.positionId = state.position_id
    pos.HasField = lambda fld: fld == "tradeData"
    pos.tradeData.label = f"SE-{state.signal_id}"
    pos.tradeData.symbolId = state.symbol_id
    pos.tradeData.tradeSide = 1 if state.direction == "buy" else 2
    pos.tradeData.volume = state.remaining_volume
    pos.stopLoss = state.stop_price
    pos.takeProfit = state.t1_price
    pos.price = state.entry_price
    return pos


def _reconcile_without(
    bot: Bot, *, gold_bid: float, still_open: tuple[TradeState, ...] = ()
) -> None:
    """Oppvåkning: GOLD er borte hos megler (bare `still_open` står igjen).
    Estimatet for GOLD regnes fra `gold_bid` (80 oz × (bid − 2600))."""
    bot.client.last_bid[GOLD] = gold_bid
    bot.client.last_ask[GOLD] = gold_bid + 0.5
    res = MagicMock()
    res.position = [_broker_position(s) for s in still_open]
    bot.exit.on_reconcile(res)


def _server_close_event(
    *, position_id: int, label: str, gross_cents: int, exec_price: float, closed_volume: int
) -> MagicMock:
    """Execution-event slik cTrader sender ved server-SL (posisjon CLOSED)."""
    event = MagicMock()
    event.executionType = 3  # ORDER_FILLED
    event.HasField = lambda fld: fld in {"deal", "position"}
    event.deal = MagicMock()
    event.deal.HasField = lambda fld: fld == "closePositionDetail"
    event.deal.dealId = 555
    event.deal.positionId = position_id
    event.deal.dealStatus = 2
    event.deal.moneyDigits = 2
    event.deal.commission = 0
    event.deal.executionPrice = exec_price
    event.deal.closePositionDetail.grossProfit = gross_cents
    event.deal.closePositionDetail.swap = 0
    event.deal.closePositionDetail.commission = 0
    event.deal.closePositionDetail.closedVolume = closed_volume
    event.position = MagicMock()
    event.position.positionId = position_id
    event.position.positionStatus = 2  # POSITION_STATUS_CLOSED
    event.position.HasField = lambda fld: fld == "tradeData"
    event.position.tradeData.label = label
    return event


def _opening_deal(*, position_id: int, volume: int, price: float, when: datetime) -> MagicMock:
    deal = MagicMock()
    deal.HasField.return_value = False
    deal.dealId = 9000
    deal.positionId = position_id
    deal.volume = volume
    deal.filledVolume = volume
    deal.executionPrice = price
    deal.executionTimestamp = int(when.timestamp() * 1000)
    return deal


def _closing_deal(
    *, position_id: int, volume: int, gross_cents: int, price: float, when: datetime
) -> MagicMock:
    deal = MagicMock()
    deal.HasField.side_effect = lambda name: name == "closePositionDetail"
    deal.dealId = 9001
    deal.positionId = position_id
    deal.volume = volume
    deal.filledVolume = volume
    deal.executionPrice = price
    deal.executionTimestamp = int(when.timestamp() * 1000)
    deal.moneyDigits = 2
    deal.closePositionDetail.moneyDigits = 2
    deal.closePositionDetail.grossProfit = gross_cents
    deal.closePositionDetail.swap = 0
    deal.closePositionDetail.commission = 0
    deal.closePositionDetail.closedVolume = volume
    return deal


def _answer_deal_lookup(bot: Bot, position_id: int, deals: list[MagicMock]) -> None:
    """Megleren svarer på deal-oppslaget boten sendte for posisjonen."""
    calls = [
        c for c in bot.client.request_position_deals.call_args_list if c.args[0] == position_id
    ]
    assert calls, f"boten ba ikke om deals for posisjon {position_id}"
    calls[-1].args[3](position_id, deals)


def _lines(caplog: pytest.LogCaptureFixture, needle: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


def _limit_hits(caplog: pytest.LogCaptureFixture) -> list[str]:
    """«Grense passert»-linjene fra entry.py, kortet ned til tallene."""
    return [m.split(" — ")[0] for m in _lines(caplog, "Grense passert")]


def _eur_states(bot: Bot) -> list[TradeState]:
    return [s for s in bot.active_states if s.signal_id == EUR_SIGNAL]


@pytest.fixture(autouse=True)
def _capture_bot_log(caplog: pytest.LogCaptureFixture) -> None:
    for name in ("bedrock.bot.safety", "bedrock.bot.entry", "bedrock.bot.exit"):
        caplog.set_level(logging.INFO, logger=name)


# ─────────────────────────────────────────────────────────────
# Hovedscenariet
# ─────────────────────────────────────────────────────────────


def test_loss_booked_at_wakeup_blocks_new_entries_for_the_rest_of_the_day(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Maskinen sover over UTC-midnatt. Ved oppvåkning er GOLD borte hos
    megler, og estimatet (−2400) er over grensen (2000). Første candle
    etterpå skal ikke gi ALERT eller ordre, og «Grense passert» logges."""
    bot = _start_bot(tmp_path, clock, positions=[_gold_position()])

    # Tirsdag 22:45 UTC: siste candle før lokket lukkes — ingenting å gjøre
    _publish_eurusd_signal(bot)
    bot.client.last_ask[EURUSD] = 1.0850  # utenfor sonen før søvnen
    _close_eurusd_candle(bot, BEFORE_SLEEP)
    assert _lines(caplog, "[ALERT]") == []
    assert bot.safety.daily_loss == 0.0
    # 22:45 UTC er 00:45 onsdag lokal tid — døgnet skifter først ved UTC-midnatt
    assert _lines(caplog, "[RESET]") == []
    assert bot.safety.daily_loss_date == BEFORE_SLEEP.date()

    # Onsdag 16:28 UTC: oppvåkning. Megleren har stoppet ut GOLD.
    clock.set(WAKE_UP)
    _reconcile_without(bot, gold_bid=2570.0)  # 80 oz × −30 = −2400

    assert [s.signal_id for s in bot.active_states] == []
    assert bot.safety.daily_loss == pytest.approx(2400.0)
    assert bot.safety.daily_loss_exceeded(BALANCE, bot.config.daily_loss) is True

    # Onsdag 16:30 UTC: første candle. Ferskt EURUSD-signal ligger i sonen.
    bot.client.last_ask[EURUSD] = 1.0801
    clock.set(FIRST_CANDLE)
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, FIRST_CANDLE)

    # Grensen holder: ingen ALERT, ingen ordre, og sperren står i loggen
    assert _lines(caplog, "[ALERT]") == []
    assert _eur_states(bot) == []
    bot.client.send_new_order.assert_not_called()
    assert _limit_hits(caplog) == ["[DAGLIG TAP] Grense passert (2400 ≥ 2000)"]
    # Tapet står på dagens teller — ikke slettet av candle-løkka
    assert bot.safety.daily_loss == pytest.approx(2400.0)
    assert bot.safety.daily_loss_date == WAKE_DAY
    assert bot.safety.daily_loss_exceeded(BALANCE, bot.config.daily_loss) is True
    assert json.loads(bot.state_path.read_text()) == {"date": "2026-09-23", "daily_loss": 2400.0}
    assert _lines(caplog, "[RESET]") == ["[RESET] Daglig tap nullstilt for 2026-09-23"]

    # Resten av døgnet: fortsatt sperret, og «Grense passert» gjentas ikke
    for minutes in (15, 30, 45):
        _close_eurusd_candle(bot, FIRST_CANDLE + timedelta(minutes=minutes))
    assert _lines(caplog, "[ALERT]") == []
    bot.client.send_new_order.assert_not_called()
    assert len(_limit_hits(caplog)) == 1
    assert len(_lines(caplog, "[RESET]")) == 1

    # Neste UTC-døgn: ny dag, sperren slipper
    next_day = datetime(2026, 9, 24, 0, 0, tzinfo=timezone.utc)
    clock.set(next_day)
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, next_day)
    assert bot.safety.daily_loss == 0.0
    assert len(_lines(caplog, "[ALERT]")) == 1
    bot.client.send_new_order.assert_called_once()


def test_loss_under_the_limit_at_wakeup_is_kept_but_does_not_block(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Kontroll: samme oppvåkning, men tapet (−800) er under grensen.
    Da skal signalet handles som vanlig — og tapet skal stå på dagens
    teller, så senere tap samme døgn legges oppå."""
    bot = _start_bot(tmp_path, clock, positions=[_gold_position()])

    clock.set(WAKE_UP)
    _reconcile_without(bot, gold_bid=2590.0)  # 80 oz × −10 = −800
    assert bot.safety.daily_loss == pytest.approx(800.0)

    clock.set(FIRST_CANDLE)
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, FIRST_CANDLE)

    assert len(_lines(caplog, "[ALERT]")) == 1
    bot.client.send_new_order.assert_called_once()
    assert bot.client.send_new_order.call_args.kwargs["label"] == f"SE-{EUR_SIGNAL}"
    assert _limit_hits(caplog) == []
    assert bot.safety.daily_loss == pytest.approx(800.0)
    assert bot.safety.daily_loss_date == WAKE_DAY


def test_wakeup_loss_and_later_loss_the_same_day_add_up_to_the_limit(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Tapet ved oppvåkning (−800) er under grensen, men skal telle med
    resten av døgnet: når megleren senere stopper ut SILVER (−1300), er
    summen 2100 over grensen, og neste signal skal avvises."""
    silver = _silver_position()
    bot = _start_bot(tmp_path, clock, positions=[silver, _gold_position()])

    clock.set(WAKE_UP)
    _reconcile_without(bot, gold_bid=2590.0, still_open=(silver,))  # GOLD −800
    assert [s.signal_id for s in bot.active_states] == [SILVER_SIGNAL]
    assert bot.safety.daily_loss == pytest.approx(800.0)

    # 16:30 UTC: første candle etter oppvåkning — ingen signaler i sonen
    _close_eurusd_candle(bot, FIRST_CANDLE)
    assert _lines(caplog, "[ALERT]") == []

    # 17:10 UTC: megleren stopper ut SILVER, −1300 (ekte deal)
    clock.set(datetime(2026, 9, 23, 17, 10, tzinfo=timezone.utc))
    bot.exit.on_execution(
        _server_close_event(
            position_id=SILVER_POS,
            label=f"SE-{SILVER_SIGNAL}",
            gross_cents=-130_000,
            exec_price=29.74,
            closed_volume=500_000,
        )
    )
    assert bot.active_states == []

    # 17:15 UTC: ferskt EURUSD-signal i sonen
    when = datetime(2026, 9, 23, 17, 15, tzinfo=timezone.utc)
    clock.set(when)
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, when)

    assert _lines(caplog, "[ALERT]") == []
    bot.client.send_new_order.assert_not_called()
    assert _limit_hits(caplog) == ["[DAGLIG TAP] Grense passert (2100 ≥ 2000)"]
    assert bot.safety.daily_loss == pytest.approx(2100.0)
    assert bot.safety.daily_loss_date == WAKE_DAY


# ─────────────────────────────────────────────────────────────
# Fellen: dagen etter en tapsdag
# ─────────────────────────────────────────────────────────────


def test_grense_passert_is_logged_again_the_day_after_a_loss_day(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Grensen ble passert kvelden før (flagget for «Grense passert» er
    satt). Etter søvn over midnatt bokføres et nytt tap over grensen.
    Dagens teller skal bare ha dagens tap, og «Grense passert» skal
    logges på nytt for den nye dagen."""
    bot = _start_bot(tmp_path, clock, positions=[_silver_position(), _gold_position()])

    # Tirsdag 20:00 UTC: megleren stopper ut SILVER, −2500 (ekte deal)
    clock.set(datetime(2026, 9, 22, 20, 0, tzinfo=timezone.utc))
    bot.exit.on_execution(
        _server_close_event(
            position_id=SILVER_POS,
            label=f"SE-{SILVER_SIGNAL}",
            gross_cents=-250_000,
            exec_price=29.50,
            closed_volume=500_000,
        )
    )
    assert bot.safety.daily_loss == pytest.approx(2500.0)

    # Tirsdag 20:15 og 22:45 UTC: sperret, «Grense passert» én gang
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, datetime(2026, 9, 22, 20, 15, tzinfo=timezone.utc))
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, BEFORE_SLEEP)
    assert _limit_hits(caplog) == ["[DAGLIG TAP] Grense passert (2500 ≥ 2000)"]

    # Onsdag 16:28 UTC: oppvåkning, GOLD er borte (−2400 estimert)
    clock.set(WAKE_UP)
    _reconcile_without(bot, gold_bid=2570.0)
    assert bot.safety.daily_loss == pytest.approx(2400.0)  # ikke 4900
    assert bot.safety.daily_loss_date == WAKE_DAY

    # Onsdag 16:30 UTC: første candle
    clock.set(FIRST_CANDLE)
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, FIRST_CANDLE)

    assert _lines(caplog, "[ALERT]") == []
    bot.client.send_new_order.assert_not_called()
    assert _limit_hits(caplog) == [
        "[DAGLIG TAP] Grense passert (2500 ≥ 2000)",
        "[DAGLIG TAP] Grense passert (2400 ≥ 2000)",
    ]
    # Rekkefølgen i loggen: nullstilt for ny dato FØR tapet legges til
    assert _lines(caplog, "[RESET]") == ["[RESET] Daglig tap nullstilt for 2026-09-23"]
    messages = [r.getMessage() for r in caplog.records]
    reset_at = next(i for i, m in enumerate(messages) if "[RESET]" in m)
    booked_at = next(i for i, m in enumerate(messages) if "Akkumulert: 2400" in m)
    assert reset_at < booked_at


# ─────────────────────────────────────────────────────────────
# Estimatet rettes med ekte deal
# ─────────────────────────────────────────────────────────────


def test_real_deal_under_the_limit_reopens_trading_after_wakeup(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Estimatet ved oppvåkning (−2400, pris nå) er større enn det
    megleren faktisk tok (−1600 på SL kl. 03:17 UTC samme døgn). Sperren
    holder til den ekte dealen kommer; da rettes telleren til 1600, og
    neste candle kan handle igjen."""
    bot = _start_bot(tmp_path, clock, positions=[_gold_position()])

    clock.set(WAKE_UP)
    _reconcile_without(bot, gold_bid=2570.0)
    clock.set(FIRST_CANDLE)
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, FIRST_CANDLE)
    assert _lines(caplog, "[ALERT]") == []
    bot.client.send_new_order.assert_not_called()
    assert len(_limit_hits(caplog)) == 1

    # 16:31 UTC: megleren svarer med posisjonens deals (åpning + ekte lukking)
    clock.set(FIRST_CANDLE + timedelta(minutes=1))
    _answer_deal_lookup(
        bot,
        GOLD_POS,
        [
            _opening_deal(
                position_id=GOLD_POS,
                volume=8000,
                price=2600.0,
                when=datetime(2026, 9, 21, 10, 0, tzinfo=timezone.utc),
            ),
            _closing_deal(
                position_id=GOLD_POS,
                volume=8000,
                gross_cents=-160_000,
                price=2580.0,
                when=datetime(2026, 9, 23, 3, 17, tzinfo=timezone.utc),
            ),
        ],
    )
    assert bot.safety.daily_loss == pytest.approx(1600.0)
    assert bot.safety.daily_loss_date == WAKE_DAY
    assert bot.safety.daily_loss_exceeded(BALANCE, bot.config.daily_loss) is False

    # 16:45 UTC: neste candle — under grensen, signalet handles
    clock.set(NEXT_CANDLE)
    _publish_eurusd_signal(bot)
    _close_eurusd_candle(bot, NEXT_CANDLE)
    assert len(_lines(caplog, "[ALERT]")) == 1
    bot.client.send_new_order.assert_called_once()
    assert bot.safety.daily_loss == pytest.approx(1600.0)


# ─────────────────────────────────────────────────────────────
# Restart etter oppvåkning
# ─────────────────────────────────────────────────────────────


def test_restart_between_wakeup_and_first_candle_keeps_the_block(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Prosessen restarter etter at tapet er bokført, før første candle.
    Tapet ligger på disk med dagens dato og skal lastes — sperren holder."""
    bot = _start_bot(tmp_path, clock, positions=[_gold_position()])
    clock.set(WAKE_UP)
    _reconcile_without(bot, gold_bid=2570.0)
    assert json.loads(bot.state_path.read_text()) == {"date": "2026-09-23", "daily_loss": 2400.0}

    clock.set(WAKE_UP + timedelta(minutes=1))
    restarted = _start_bot(tmp_path, clock, positions=[])
    assert restarted.safety.daily_loss == pytest.approx(2400.0)

    clock.set(FIRST_CANDLE)
    _publish_eurusd_signal(restarted)
    _close_eurusd_candle(restarted, FIRST_CANDLE)

    assert _lines(caplog, "[ALERT]") == []
    restarted.client.send_new_order.assert_not_called()
    assert len(_limit_hits(caplog)) == 1
    assert restarted.safety.daily_loss == pytest.approx(2400.0)
