"""Logiske tester: vakten som lukker når megleren mangler stoppen (P0).

Megleren lukker selv når kursen når stoppen. Vakten er reserven, og ser på hver
candle som lukker. Barene megleren sender underveis mangler close, så boten
bruker bunnen av candlen. Megleren trailer stoppen opp etter kursen. Steg kursen
mer enn trail-avstanden i samme candle, sto stoppen over bunnen, og et kjøp ble
solgt mens kursen lå godt over den.

Nå husker boten stoppen fra da candlen begynte. Var candlen forbi den, lukker
boten som før. Er stoppen strammet siden, gjelder kursen nå i stedet for bunnen,
for vakten og for alle reglene etter den. Krisevakten (geo-spike) gjelder bare
posisjoner uten stopp.

Der veien gjennom candlen teller, bygges den av kursmeldinger slik megleren
sender dem. Ellers gir `Bot.candle` den en close direkte. I drift er bunnen den
beste kursen for et salg, så der merker vakten sjelden at kursen var på stoppen.

Med `candles.close: bid` ser vakten i stedet på hver kurs: bid for et kjøp og ask
for et salg. Testene kjøres med begge innstillingene, og de som bare gjelder den
ene, sier det (`LOW`, `BID`).
"""

# pyright: reportAttributeAccessIssue=false

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bedrock.bot.config import BotConfig, CandlesConfig, ReloadableConfig
from bedrock.bot.state import Candle, TradePhase
from tests.logical.bot_rig import (
    ATR,
    ENTRY,
    FIRST_QUARTER,
    PIP,
    SID,
    STOP,
    SWING_TRAIL,
    T1,
    VOLUME,
    Bot,
    Broker,
    take_t1,
)

TRAIL = SWING_TRAIL * ATR  # 35 pips
HALF = VOLUME // 2
LOW = pytest.mark.parametrize("candles", ["low"], indirect=True)
BID = pytest.mark.parametrize("candles", ["bid"], indirect=True)


@pytest.fixture
def config() -> ReloadableConfig:
    cfg = BotConfig().reloadable
    cfg.sizing.account_currency = "USD"
    return cfg


@pytest.fixture(params=["low", "bid"])
def candles(request: pytest.FixtureRequest) -> CandlesConfig:
    return CandlesConfig(close=request.param)


@pytest.fixture(params=["buy", "sell"], ids=["kjøp", "salg"])
def bot(
    request: pytest.FixtureRequest,
    config: ReloadableConfig,
    tmp_path: Path,
    candles: CandlesConfig,
) -> Bot:
    return Bot(Broker(request.param), config, tmp_path, candles)


def _uses_price_now(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Linjene der boten sier at den regner fra kursen nå, ikke fra candlen."""
    return [r.getMessage() for r in caplog.records if "[SL-VAKT]" in r.getMessage()]


# ─────────────────────────────────────────────────────────────
# Megleren har hevet stoppen etter bunnen
# ─────────────────────────────────────────────────────────────


def _swing_rest(bot: Bot) -> tuple[Bot, float]:
    take_t1(bot)
    return bot, T1


def _scalp_rest(bot: Bot) -> tuple[Bot, float]:
    bot.open("SCALP")
    bot.candle(bot.level(T1 + 5 * PIP))
    return bot, T1


def _swing_with_unknown_t1(bot: Bot) -> tuple[Bot, float]:
    """Boten kjenner ikke T1 etter en omstart, og trailer med en gang."""
    bot.open()
    bot.broker.target = 0.0
    bot.rewrite_line(lambda line: line["signal"].pop("t1"))
    fresh = bot.restart()
    fresh.candle(bot.level(ENTRY + 5 * PIP))
    return fresh, ENTRY


@pytest.mark.parametrize(
    "position",
    [_swing_rest, _scalp_rest, _swing_with_unknown_t1],
    ids=["SWING", "SCALP", "ukjent T1"],
)
def test_position_is_kept_when_the_stop_was_raised_after_the_low(
    bot: Bot, caplog: pytest.LogCaptureFixture, position: Callable[[Bot], tuple[Bot, float]]
) -> None:
    """Kursen er først innom bunnen og stiger så mer enn trail-avstanden, alt i
    samme candle. Forventet: megleren har hevet stoppen forbi bunnen, kursen er
    langt fra den, og boten lar posisjonen stå."""
    caplog.set_level(logging.INFO)
    bot, start = position(bot)
    bot.wait()
    before = (list(bot.broker.sales), bot.broker.volume)

    bot.play_candle(start, 5, 0, 20, 40, 60, 55)

    assert bot.broker.stop == pytest.approx(bot.stop_behind(start + 60 * PIP, TRAIL))
    assert (bot.broker.sales, bot.broker.volume) == before
    assert len(bot.states) == 1
    if bot.broker.direction == "buy" and bot.candles.close == "low":
        (message,) = _uses_price_now(caplog)
        assert f"innom {start:.5f}, forbi stoppen {bot.broker.stop:.5f}" in message
        assert f"Regner fra kursen nå, {bot.broker.bid:.5f}" in message
    else:  # bunnen er den beste kursen for et salg, og riktig close er den siste
        assert not _uses_price_now(caplog)


@pytest.mark.parametrize(("start", "low", "high"), [(80, 65, 95), (55, 45, 75)])
def test_scalp_past_its_time_is_kept_when_the_stop_was_raised_after_the_low(
    bot: Bot, start: float, low: float, high: float
) -> None:
    """SCALP der tiden er ute på vei mot T1. Den trailes med to tredeler av
    avstanden, så det skal mindre til. Under 50 % av veien selger tidsregelen:
    også den skal dømme etter kursen nå, ikke etter bunnen vakten avviste."""
    state = bot.open("SCALP")
    state.candles_since_entry = state.expiry_candles
    bot.candle(bot.level(ENTRY + start * PIP))
    bot.reconcile()

    bot.play_candle(ENTRY, start, low, start, high, high - 3)

    stop = bot.stop_behind(ENTRY + high * PIP, TRAIL * 2 / 3)
    assert bot.broker.stop == pytest.approx(round(stop, 5))
    assert (bot.broker.sales, bot.broker.volume) == ([], VOLUME)


def test_scalp_rest_is_not_sold_by_the_ema9_rule_either(bot: Bot) -> None:
    """Snittet ligger 3 pips forbi T1. Bunnen var under det, men kursen er langt
    over når candlen lukker. Forventet: resten står."""
    _scalp_rest(bot)
    bot.wait()
    assert bot.config.group_params["fx"].ema9_exit
    bot.entry.ema9[SID] = [bot.level(T1 + 3 * PIP)]

    bot.play_candle(T1, 5, 0, 20, 40, 60, 55)

    assert (bot.broker.sales, bot.broker.volume) == ([HALF], HALF)


def test_kill_switch_still_closes_when_the_guard_does_not(bot: Bot) -> None:
    """Vakten lar posisjonen stå, men brukeren har bedt boten lukke den."""
    take_t1(bot)
    bot.wait()
    bot.state.kill_switch = True

    bot.play_candle(T1, 5, 0, 20, 40, 60, 55)

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "KILL"


def test_candle_of_another_symbol_does_not_move_the_remembered_stop(bot: Bot) -> None:
    """Et annet instrument lukker sin candle etter at megleren har hevet stoppen
    her. Forventet: stoppen fra da candlen her begynte, gjelder fortsatt."""
    take_t1(bot)
    bot.wait()
    path = bot.prices(T1, 5, 0, 20, 40, 60, 55)
    for i in range(len(path)):
        bot.price_message(path[: i + 1], FIRST_QUARTER)

    other = Candle(1.0, 1.0, 1.0, 1.0, 1, datetime.now(timezone.utc))
    bot.exit.manage_open_positions(SID + 1, other)
    bot.price_message(path[-1:], FIRST_QUARTER + 15)

    assert bot.broker.volume == HALF


@pytest.mark.parametrize(("low", "high"), [(-50, 60), (-95, 90)])
def test_makro_near_its_entry_is_not_sold_as_a_geo_spike_either(
    bot: Bot, low: float, high: float
) -> None:
    """MAKRO trailes fra start. Bunnen er under inngangen, og stoppen heves
    forbi den. Forventet: når vakten lar posisjonen stå, selger ikke
    krisevakten den rett etter på grunn av den samme bunnen."""
    bot.open("MAKRO")

    bot.play_candle(ENTRY, 0, low, 0, high, high - 5)

    stop = bot.stop_behind(ENTRY + high * PIP, bot.broker.distance)
    assert bot.broker.stop == pytest.approx(stop)
    assert (bot.broker.sales, bot.broker.volume) == ([], VOLUME)


def test_stop_tightened_by_hand_is_not_taken_as_passed(bot: Bot) -> None:
    """Brukeren hever stoppen til 10 pips bak kursen. Tidligere i candlen var
    kursen dårligere enn det. Forventet: posisjonen står."""
    take_t1(bot)
    bot.wait()
    path = bot.prices(T1, 0, 30)
    bot.price_message(path, FIRST_QUARTER)

    bot.broker.stop = bot.level(T1 + 20 * PIP)
    bot.broker.distance = abs(bot.broker.exit_price - bot.broker.stop)
    bot.reconcile()
    bot.price_message(path[-1:], FIRST_QUARTER + 15)

    assert bot.state.stop_price == pytest.approx(bot.level(T1 + 20 * PIP))
    assert bot.broker.volume == HALF


def test_low_from_before_a_restart_does_not_close_the_position(bot: Bot) -> None:
    """Den første baren etter en omstart har bunnen fra hele kvarteret, også fra
    før boten startet. Megleren hevet stoppen forbi den imens."""
    take_t1(bot)
    bot.wait()
    path = bot.prices(T1, 0, 60, 55)
    for bid in path:
        bot.broker.move(bid)
    fresh = bot.restart()

    fresh.price_message(path, FIRST_QUARTER)
    fresh.price_message(path[-1:], FIRST_QUARTER + 15)

    assert fresh.state.stop_price == pytest.approx(bot.stop_behind(T1 + 60 * PIP, TRAIL))
    assert fresh.broker.volume == HALF


# ─────────────────────────────────────────────────────────────
# Megleren mangler stoppen: vakten gjør jobben
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("horizon", ["SCALP", "SWING", "MAKRO"])
def test_position_is_closed_when_the_price_is_past_a_stop_the_broker_lacks(
    bot: Bot, caplog: pytest.LogCaptureFixture, horizon: str
) -> None:
    """Forventet: boten lukker hele posisjonen når candlen lukker, og loggen
    sier hvorfor."""
    caplog.set_level(logging.INFO)
    bot.open(horizon)
    bot.lose_the_stop()

    bot.play_candle(STOP, -5, -10, -8)

    assert (bot.broker.sales, bot.broker.volume) == ([VOLUME], 0)
    assert bot.states == []
    assert bot.line()["exit_reason"] == "SL-BREACH"
    assert not _uses_price_now(caplog)


@pytest.mark.parametrize("candles_before", [0, 1], ids=["første candle", "neste candle"])
def test_position_is_closed_when_the_price_touched_the_stop_and_turned(
    bot: Bot, candles_before: int
) -> None:
    """Stoppen gjelder fra ordren ble fylt, så kursen har vært på den. Megleren
    ville ha lukket. Forventet: boten gjør det, selv om kursen er 5 pips unna
    igjen. Når close er low, merker et salg det ikke, for bunnen er den beste
    kursen for det."""
    bot.open()
    bot.lose_the_stop()
    for _ in range(candles_before):
        bot.play_candle(ENTRY, 0, -30, -20)

    bot.play_candle(STOP, 100 if candles_before == 0 else 80, 0, 5)

    noticed = bot.broker.direction == "buy" or bot.candles.close == "bid"
    assert bot.broker.volume == (0 if noticed else VOLUME)
    assert bot.line()["exit_reason"] == ("SL-BREACH" if noticed else None)


@LOW
def test_stop_the_broker_refused_counts_from_the_next_candle(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fredag kveld strammer boten stoppen to ganger, og megleren avviser den
    begge ganger. Forventet: neste gang kursen er innom den siste, lukker boten."""
    friday = {"close_scalp": False, "tighten_sl": True}
    monkeypatch.setattr(bot.exit, "_weekend_action", lambda: friday)
    state = bot.open()
    state.atr_d1 = 20 * PIP
    bot.broker.refuse_amends = True
    bot.candle(bot.level(ENTRY))
    first = state.stop_price
    bot.candle(bot.level(ENTRY + 20 * PIP))
    assert abs(state.stop_price - first) == pytest.approx(20 * PIP)
    assert bot.broker.stop == pytest.approx(bot.level(STOP))

    bot.candle(state.stop_price, bid=bot.level(ENTRY + 10 * PIP))

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "SL-BREACH"


@LOW
def test_break_even_the_broker_refused_counts_from_the_next_candle(bot: Bot) -> None:
    """Etter T1 er break-even strammere enn trailen, og megleren avviser begge.
    Det skjedde med SILVER 22. des 2026. Forventet: neste gang kursen er innom
    break-even, lukker boten resten."""
    state = bot.open()
    bot.set_atr(4 * ATR)
    bot.broker.refuse_amends = True
    bot.candle(bot.level(T1 + 5 * PIP))
    break_even = state.stop_price
    assert bot.broker.volume == HALF
    assert abs(break_even - ENTRY) < 20 * PIP
    assert bot.broker.stop == pytest.approx(bot.level(STOP))

    bot.candle(break_even, bid=bot.level(ENTRY + 30 * PIP))

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "SL-BREACH"


def test_trail_the_broker_refused_counts_from_the_next_candle(bot: Bot) -> None:
    """T1 er solgt, og megleren avviser stoppene mens salget er underveis.
    Kursen er innom trailen før boten får sendt den på nytt. Forventet: boten
    lukker resten, slik megleren ville gjort. Når close er low, merker et salg
    det ikke, for bunnen er den beste kursen for det."""
    bot.broker.lock_while_selling = True
    take_t1(bot)
    path = bot.prices(T1 + 5 * PIP - TRAIL, 30, 0, 15)
    for i in range(len(path)):
        bot.price_message(path[: i + 1], FIRST_QUARTER)
    bot.wait()
    assert bot.broker.stop == pytest.approx(bot.state.trail_level)

    bot.price_message(path[-1:], FIRST_QUARTER + 15)

    noticed = bot.broker.direction == "buy" or bot.candles.close == "bid"
    assert bot.broker.volume == (0 if noticed else HALF)
    assert bot.line()["exit_reason"] == ("SL-BREACH" if noticed else None)


@LOW
@pytest.mark.parametrize("pips_off", [1, 0], ids=["én pip unna", "på stoppen"])
def test_price_decides_until_the_bot_knows_the_stop_from_the_start(bot: Bot, pips_off: int) -> None:
    """Den første candlen etter en omstart: bunnen kan være eldre enn stoppen.
    Forventet: boten lukker bare når kursen er på stoppen. Et kjøp lukkes på
    bid, og et salg på ask, én pip over."""
    bot.open()
    bot = bot.restart()
    bot.lose_the_stop()
    stop = bot.state.stop_price
    bid = stop + pips_off * PIP if bot.broker.direction == "buy" else stop - (1 + pips_off) * PIP

    bot.candle(stop, bid=round(bid, 5))

    assert bot.broker.volume == (VOLUME if pips_off else 0)
    assert bot.line()["exit_reason"] == (None if pips_off else "SL-BREACH")


@LOW
def test_candle_alone_decides_when_the_price_is_unknown(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot.open()
    bot = bot.restart()
    bot.lose_the_stop()
    monkeypatch.setattr(bot, "quote", lambda _bid: None)
    bot.client.last_bid.clear()
    bot.client.last_ask.clear()

    bot.candle(bot.level(STOP))

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "SL-BREACH"


@pytest.mark.parametrize("has_stop", [True, False], ids=["med stopp", "uten stopp"])
def test_geo_spike_only_closes_a_position_without_a_stop(bot: Bot, has_stop: bool) -> None:
    """Kursen går 30 pips mot posisjonen, tre ganger ATR. Forventet: en stopp
    100 pips unna gjelder. Uten stopp lukker krisevakten."""
    state = bot.open()
    if not has_stop:
        bot.lose_the_stop()
        state.stop_price = 0.0

    bot.candle(bot.level(ENTRY - 30 * PIP))

    assert bot.broker.volume == (VOLUME if has_stop else 0)
    assert bot.line()["exit_reason"] == (None if has_stop else "GEO-SPIKE")


# ─────────────────────────────────────────────────────────────
# `close: bid`: vakten ser på hver kurs
# ─────────────────────────────────────────────────────────────


@BID
def test_stop_the_broker_refused_counts_at_once_when_each_price_is_checked(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fredag kveld avviser megleren den strammere stoppen. Kursen er innom den
    og snur. Forventet: boten lukker når candlen er ferdig."""
    friday = {"close_scalp": False, "tighten_sl": True}
    monkeypatch.setattr(bot.exit, "_weekend_action", lambda: friday)
    state = bot.open()
    state.atr_d1 = 20 * PIP
    bot.broker.refuse_amends = True
    bot.candle(bot.level(ENTRY))
    assert bot.broker.stop == pytest.approx(bot.level(STOP))

    bot.play_candle(bot.level(state.stop_price), 20, 0, 15)

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "SL-BREACH"


@BID
def test_break_even_the_broker_refused_counts_at_once_when_each_price_is_checked(bot: Bot) -> None:
    state = bot.open()
    bot.set_atr(4 * ATR)
    bot.broker.refuse_amends = True
    bot.candle(bot.level(T1 + 5 * PIP))
    assert bot.broker.volume == HALF

    bot.play_candle(bot.level(state.stop_price), 30, 0, 25)

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "SL-BREACH"


@BID
def test_price_that_only_comes_near_the_stop_keeps_the_position(bot: Bot) -> None:
    """Et salg lukkes på ask, én pip over bid. To pips unna er derfor nær nok til
    å skille de to."""
    bot.open()
    bot.lose_the_stop()

    bot.play_candle(STOP, 100, 2, 5)

    assert bot.broker.volume == VOLUME


@BID
def test_first_price_of_the_next_candle_does_not_close_the_one_before(bot: Bot) -> None:
    """Kursen når stoppen på candlens første kurs. Forventet: megleren får resten
    av den candlen på å lukke selv."""
    bot.open()
    bot.lose_the_stop()
    away, on_the_stop, back = bot.prices(STOP, 50, 0, 5)

    bot.price_message([away], FIRST_QUARTER)
    bot.price_message([on_the_stop], FIRST_QUARTER + 15)
    assert bot.broker.volume == VOLUME

    bot.price_message([back], FIRST_QUARTER + 30)
    assert bot.broker.volume == 0


@BID
def test_close_that_was_not_sent_is_tried_again_though_the_price_is_back(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot.open()
    bot.lose_the_stop()
    with monkeypatch.context() as offline:
        offline.setattr(bot.client, "close_position", lambda **_: None)
        bot.play_candle(STOP, 100, 0, 5)
    assert bot.broker.volume == VOLUME

    bot.play_candle(STOP, 40, 50, 60)

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "SL-BREACH"


@BID
@pytest.mark.parametrize(
    ("steps", "closes"), [(1, False), (100, True)], ids=["ett steg", "ti pips"]
)
def test_own_trail_tighter_than_the_brokers_stop(bot: Bot, steps: int, closes: bool) -> None:
    """Megleren har bekreftet stoppen, og botens trail står litt strammere. Ett
    prissteg er en avrunding, og megleren lukker på sin. Er den klart strammere,
    har megleren ikke fått den, og da er det boten som må lukke."""
    take_t1(bot)
    bot.wait()
    state = bot.state
    assert state.stop_confirmed
    tighter = 1 if bot.broker.direction == "buy" else -1
    state.trail_level = round(state.stop_price + tighter * steps * 1e-5, 5)
    # Bid når ask er på stoppen, for et salg.
    on_the_stop = state.trail_level - (0 if tighter > 0 else PIP)

    bot.play_candle(bot.level(round(on_the_stop, 5)), 20, 0, 20)

    assert bot.broker.volume == (0 if closes else HALF)


@LOW
def test_candle_past_the_trail_but_not_the_stop_is_a_trail_exit(bot: Bot) -> None:
    """Botens trail står ti pips strammere enn stoppen megleren har. Med `low`
    måler stoppvakten fortsatt mot stoppen, og trailen lukker for seg."""
    take_t1(bot)
    bot.wait()
    state = bot.state
    tighter = 10 * PIP if bot.broker.direction == "buy" else -10 * PIP
    state.trail_level = round(state.stop_price + tighter, 5)

    bot.candle(round(state.stop_price + tighter / 2, 5))

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "TRAIL"


@BID
def test_only_new_prices_count(bot: Bot) -> None:
    """Megleren sender siste kurs på nytt ved innlogging, også når markedet er
    stengt. Etter en omstart har boten glemt at kursen var på stoppen."""
    bot.open()
    bot.lose_the_stop()
    bot.price_message(bot.prices(STOP, 100, 0), FIRST_QUARTER)
    assert bot.state.stop_touched

    fresh = bot.restart()
    fresh.broker.quote_age = float("inf")
    fresh.price_message(bot.prices(STOP, 0), FIRST_QUARTER)
    assert not fresh.state.stop_touched

    fresh.broker.quote_age = 0.0
    fresh.price_message(bot.prices(STOP, 0), FIRST_QUARTER)
    assert fresh.state.stop_touched


@BID
def test_unknown_stop_and_other_symbols_are_never_touched(bot: Bot) -> None:
    """Kursen her er gammel og på stoppen. Så kommer det en kurs i et annet
    symbol."""
    state = bot.open()
    bot.client.last_bid[SID] = bot.client.last_ask[SID] = bot.level(STOP)
    bot.exit.check_stops(SID + 1)
    assert not state.stop_touched

    bot.lose_the_stop()
    state.stop_price = 0.0
    bot.play_candle(ENTRY, 0, -15, -5)

    assert not state.stop_touched
    assert bot.broker.volume == VOLUME


@BID
def test_order_that_is_not_filled_has_no_stop_to_touch(bot: Bot) -> None:
    state = bot.open()
    state.phase = TradePhase.AWAITING_CONFIRMATION

    bot.price_message(bot.prices(STOP, 100), FIRST_QUARTER)
    bot.client.last_bid[SID] = bot.client.last_ask[SID] = bot.level(STOP)
    bot.exit.check_stops(SID)

    assert not state.stop_touched


def test_guard_checks_each_price_also_when_nothing_is_recorded(
    config: ReloadableConfig, tmp_path: Path
) -> None:
    bot = Bot(Broker("sell"), config, tmp_path, CandlesConfig(close="bid", shadow=False))
    bot.open()
    bot.lose_the_stop()

    bot.play_candle(STOP, 100, 0, 5)

    assert bot.broker.volume == 0


# ─────────────────────────────────────────────────────────────
# Skygge: `close: low` styrer, og loggen sier hva `bid` ville gjort
# ─────────────────────────────────────────────────────────────


def _said(caplog: pytest.LogCaptureFixture, tag: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(tag)]


@pytest.mark.parametrize("shadow", [True, False], ids=["skygge", "av"])
def test_shadow_logs_what_the_new_guard_would_have_closed(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture, shadow: bool
) -> None:
    """Forventet: én linje da kursen kom på stoppen, med kursene, og én da
    candlen var ferdig og posisjonen fortsatt åpen."""
    caplog.set_level(logging.INFO)
    bot = Bot(Broker("sell"), config, tmp_path, CandlesConfig(close="low", shadow=shadow))
    bot.open()
    bot.lose_the_stop()

    bot.play_candle(STOP, 100, 0, -1, 5)
    bot.play_candle(STOP, 5, 30, 40)

    touched, still_open = _said(caplog, "[STOPP-KURS]"), _said(caplog, "[STOPP-SKYGGE]")
    assert (len(touched), len(still_open)) == ((1, 1) if shadow else (0, 0))
    assert bot.broker.volume == VOLUME
    if shadow:
        assert "på stoppen 1.09000 (sell, bid 1.09000, ask 1.09010)" in touched[0]


def test_shadow_shows_when_only_the_spread_was_at_the_stop(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Megleren har stoppen, men lar en spreadtopp gå. Bid var langt unna."""
    caplog.set_level(logging.INFO)
    bot = Bot(Broker("sell"), config, tmp_path, CandlesConfig(close="low"))
    take_t1(bot)
    bot.wait()
    assert bot.state.stop_confirmed

    bot.client.last_ask[SID] = bot.state.stop_price
    bot.exit.check_stops(SID)

    (line,) = _said(caplog, "[STOPP-KURS]")
    assert f"bid {bot.broker.bid:.5f}, ask {bot.state.stop_price:.5f}" in line


def test_failing_shadow_says_so_once_and_the_bot_goes_on(
    config: ReloadableConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Vakten kalles for hver kurs, så en feil som gjentar seg ville fylt loggen."""
    bot = Bot(Broker("buy"), config, tmp_path, CandlesConfig(close="low"))
    bot.open()
    bot.client.quote_age_sec = MagicMock(side_effect=RuntimeError)

    bot.play_candle(ENTRY, 0, 5, 10)
    bot.lose_the_stop()
    bot.play_candle(STOP, -5, -10)

    assert len(_said(caplog, "[STOPP-SKYGGE]")) == 1
    bot.client.quote_age_sec.assert_called_once()
    assert bot.line()["exit_reason"] == "SL-BREACH"
