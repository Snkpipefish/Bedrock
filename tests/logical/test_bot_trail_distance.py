"""Logiske tester: resten etter T1 trailes med avstanden signalet ber om.

Megleren trailer med avstanden stoppen hadde til kursen da den ble sendt. Før
sendte boten den samme stoppen på nytt på hver candle, også når kursen hadde
trukket seg tilbake. Da ble avstanden målt på nytt, kortere hver gang og aldri
lengre, og resten ble stoppet ut lenge før signalet ba om det. 9. november 2026
(OIL BRENT #17670201) hadde stoppen stått stille i 2,5 minutter. Den fulgte
kursen igjen fra sekundet boten sendte den.

Nå sendes stoppen bare når megleren ikke alt har den. Står break-even nærmere
kursen enn signalets avstand når T1 tas, trailer megleren med den avstanden.

Megleren i riggen måler avstanden slik den ekte ser ut til å gjøre
(`bot_rig.Broker`).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from bedrock.bot.config import BotConfig, ReloadableConfig
from bedrock.bot.state import TradeState
from tests.logical.bot_rig import (
    ATR,
    ENTRY,
    PIP,
    SENT,
    SID,
    STOP,
    SWING_TRAIL,
    T1,
    VOLUME,
    Bot,
    Broker,
    take_t1,
)

TRAIL = SWING_TRAIL * ATR


@pytest.fixture
def config() -> ReloadableConfig:
    cfg = BotConfig().reloadable
    cfg.sizing.account_currency = "USD"
    return cfg


@pytest.fixture(params=["buy", "sell"], ids=["kjøp", "salg"])
def bot(request: pytest.FixtureRequest, config: ReloadableConfig, tmp_path: Path) -> Bot:
    return Bot(Broker(request.param), config, tmp_path)


def _candles(bot: Bot, start: float, *pips: float) -> None:
    """Candler som lukker så mange pips forbi `start`, med den faste
    avstemmingen mellom hver, som i drift."""
    for distance in pips:
        bot.candle(bot.level(start + distance * PIP))
        bot.reconcile()
        bot.receive()


def _trailed_scalp(bot: Bot) -> TradeState:
    """En SCALP der tiden er ute, 80 % på vei mot T1. Den trailes med to
    tredeler av avstanden, og målet står."""
    state = bot.open("SCALP")
    state.candles_since_entry = state.expiry_candles
    _candles(bot, ENTRY, 80)
    assert (state.trail_active, state.t1_price_reached) == (True, False)
    return state


# ─────────────────────────────────────────────────────────────
# Resten etter T1
# ─────────────────────────────────────────────────────────────


def test_rest_keeps_the_distance_the_signal_asks_for(bot: Bot) -> None:
    """Kursen går fram og tilbake etter T1. Forventet: stoppen står hele tiden
    i signalets avstand fra den beste kursen."""
    take_t1(bot)
    bot.wait()

    for pips, best in [(20, 20), (0, 20), (15, 20), (-5, 20), (40, 40), (10, 40), (35, 40)]:
        _candles(bot, T1, pips)
        assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + best * PIP, TRAIL))

    assert bot.broker.volume == VOLUME // 2


def test_distance_is_never_shorter_than_the_signal_asks_for(bot: Bot) -> None:
    """Live-candles har close = low. Hver candle setter ny bunn og snur før den
    lukker, mens svingningene avtar litt. Regnet fra bunnen ble stoppen til et
    salg sendt noen prissteg strammere og avstanden målt fra kursen nå.
    Forventet: megleren trailer aldri med mindre enn signalets avstand."""
    bot.open()
    low = bot.level(T1 + 5 * PIP)

    for step, rebound in enumerate([6, 12, 20, 3, 15]):
        bot.set_atr(ATR - step * PIP / 10)
        bot.candle(low - step * 2 * PIP, bid=low + (rebound - step * 2) * PIP)
        bot.wait()
        bot.reconcile()

        assert bot.broker.distance >= SWING_TRAIL * (ATR - step * PIP / 10) - 1e-9

    assert bot.broker.volume == VOLUME // 2


def test_break_even_decides_the_distance_when_it_is_nearer(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Kort vei til T1, som for SILVER #17806440 22. desember 2026: break-even
    står nærmere kursen enn signalets avstand. Forventet: resten står ikke med
    mer tap enn break-even, og loggen viser begge avstandene."""
    caplog.set_level(logging.INFO)
    bot.set_atr(35 * PIP)
    take_t1(bot)

    # Break-even er entry pluss spread og en tidel av ATR.
    assert bot.broker.stop == pytest.approx(bot.level(ENTRY - PIP - 3.5 * PIP))
    (line,) = [r.getMessage() for r in caplog.records if "[TRAIL]" in r.getMessage()]
    assert line.endswith(f"(avstand {bot.broker.distance:.5f}, ønsket 0.01225).")


def test_nothing_is_sent_while_the_broker_has_the_stop(bot: Bot) -> None:
    take_t1(bot)
    bot.wait()
    before = list(bot.broker.amends)

    _candles(bot, T1, 5, 20, 0, 40, 10)

    assert bot.broker.amends == before


def test_tighter_stop_is_sent_once(bot: Bot, caplog: pytest.LogCaptureFixture) -> None:
    """Svingningene avtar, så signalets avstand blir kortere enn den megleren
    trailer med. Forventet: den nye stoppen sendes én gang, og megleren
    trailer videre med den nye avstanden. Loggen sier ikke at megleren har
    funnet på en strammere stopp selv."""
    caplog.set_level(logging.INFO)
    take_t1(bot)
    bot.wait()
    before = len(bot.broker.amends)
    caplog.clear()

    bot.set_atr(ATR / 2)
    _candles(bot, T1, 5, 0, 3)

    (sent,) = bot.broker.amends[before:]
    assert sent == {
        "stop": pytest.approx(bot.stop_behind(T1 + 5 * PIP, TRAIL / 2)),
        "target": None,
        "trailing": True,
    }
    (line,) = [r.getMessage() for r in caplog.records if "[TRAIL]" in r.getMessage()]
    assert line.endswith("med trailing, uten TP (avstand 0.00175, ønsket 0.00175).")
    assert "strammere stopp" not in caplog.text
    _candles(bot, T1, 30)
    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 30 * PIP, TRAIL / 2))


@pytest.mark.parametrize(("pips", "messages"), [(0.1, 0), (0.5, 1)], ids=["ett steg", "fem steg"])
def test_a_single_price_step_is_not_sent(bot: Bot, pips: float, messages: int) -> None:
    """Stoppen skal strammes ørlite. Forventet: ett prissteg kan være
    avrunding og sendes ikke, men litt mer enn det sendes."""
    take_t1(bot)
    bot.wait()
    before = len(bot.broker.amends)

    bot.set_atr(ATR - pips * PIP / SWING_TRAIL)
    bot.candle(bot.level(T1 + 5 * PIP))

    assert len(bot.broker.amends) == before + messages


def test_new_stop_is_not_sent_again_when_the_next_candle_comes_early(bot: Bot) -> None:
    """Med få kurser lukker en candle sent, og da kan den neste komme før den
    faste avstemmingen. Forventet: boten har spurt megleren imens, så stoppen
    sendes ikke på nytt når kursen har trukket seg tilbake."""
    take_t1(bot)
    bot.wait()
    bot.set_atr(ATR / 2)
    bot.candle(bot.level(T1 + 5 * PIP))
    before = (len(bot.broker.amends), bot.broker.distance)

    assert len(bot.wait()) == 1
    bot.candle(bot.level(T1 - 5 * PIP))

    assert (len(bot.broker.amends), bot.broker.distance) == before


def test_new_stop_the_broker_refused_is_sent_again_within_seconds(bot: Bot) -> None:
    """Megleren avviser den strammere stoppen. Forventet: boten oppdager det
    etter sekunder og sender den på nytt, uten å vente på neste candle."""
    take_t1(bot)
    bot.wait()
    bot.set_atr(ATR / 2)
    bot.broker.refuse_amends = True
    bot.candle(bot.level(T1 + 5 * PIP))
    bot.broker.refuse_amends = False

    bot.wait()

    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 5 * PIP, TRAIL / 2))
    assert bot.broker.trailing


def test_stop_the_broker_refused_is_sent_again_at_the_next_candle(bot: Bot) -> None:
    """Megleren avviste stoppen ved T1 og i alle nye forsøk. Forventet: neste
    candle sender den igjen."""
    bot.broker.refuse_amends = True
    take_t1(bot)
    bot.wait()
    bot.broker.refuse_amends = False

    bot.candle(bot.level(T1 + 5 * PIP))

    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 5 * PIP, TRAIL))
    assert (bot.broker.target, bot.broker.trailing) == (0.0, True)


def test_stop_lost_after_it_was_confirmed_is_sent_at_the_next_candle(bot: Bot) -> None:
    """Megleren hadde stoppen. Så løsnes den for hånd, og de nye forsøkene
    avvises. Forventet: neste candle sender den. Boten skal ikke tro at
    megleren fortsatt har den."""
    take_t1(bot)
    bot.wait()
    stop = bot.broker.stop
    bot.broker.stop, bot.broker.trailing = bot.level(STOP), False
    bot.broker.refuse_amends = True
    bot.reconcile()
    bot.receive()
    bot.wait()
    bot.broker.refuse_amends = False
    assert bot.broker.stop == pytest.approx(bot.level(STOP))

    bot.candle(bot.level(T1 + 5 * PIP))

    assert (bot.broker.stop, bot.broker.trailing) == (pytest.approx(stop), True)


def test_broker_is_asked_after_t1_also_without_any_atr(bot: Bot) -> None:
    """Like etter innlogging finnes ingen ATR, så ved T1 sendes bare break-even.
    Den avvises. Forventet: boten spør megleren likevel og sender den på nytt."""
    bot.open()
    bot.entry.atr14.clear()
    bot.entry.atr14_h1.clear()
    bot.broker.refuse_amends = True
    bot.candle(bot.level(T1 + 5 * PIP))
    bot.broker.refuse_amends = False

    bot.wait()

    assert bot.broker.stop == pytest.approx(bot.level(ENTRY - PIP))
    assert (bot.broker.target, bot.broker.trailing) == (0.0, True)


def test_log_says_when_the_stop_could_not_be_sent(
    bot: Bot, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Kontoen er ikke innlogget når den nye stoppen skal ut. Forventet: loggen
    sier det, og neste candle sender den."""
    caplog.set_level(logging.INFO)
    take_t1(bot)
    bot.wait()
    bot.set_atr(ATR / 2)
    monkeypatch.setattr(bot.client, "amend_sl_tp", lambda **_: None)
    caplog.clear()
    bot.candle(bot.level(T1 + 5 * PIP))
    assert "ble IKKE sendt til megler" in caplog.text
    assert not bot.broker.checks
    monkeypatch.setattr(bot.client, "amend_sl_tp", bot.broker.amend_sl_tp)

    bot.candle(bot.level(T1 + 5 * PIP))

    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 5 * PIP, TRAIL / 2))


def test_distance_survives_a_restart(bot: Bot) -> None:
    """Boten starter på nytt mens kursen har trukket seg tilbake. Forventet:
    ingenting sendes, så megleren beholder avstanden."""
    take_t1(bot)
    bot.wait()
    _candles(bot, T1, 40, 10)
    before = list(bot.broker.amends)

    fresh = bot.restart()
    _candles(fresh, T1, 12, 50)

    assert fresh.broker.amends == before
    assert fresh.broker.stop == pytest.approx(fresh.stop_behind(T1 + 50 * PIP, TRAIL))


def test_distance_survives_a_lost_connection(bot: Bot) -> None:
    """Megleren trailer videre mens boten er frakoblet, og kursen trekker seg
    tilbake før den er inne igjen. Forventet: boten overtar meglerens stopp og
    sender ingenting, heller ikke når en candle lukker før avstemmingen."""
    take_t1(bot)
    bot.wait()
    before = list(bot.broker.amends)
    bot.broker.move(bot.level(T1 + 50 * PIP))
    bot.log_in_again()

    _candles(bot, T1, 25)
    bot.set_atr(ATR)
    _candles(bot, T1, 20)

    assert bot.broker.amends == before
    trailed = bot.stop_behind(T1 + 50 * PIP, TRAIL)
    assert bot.broker.stop == pytest.approx(trailed)
    assert bot.state.stop_price == pytest.approx(trailed)


def test_weekend_stop_is_sent_and_then_left_alone(bot: Bot) -> None:
    """Fredag kveld er helge-stoppen strammere enn trailen. Forventet: den
    sendes med trailing, og candlene etter måler ikke avstanden på nytt."""
    bot.config.weekend.sl_atr_mult = 1.0
    bot.set_atr(80 * PIP)
    take_t1(bot)
    bot.wait()
    bot.exit._weekend_action = lambda: {"close_scalp": False, "tighten_sl": True}  # type: ignore[method-assign]
    _candles(bot, T1, 60)
    weekend = bot.level(T1 + 60 * PIP - bot.config.weekend.sl_atr_mult * 80 * PIP)
    assert (bot.broker.stop, bot.broker.trailing) == (pytest.approx(weekend), True)
    before = list(bot.broker.amends)

    _candles(bot, T1, 40, 55, 30)

    assert bot.broker.amends == before
    assert bot.broker.stop == pytest.approx(weekend)


def test_weekend_stop_the_broker_never_got_is_sent_again(bot: Bot) -> None:
    """Megleren avviser helge-stoppen. Forventet: boten regner den ikke som
    satt, og resten har den etter neste avstemming."""
    bot.config.weekend.sl_atr_mult = 1.0
    bot.set_atr(80 * PIP)
    take_t1(bot)
    bot.wait()
    bot.exit._weekend_action = lambda: {"close_scalp": False, "tighten_sl": True}  # type: ignore[method-assign]
    bot.broker.refuse_amends = True
    bot.candle(bot.level(T1 + 60 * PIP))
    assert not bot.state.stop_confirmed
    bot.broker.refuse_amends = False

    bot.reconcile()

    weekend = bot.level(T1 + 60 * PIP - bot.config.weekend.sl_atr_mult * 80 * PIP)
    assert bot.broker.stop == pytest.approx(weekend)


# ─────────────────────────────────────────────────────────────
# Stoppen er på plass, men megleren trailer den ikke
# ─────────────────────────────────────────────────────────────


def test_trailing_the_broker_refused_is_sent_again(bot: Bot) -> None:
    """Du har strammet stoppen og fjernet målet i cTrader. Megleren avviser
    endringen ved T1, men stoppen er alt strammere enn den boten ba om.
    Forventet: boten ser at trailingen mangler, og sender den på nytt."""
    bot.open()
    by_hand = bot.level(T1 - 10 * PIP)
    bot.broker.stop, bot.broker.target = by_hand, 0.0
    bot.broker.lock_while_selling = True
    bot.candle(bot.level(T1 + 5 * PIP))
    assert not bot.broker.trailing

    bot.wait()

    assert (bot.broker.stop, bot.broker.trailing) == (pytest.approx(by_hand), True)


def _sold_by_hand(bot: Bot) -> None:
    """Du selger halvparten og fjerner målet i cTrader mens boten er av. Når
    den starter, regner den T1 som solgt."""
    bot.open()
    bot.broker.sell(VOLUME // 2)
    bot.broker.target = 0.0


def test_rest_after_a_sale_by_hand_is_trailed_from_the_start(bot: Bot) -> None:
    """Forventet: megleren trailer resten med en gang, med stoppen som sto
    der, også om datamaskinen slås av før neste candle."""
    _sold_by_hand(bot)

    fresh = bot.restart()

    assert (fresh.broker.stop, fresh.broker.trailing) == (pytest.approx(fresh.level(STOP)), True)


@pytest.mark.parametrize("what", ["avvist", "tapt", "ikke sendt"])
def test_trailing_that_never_reached_the_broker_is_tried_again(
    bot: Bot, what: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Den ene endringen som slår på trailingen, slår ikke inn. 22. desember
    2026 (SILVER #17806440) kom det ikke engang en feilmelding. Forventet:
    boten ser at trailingen mangler ennå, og sender den igjen."""
    _sold_by_hand(bot)
    answer = {"avvist": bot.broker.amend_sl_tp, "tapt": lambda **_: SENT, "ikke sendt": None}[what]
    with monkeypatch.context() as broken:
        broken.setattr(bot.broker, "amend_sl_tp", answer or (lambda **_: None))
        bot.broker.refuse_amends = what == "avvist"
        fresh = bot.restart()
        fresh.receive()
        if what == "ikke sendt":  # teller ikke som forsøk
            fresh.reconcile()
    fresh.client.amend_sl_tp = bot.broker.amend_sl_tp
    bot.broker.refuse_amends = False
    assert not fresh.broker.trailing

    fresh.reconcile()

    assert fresh.broker.trailing


@pytest.mark.parametrize("restart", [False, True], ids=["samme prosess", "etter omstart"])
def test_trailing_turned_off_by_hand_is_turned_on_again(bot: Bot, restart: bool) -> None:
    """Megleren har svart at den trailer resten. Så slås trailingen av i
    cTrader, to ganger. Forventet: neste avstemming slår den på igjen med den
    samme stoppen, også når det er den første etter en omstart."""
    take_t1(bot)
    bot.wait()
    stop = bot.broker.stop

    for _ in range(2):
        bot.broker.trailing = False
        if restart:
            bot = bot.restart()
        else:
            bot.reconcile()
        bot.wait()

        assert (bot.broker.stop, bot.broker.trailing) == (pytest.approx(stop), True)


def test_the_answer_about_trailing_counts_again_after_a_yes(bot: Bot) -> None:
    """Megleren svarte nei, og boten godtok det. Så svarer den ja, og til slutt
    slås trailingen av i cTrader. Forventet: det siste neiet er ekte, så
    trailingen slås på igjen."""
    bot.broker.denies_trailing = True
    take_t1(bot)
    bot.wait()
    bot.broker.denies_trailing = False
    bot.reconcile()
    before = len(bot.broker.amends)

    bot.broker.trailing = False
    bot.reconcile()

    assert len(bot.broker.amends) == before + 1
    assert bot.broker.trailing


def test_broker_that_denies_trailing_costs_two_extra_messages(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Megleren svarer at den ikke trailer, selv om den gjør det. Forventet:
    stoppen sendes to ganger til sekunder etter T1, og ikke mer. Ellers ville
    avstanden krympet hver gang. Loggen viser svaret."""
    caplog.set_level(logging.INFO)
    bot.broker.denies_trailing = True
    take_t1(bot)
    before = len(bot.broker.amends)
    bot.wait()
    assert len(bot.broker.amends) == before + 2
    first, second, last = [m for r in caplog.records if "[T1-STOPP]" in (m := r.getMessage())]
    assert "trailing: nei. Resten" in first and first.endswith("(forsøk 1).")
    assert second.endswith("(forsøk 2).")
    assert last.endswith("(trailing ifølge megler: nei).")

    _candles(bot, T1, 40, 10, 20, 50, 30)

    assert len(bot.broker.amends) == before + 2
    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 50 * PIP, TRAIL))


def test_extra_messages_when_trailing_is_denied_follow_the_setting(bot: Bot) -> None:
    bot.config.t1_check.trailing_attempts = 1
    bot.broker.denies_trailing = True
    take_t1(bot)
    before = len(bot.broker.amends)

    bot.wait()

    assert len(bot.broker.amends) == before + 1


# ─────────────────────────────────────────────────────────────
# ATR på 1 time mangler
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("restart", [False, True], ids=["brudd", "omstart"])
def test_swing_rest_waits_for_the_hourly_atr(bot: Bot, restart: bool) -> None:
    """Rett etter innlogging er bare ATR på 15 minutter lastet, og den er
    omtrent halvparten. Forventet: stoppen strammes ikke med den. Megleren
    trailer videre, og boten tar over når time-ATR er på plass."""
    take_t1(bot)
    bot.wait()
    if restart:
        bot = bot.restart()
    else:
        bot.log_in_again()
        bot.reconcile()
    bot.entry.atr14[SID], bot.entry.atr14_h1[SID] = [ATR / 2], []
    before = list(bot.broker.amends)

    _candles(bot, T1, 10, 4)
    assert bot.broker.amends == before
    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 10 * PIP, TRAIL))

    bot.set_atr(ATR / 2)
    _candles(bot, T1, 4)
    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 4 * PIP, TRAIL / 2))


def test_rest_gets_a_trail_at_t1_even_when_the_hourly_atr_is_missing(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Time-ATR mangler når T1 tas. Forventet: ATR på 15 minutter brukes, for
    uten den ville resten bare fått break-even. Loggen sier fra."""
    bot.entry.atr14_h1[SID] = []

    take_t1(bot)

    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 5 * PIP, TRAIL))
    assert caplog.text.count("time-ATR mangler") == 1


# ─────────────────────────────────────────────────────────────
# Posisjoner boten trailer uten at T1 er solgt
# ─────────────────────────────────────────────────────────────


def test_scalp_trailed_before_t1_keeps_the_distance_and_the_target(bot: Bot) -> None:
    _trailed_scalp(bot)
    before = list(bot.broker.amends)

    _candles(bot, ENTRY, 85, 70, 82, 68)

    assert bot.broker.amends == before
    assert bot.broker.stop == pytest.approx(
        bot.stop_behind(ENTRY + 85 * PIP, TRAIL * 2 / 3), abs=1e-5
    )
    assert (bot.broker.target, bot.broker.trailing) == (pytest.approx(bot.level(T1)), True)


def test_scalp_before_t1_is_not_sent_every_candle_when_the_broker_denies_trailing(
    bot: Bot,
) -> None:
    """Megleren trailer, men svarer nei. Forventet: neste candle sender stoppen
    igjen, og candlene etter gjør det ikke. Ellers ville avstanden krympet hver
    gang."""
    bot.broker.denies_trailing = True
    _trailed_scalp(bot)
    _candles(bot, ENTRY, 85)
    before = list(bot.broker.amends)

    _candles(bot, ENTRY, 70, 82, 68)

    assert bot.broker.amends == before
    assert bot.broker.distance == pytest.approx(TRAIL * 2 / 3, abs=1e-5)


def test_trailing_turned_off_before_t1_is_turned_on_at_the_next_candle(bot: Bot) -> None:
    """Trailingen til en SCALP slås av i cTrader, to ganger. Forventet: neste
    candle slår den på igjen, selv om stoppen ikke skal strammes."""
    _trailed_scalp(bot)

    for _ in range(2):
        bot.broker.trailing = False
        bot.reconcile()
        bot.candle(bot.level(ENTRY + 78 * PIP))
        assert bot.broker.trailing
        bot.reconcile()


def test_scalp_is_trailed_with_the_atr_for_15_minutes(bot: Bot) -> None:
    """ATR på 1 time er større. Forventet: den brukes ikke for en SCALP."""
    bot.entry.atr14[SID], bot.entry.atr14_h1[SID] = [ATR], [2 * ATR]
    bot.open("SCALP")

    bot.candle(bot.level(T1 + 5 * PIP))

    assert bot.broker.stop == pytest.approx(bot.stop_behind(T1 + 5 * PIP, TRAIL))


def test_stop_between_two_price_steps_is_sent_once(bot: Bot) -> None:
    """Gull og indekser har færre desimaler enn stoppen i signalet, så megleren
    får den avrundet. Forventet: boten ser at det er den samme stoppen, og
    sender den ikke på nytt."""
    bot.client.symbol_price_digits[SID] = 4
    state = bot.open("SCALP")
    state.stop_price += (0.4 if state.direction == "buy" else -0.4) * PIP
    state.candles_since_entry = state.expiry_candles
    bot.set_atr(100 * PIP)  # trailen ligger lenger unna enn stoppen

    _candles(bot, ENTRY, 60, 55, 58)

    assert len(bot.broker.amends) == 1
    assert bot.broker.stop == pytest.approx(bot.level(STOP))


def test_log_says_once_that_the_time_is_out(bot: Bot, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    _trailed_scalp(bot)

    _candles(bot, ENTRY, 85, 70, 82)

    assert caplog.text.count("[TIMEOUT]") == 1


@pytest.mark.parametrize("lost", ["stopp", "mål"])
def test_scalp_trailed_before_t1_gets_back_what_the_broker_lacks(bot: Bot, lost: str) -> None:
    """Megleren har trailet videre siden siste candle. Så blir stoppen løsnet,
    eller målet fjernet, for hånd. Forventet: neste candle sender begge på
    nytt, med stoppen slik den sto."""
    _trailed_scalp(bot)
    bot.quote(bot.level(ENTRY + 88 * PIP))
    bot.receive()
    stop = bot.broker.stop
    if lost == "stopp":
        bot.broker.stop = bot.level(STOP)
        bot.broker.distance = abs(bot.broker.exit_price - bot.broker.stop)
    else:
        bot.broker.target = 0.0
    bot.reconcile()

    bot.candle(bot.level(ENTRY + 80 * PIP))

    assert bot.broker.stop == pytest.approx(stop)
    assert bot.broker.target == pytest.approx(bot.level(T1))


def test_scalp_trailed_further_while_offline_is_taken_over(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Megleren trailer videre før T1 mens boten er frakoblet. Forventet: boten
    overtar stoppen uten å sende noe, og loggen sier det én gang."""
    caplog.set_level(logging.INFO)
    _trailed_scalp(bot)
    before = list(bot.broker.amends)
    bot.broker.move(bot.level(ENTRY + 90 * PIP))
    stop = bot.broker.stop
    bot.log_in_again()
    caplog.clear()

    bot.reconcile()
    bot.set_atr(ATR)
    _candles(bot, ENTRY, 82, 75)

    assert bot.broker.amends == before
    assert bot.state.stop_price == pytest.approx(stop)
    assert "RECONCILE-AVVIK" not in caplog.text
    assert caplog.text.count(f"megler har strammere stopp ({stop:.5f})") == 1


def test_scalp_stop_tightened_by_hand_is_not_loosened(bot: Bot) -> None:
    """Du strammer stoppen i cTrader mens boten trailer. Forventet: neste
    candle lar den stå."""
    _trailed_scalp(bot)
    by_hand = bot.level(ENTRY + 70 * PIP)
    bot.broker.stop = by_hand
    bot.reconcile()

    bot.candle(bot.level(ENTRY + 80 * PIP))

    assert bot.broker.stop == pytest.approx(by_hand)


def test_scalp_loosened_by_hand_after_a_restart_is_fixed_at_the_next_candle(bot: Bot) -> None:
    """Boten starter på nytt. Før neste candle slår du av trailingen og løsner
    stoppen i cTrader. Forventet: neste candle setter begge tilbake."""
    _trailed_scalp(bot)
    stop = bot.broker.stop
    bot = bot.restart()
    bot.state.candles_since_entry = bot.state.expiry_candles
    bot.broker.stop, bot.broker.trailing = bot.level(STOP), False
    bot.reconcile()

    bot.candle(bot.level(ENTRY + 80 * PIP))

    assert bot.broker.stop == pytest.approx(stop)
    assert bot.broker.trailing


def test_t1_removes_the_target_from_a_scalp_that_was_trailed_early(bot: Bot) -> None:
    """Stoppen og målet er bekreftet før T1. Forventet: når T1 er solgt,
    fjernes målet med en gang, ikke først ved kontrollen noen sekunder etter."""
    state = _trailed_scalp(bot)
    assert state.stop_confirmed

    bot.candle(bot.level(T1 + 5 * PIP))

    assert state.t1_hit
    assert (bot.broker.target, bot.broker.trailing) == (0.0, True)


def test_position_with_unknown_t1_is_trailed_from_the_first_candle(bot: Bot) -> None:
    """Verken megler eller logg kjenner T1. Trailen er da videre enn den faste
    stoppen. Forventet: den første candlen slår på trailing hos megleren, også
    når en ekstra avstemming kom før den. Etter det sendes ingenting."""
    bot.open()
    bot.rewrite_line(lambda line: line["signal"].update(t1=None))
    bot.broker.target = 0.0
    fresh = bot.restart()
    fresh.set_atr(40 * PIP)
    fresh.reconcile()

    _candles(fresh, ENTRY, 10)
    assert (fresh.broker.stop, fresh.broker.trailing) == (pytest.approx(fresh.level(STOP)), True)
    before = list(fresh.broker.amends)

    _candles(fresh, ENTRY, 30, 15, 25)

    assert fresh.broker.amends == before
    assert fresh.broker.stop == pytest.approx(fresh.level(STOP + 20 * PIP))


def test_trailing_that_was_refused_is_tried_again_when_t1_is_unknown(bot: Bot) -> None:
    """T1 er ukjent, og megleren avviser meldingen som skulle slått på
    trailingen. Den faste stoppen står fra før. Forventet: boten nøyer seg ikke
    med den, og neste candle slår trailingen på."""
    bot.open()
    bot.rewrite_line(lambda line: line["signal"].update(t1=None))
    bot.broker.target = 0.0
    fresh = bot.restart()
    fresh.set_atr(40 * PIP)
    fresh.broker.refuse_amends = True
    fresh.candle(fresh.level(ENTRY + 10 * PIP))
    fresh.wait()
    fresh.reconcile()
    fresh.broker.refuse_amends = False
    assert (fresh.broker.stop, fresh.broker.trailing) == (pytest.approx(fresh.level(STOP)), False)

    fresh.candle(fresh.level(ENTRY + 5 * PIP))

    assert fresh.broker.trailing


@pytest.mark.parametrize("known_t1", [True, False], ids=["SCALP der tiden er ute", "ukjent T1"])
def test_distance_before_t1_survives_restarts(bot: Bot, known_t1: bool) -> None:
    """Megleren trailer, og boten starter på nytt hver gang kursen har trukket
    seg tilbake. Forventet: ingenting sendes, så avstanden står."""
    if known_t1:
        _trailed_scalp(bot)
    else:
        bot.open()
        bot.rewrite_line(lambda line: line["signal"].update(t1=None))
        bot.broker.target = 0.0
        bot = bot.restart()
        _candles(bot, ENTRY, 60)
    before, distance = list(bot.broker.amends), bot.broker.distance

    for _ in range(3):
        _candles(bot, ENTRY, 88, 76)
        bot = bot.restart()
        bot.state.candles_since_entry = bot.state.expiry_candles
        _candles(bot, ENTRY, 78)

    assert (bot.broker.amends, bot.broker.distance) == (before, distance)
    assert bot.broker.stop == pytest.approx(bot.stop_behind(ENTRY + 88 * PIP, distance), abs=1e-5)


# ─────────────────────────────────────────────────────────────
# Det som ikke skal endres
# ─────────────────────────────────────────────────────────────


def test_stop_moved_by_hand_before_t1_is_left_alone(bot: Bot) -> None:
    """En vanlig SWING før T1. Du slår på trailing og strammer stoppen selv.
    Forventet: boten sender ingenting."""
    bot.open()
    by_hand = bot.level(ENTRY - 20 * PIP)
    bot.broker.stop, bot.broker.trailing = by_hand, True
    bot.broker.distance = 20 * PIP

    _candles(bot, ENTRY, 0, -5, 10)

    assert bot.broker.amends == []


def test_makro_is_trailed_by_the_broker_alone(bot: Bot) -> None:
    """MAKRO fikk trailing med ordren. Forventet: boten sender aldri noe, og
    stoppen holder avstanden fra den beste kursen."""
    bot.open("MAKRO")

    _candles(bot, ENTRY, 30, 10, 60, 20)

    assert bot.broker.amends == []
    assert bot.broker.stop == pytest.approx(bot.level(STOP + 60 * PIP), abs=1.5 * PIP)


def test_makro_trailed_further_while_offline_is_only_logged(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Megleren trailer en MAKRO videre mens boten er frakoblet. Forventet:
    boten sier fra, som før, og endrer ingenting."""
    caplog.set_level(logging.INFO)
    bot.open("MAKRO")
    known = bot.state.stop_price
    bot.broker.move(bot.level(ENTRY + 40 * PIP))
    bot.log_in_again()

    bot.reconcile()

    assert (bot.broker.amends, bot.state.stop_price) == ([], known)
    assert "[RECONCILE-AVVIK]" in caplog.text


@pytest.mark.parametrize(("horizon", "answer"), [("MAKRO", "ja"), ("SWING", "nei")])
def test_log_shows_what_the_broker_says_about_trailing(
    bot: Bot, horizon: str, answer: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Svaret har vært feil før. Loggen skal vise det, så vi ser om det er til
    å stole på."""
    caplog.set_level(logging.INFO)
    bot.open(horizon)

    bot.restart()

    (line,) = [r.getMessage() for r in caplog.records if "Tok over posisjon" in r.getMessage()]
    assert line.endswith(f"(trailing ifølge megler: {answer})")
