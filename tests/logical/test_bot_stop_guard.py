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
"""

# pyright: reportAttributeAccessIssue=false

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOASpotEvent

from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.ctrader_client import M15_PERIOD
from bedrock.bot.state import Candle
from tests.logical.bot_rig import (
    ATR,
    ENTRY,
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
FIRST_QUARTER = 30_000_000  # minutter siden 1970


@pytest.fixture
def config() -> ReloadableConfig:
    cfg = BotConfig().reloadable
    cfg.sizing.account_currency = "USD"
    return cfg


@pytest.fixture(params=["buy", "sell"], ids=["kjøp", "salg"])
def bot(request: pytest.FixtureRequest, config: ReloadableConfig, tmp_path: Path) -> Bot:
    return Bot(Broker(request.param), config, tmp_path)


def _spot(bot: Bot, seen: list[float], quarter: int) -> None:
    """En kursmelding når candlen har vært innom `seen`. Den siste er kursen
    nå. Baren har bunn og topp så langt, men ikke close."""
    bot.quote(seen[-1])
    broker = bot.broker
    assert not (broker.stop and broker.has_passed(broker.stop)), "megleren ville lukket selv"
    bot.receive()
    event = ProtoOASpotEvent()
    event.ctidTraderAccountId, event.symbolId = 1, SID
    bar = event.trendbar.add()
    bar.volume, bar.period, bar.utcTimestampInMinutes = 1, M15_PERIOD, quarter
    bar.low = round(min(seen) * 1e5)
    bar.deltaHigh = round((max(seen) - min(seen)) * 1e5)
    bot.entry.on_spot(event)
    bot.receive()


def _prices(bot: Bot, start: float, *pips: float) -> list[float]:
    """Kursene `pips` forbi nivået `start`, speilet for et salg."""
    return [round(bot.level(start + distance * PIP), 5) for distance in pips]


def _candle(bot: Bot, start: float, *pips: float) -> None:
    """En candle som går innom `pips` forbi `start` i rekkefølge. Den lukker når
    første kurs i neste kvarter kommer, og den er lik den siste."""
    quarter = bot.entry.candle_buffers[SID].current_ts or FIRST_QUARTER
    path = _prices(bot, start, *pips)
    for i in range(len(path)):
        _spot(bot, path[: i + 1], quarter)
    _spot(bot, path[-1:], quarter + 15)


def _lose_the_stop(bot: Bot) -> None:
    """Megleren mangler stoppen, og tar ikke imot en ny. Boten vet det ikke."""
    bot.broker.stop, bot.broker.trailing, bot.broker.refuse_amends = 0.0, False, True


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

    _candle(bot, start, 5, 0, 20, 40, 60, 55)

    assert bot.broker.stop == pytest.approx(bot.stop_behind(start + 60 * PIP, TRAIL))
    assert (bot.broker.sales, bot.broker.volume) == before
    assert len(bot.states) == 1
    if bot.broker.direction == "buy":
        (message,) = _uses_price_now(caplog)
        assert f"innom {start:.5f}, forbi stoppen {bot.broker.stop:.5f}" in message
        assert f"Regner fra kursen nå, {bot.broker.bid:.5f}" in message
    else:  # bunnen er den beste kursen for et salg, og aldri nær stoppen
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

    _candle(bot, ENTRY, start, low, start, high, high - 3)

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

    _candle(bot, T1, 5, 0, 20, 40, 60, 55)

    assert (bot.broker.sales, bot.broker.volume) == ([HALF], HALF)


def test_kill_switch_still_closes_when_the_guard_does_not(bot: Bot) -> None:
    """Vakten lar posisjonen stå, men brukeren har bedt boten lukke den."""
    take_t1(bot)
    bot.wait()
    bot.state.kill_switch = True

    _candle(bot, T1, 5, 0, 20, 40, 60, 55)

    assert bot.broker.volume == 0
    assert bot.line()["exit_reason"] == "KILL"


def test_candle_of_another_symbol_does_not_move_the_remembered_stop(bot: Bot) -> None:
    """Et annet instrument lukker sin candle etter at megleren har hevet stoppen
    her. Forventet: stoppen fra da candlen her begynte, gjelder fortsatt."""
    take_t1(bot)
    bot.wait()
    path = _prices(bot, T1, 5, 0, 20, 40, 60, 55)
    for i in range(len(path)):
        _spot(bot, path[: i + 1], FIRST_QUARTER)

    other = Candle(1.0, 1.0, 1.0, 1.0, 1, datetime.now(timezone.utc))
    bot.exit.manage_open_positions(SID + 1, other)
    _spot(bot, path[-1:], FIRST_QUARTER + 15)

    assert bot.broker.volume == HALF


@pytest.mark.parametrize(("low", "high"), [(-50, 60), (-95, 90)])
def test_makro_near_its_entry_is_not_sold_as_a_geo_spike_either(
    bot: Bot, low: float, high: float
) -> None:
    """MAKRO trailes fra start. Bunnen er under inngangen, og stoppen heves
    forbi den. Forventet: når vakten lar posisjonen stå, selger ikke
    krisevakten den rett etter på grunn av den samme bunnen."""
    bot.open("MAKRO")

    _candle(bot, ENTRY, 0, low, 0, high, high - 5)

    stop = bot.stop_behind(ENTRY + high * PIP, bot.broker.distance)
    assert bot.broker.stop == pytest.approx(stop)
    assert (bot.broker.sales, bot.broker.volume) == ([], VOLUME)


def test_stop_tightened_by_hand_is_not_taken_as_passed(bot: Bot) -> None:
    """Brukeren hever stoppen til 10 pips bak kursen. Tidligere i candlen var
    kursen dårligere enn det. Forventet: posisjonen står."""
    take_t1(bot)
    bot.wait()
    path = _prices(bot, T1, 0, 30)
    _spot(bot, path, FIRST_QUARTER)

    bot.broker.stop = bot.level(T1 + 20 * PIP)
    bot.broker.distance = abs(bot.broker.exit_price - bot.broker.stop)
    bot.reconcile()
    _spot(bot, path[-1:], FIRST_QUARTER + 15)

    assert bot.state.stop_price == pytest.approx(bot.level(T1 + 20 * PIP))
    assert bot.broker.volume == HALF


def test_low_from_before_a_restart_does_not_close_the_position(bot: Bot) -> None:
    """Den første baren etter en omstart har bunnen fra hele kvarteret, også fra
    før boten startet. Megleren hevet stoppen forbi den imens."""
    take_t1(bot)
    bot.wait()
    path = _prices(bot, T1, 0, 60, 55)
    for bid in path:
        bot.broker.move(bid)
    fresh = bot.restart()

    _spot(fresh, path, FIRST_QUARTER)
    _spot(fresh, path[-1:], FIRST_QUARTER + 15)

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
    _lose_the_stop(bot)

    _candle(bot, STOP, -5, -10, -8)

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
    igjen. Et salg merker det ikke, for bunnen er den beste kursen for det."""
    bot.open()
    _lose_the_stop(bot)
    for _ in range(candles_before):
        _candle(bot, ENTRY, 0, -30, -20)

    _candle(bot, STOP, 100 if candles_before == 0 else 80, 0, 5)

    is_buy = bot.broker.direction == "buy"
    assert bot.broker.volume == (0 if is_buy else VOLUME)
    assert bot.line()["exit_reason"] == ("SL-BREACH" if is_buy else None)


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
    lukker resten av et kjøp, slik megleren ville gjort. Et salg merker det
    ikke, for bunnen er den beste kursen for det."""
    bot.broker.lock_while_selling = True
    take_t1(bot)
    path = _prices(bot, T1 + 5 * PIP - TRAIL, 30, 0, 15)
    for i in range(len(path)):
        _spot(bot, path[: i + 1], FIRST_QUARTER)
    bot.wait()
    assert bot.broker.stop == pytest.approx(bot.state.trail_level)

    _spot(bot, path[-1:], FIRST_QUARTER + 15)

    is_buy = bot.broker.direction == "buy"
    assert bot.broker.volume == (0 if is_buy else HALF)
    assert bot.line()["exit_reason"] == ("SL-BREACH" if is_buy else None)


@pytest.mark.parametrize("pips_off", [1, 0], ids=["én pip unna", "på stoppen"])
def test_price_decides_until_the_bot_knows_the_stop_from_the_start(bot: Bot, pips_off: int) -> None:
    """Den første candlen etter en omstart: bunnen kan være eldre enn stoppen.
    Forventet: boten lukker bare når kursen er på stoppen. Et kjøp lukkes på
    bid, og et salg på ask, én pip over."""
    bot.open()
    bot = bot.restart()
    _lose_the_stop(bot)
    stop = bot.state.stop_price
    bid = stop + pips_off * PIP if bot.broker.direction == "buy" else stop - (1 + pips_off) * PIP

    bot.candle(stop, bid=round(bid, 5))

    assert bot.broker.volume == (VOLUME if pips_off else 0)
    assert bot.line()["exit_reason"] == (None if pips_off else "SL-BREACH")


def test_candle_alone_decides_when_the_price_is_unknown(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot.open()
    bot = bot.restart()
    _lose_the_stop(bot)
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
        _lose_the_stop(bot)
        state.stop_price = 0.0

    bot.candle(bot.level(ENTRY - 30 * PIP))

    assert bot.broker.volume == (VOLUME if has_stop else 0)
    assert bot.line()["exit_reason"] == (None if has_stop else "GEO-SPIKE")
