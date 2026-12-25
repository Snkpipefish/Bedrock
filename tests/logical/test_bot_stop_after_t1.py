"""Logiske tester: resten etter T1 skal ha stoppen boten ga den, også når
megleren ikke tok imot den med en gang.

Bakgrunn: ved T1 sender boten salget av halvparten, break-even-stoppen og
trailingen i samme øyeblikk. 22. desember 2026 (SILVER #17806440) slo de to
siste aldri inn. Resten sto med den gamle stoppen og det gamle målet, og
målet lukket den fem minutter senere. Boten trodde alt var på plass, og neste
forsøk ville kommet først ved neste candle, opptil 15 minutter etter.

Nå spør boten megleren noen sekunder etter salget, og retter det som mangler.
Det samme skjer ved hver avstemming, også den første etter et brudd eller en
omstart. Riggen er `bot_rig`.
"""

from __future__ import annotations

import logging
import math
from datetime import timedelta
from pathlib import Path

import pytest

from bedrock.bot.config import BotConfig, ReloadableConfig
from tests.logical.bot_rig import (
    ATR,
    ENTRY,
    PIP,
    POSITION_ID,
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

HALF = VOLUME // 2


@pytest.fixture
def config() -> ReloadableConfig:
    cfg = BotConfig().reloadable
    cfg.sizing.account_currency = "USD"  # estimat og fasit i samme valuta
    return cfg


@pytest.fixture(params=["buy", "sell"], ids=["kjøp", "salg"])
def bot(request: pytest.FixtureRequest, config: ReloadableConfig, tmp_path: Path) -> Bot:
    return Bot(Broker(request.param), config, tmp_path)


def _has_only_the_bots_stop(bot: Bot) -> bool:
    """Megleren har stoppen boten tror på, trailing og ikke noe mål."""
    state, broker = bot.state, bot.broker
    levels = [level for level in (state.stop_price, state.trail_level) if level]
    stop = max(levels) if state.direction == "buy" else min(levels)
    return broker.stop == pytest.approx(stop) and broker.trailing and not broker.target


def _messages(caplog: pytest.LogCaptureFixture, tag: str = "[T1-STOPP]") -> list[str]:
    return [r.getMessage() for r in caplog.records if tag in r.getMessage()]


def _lose_the_amends(bot: Bot) -> None:
    """T1 selges, men stoppendringene i samme øyeblikk avvises."""
    bot.broker.lock_while_selling = True
    take_t1(bot)
    assert bot.broker.stop == pytest.approx(bot.level(STOP))
    assert bot.broker.target == pytest.approx(bot.level(T1))


# ─────────────────────────────────────────────────────────────
# Sekundene etter T1-salget
# ─────────────────────────────────────────────────────────────


def test_rest_gets_its_stop_seconds_after_t1_when_the_broker_refused_it_during_the_sale(
    bot: Bot,
) -> None:
    """22. desember: megleren avviser stoppendringene mens salget er
    underveis. Forventet: uten at en ny candle trengs, har resten stoppen
    boten ga den, trailing og ikke noe mål."""
    _lose_the_amends(bot)

    bot.wait()

    assert _has_only_the_bots_stop(bot)
    assert bot.broker.stop == pytest.approx(bot.level(T1 + 5 * PIP - SWING_TRAIL * ATR))
    assert (bot.broker.sales, bot.broker.volume) == ([HALF], HALF)


def test_the_broker_is_asked_after_the_configured_delay_every_time(
    bot: Bot, config: ReloadableConfig
) -> None:
    config.t1_check.delay_sec, config.t1_check.max_attempts = 7, 4
    bot.broker.refuse_amends = True
    take_t1(bot)

    assert bot.wait() == [7, 7, 7, 7]


def test_nothing_is_sent_when_the_broker_already_has_the_stop(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Vanlig T1: endringene ble tatt imot. Forventet: ett spørsmål, ingen
    nye endringer, og loggen sier én gang at stoppen er på plass."""
    caplog.set_level(logging.INFO)
    take_t1(bot)
    before = list(bot.broker.amends)

    assert len(bot.wait()) == 1
    bot.reconcile()

    assert bot.broker.amends == before
    (message,) = _messages(caplog)
    assert "har stoppen" in message


def test_stop_follows_the_price_and_is_never_loosened(bot: Bot) -> None:
    """Kursen går videre etter T1, og så litt tilbake. Forventet: stoppen
    følger etter, og blir stående på det beste nivået."""
    take_t1(bot)
    bot.wait()

    for pips, best in [(20, 20), (40, 40), (25, 40)]:
        bot.candle(bot.level(T1 + pips * PIP))
        assert bot.broker.stop == pytest.approx(bot.level(T1 + best * PIP - SWING_TRAIL * ATR))
        assert _has_only_the_bots_stop(bot)


def test_a_stop_the_broker_has_trailed_further_is_kept(bot: Bot) -> None:
    """Megleren har trailet videre uten at boten fikk vite det (brudd).
    Forventet: boten overtar den stoppen, og neste candle løsner den ikke."""
    take_t1(bot)
    trailed = bot.level(T1 - 5 * PIP)
    bot.broker.stop = trailed

    bot.wait()
    bot.candle(bot.level(T1 + 6 * PIP))

    assert bot.broker.stop == pytest.approx(trailed)
    assert bot.state.stop_price == pytest.approx(trailed)


def test_only_the_target_is_removed_when_the_broker_has_the_tighter_stop(bot: Bot) -> None:
    """Målet står igjen, men stoppen er strammere enn botens. Forventet:
    målet fjernes, og stoppen løsnes ikke."""
    take_t1(bot)
    tight = bot.level(T1 - 5 * PIP)
    bot.broker.stop, bot.broker.target = tight, bot.level(T1 + 40 * PIP)

    bot.wait()

    assert bot.broker.stop == pytest.approx(tight)
    assert (bot.broker.target, bot.broker.trailing) == (0.0, True)


def test_check_is_not_ordered_when_nothing_is_left_or_nothing_was_sold(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Salget nådde aldri megleren. Forventet: ingen kontroll, for ingenting
    er endret. Heller ikke når T1 lukket hele posisjonen."""
    state = bot.open()
    monkeypatch.setattr(bot.client, "close_position", lambda **_: None)
    bot.candle(bot.level(T1 + 5 * PIP))
    assert not state.t1_hit
    monkeypatch.setattr(bot.client, "close_position", bot.broker.close_position)
    state.horizon_config["exit_t1_close_pct"] = 1.0

    bot.candle(bot.level(T1 + 5 * PIP))

    assert (bot.states, bot.broker.volume) == ([], 0)
    assert not bot.broker.checks


# ─────────────────────────────────────────────────────────────
# Når det ikke går første gang
# ─────────────────────────────────────────────────────────────


def test_bot_checks_again_until_the_broker_has_the_stop(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Megleren avviser også det første nye forsøket. Forventet: boten
    kontrollerer sitt eget forsøk og prøver igjen."""
    caplog.set_level(logging.INFO)
    _lose_the_amends(bot)
    bot.broker.refuse_amends = True
    bot.broker.checks.popleft()
    bot.reconcile()
    bot.receive()
    assert not _has_only_the_bots_stop(bot)
    bot.broker.refuse_amends = False

    bot.wait()

    assert _has_only_the_bots_stop(bot)
    assert "har stoppen" in _messages(caplog)[-1]


def test_attempts_in_a_row_are_limited(bot: Bot, config: ReloadableConfig) -> None:
    """Megleren avviser alt. Forventet: et fast antall forsøk, så er det opp
    til neste candle og de faste avstemmingene, ett forsøk hver gang."""
    bot.broker.refuse_amends = True
    take_t1(bot)
    before = len(bot.broker.amends)

    assert len(bot.wait()) == config.t1_check.max_attempts
    assert len(bot.broker.amends) == before + config.t1_check.max_attempts

    bot.reconcile()
    assert len(bot.broker.amends) == before + config.t1_check.max_attempts + 1
    assert not bot.broker.checks

    bot.broker.refuse_amends = False
    bot.reconcile()
    assert _has_only_the_bots_stop(bot)


def test_new_attempts_are_allowed_after_the_broker_had_the_stop(
    bot: Bot, config: ReloadableConfig
) -> None:
    """Forsøkene telles på rad. Er stoppen bekreftet i mellomtiden, begynner
    tellingen på nytt neste gang noe er galt."""
    bot.broker.refuse_amends = True
    take_t1(bot)
    bot.wait()
    bot.broker.refuse_amends = False
    bot.reconcile()
    bot.wait()
    bot.reconcile()

    bot.broker.target = bot.level(T1 + 40 * PIP)
    bot.reconcile()

    assert len(bot.broker.checks) == 1
    bot.wait()
    assert _has_only_the_bots_stop(bot)


# ─────────────────────────────────────────────────────────────
# Kursen har alt passert stoppen megleren aldri fikk
# ─────────────────────────────────────────────────────────────


def test_rest_is_closed_when_the_price_has_passed_the_stop_the_broker_never_got(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    """Megleren mangler stoppen, og kursen er forbi den. Megleren ville
    avvist den nå. Forventet: resten lukkes med en gang, som stoppen ville
    gjort, og loggen har summen av begge salgene."""
    _lose_the_amends(bot)
    stop = bot.state.trail_level
    assert stop is not None
    bot.quote(bot.level(T1 + 5 * PIP - (SWING_TRAIL + 1) * ATR))

    bot.broker.checks.popleft()
    bot.reconcile()
    assert bot.states == []  # også før svaret kommer

    bot.receive()
    assert (bot.broker.sales, bot.broker.volume) == ([HALF, HALF], 0)
    line = bot.line()
    assert (line["result"], line["exit_reason"]) == ("win", "SL-BREACH")
    assert line["pnl"]["pnl_usd"] == pytest.approx(bot.broker.result)
    assert "Lukker resten" in _messages(caplog)[-1]


def test_stop_is_measured_on_the_price_the_rest_is_closed_at(bot: Bot) -> None:
    """Stoppen på et salg utløses av ask, og på et kjøp av bid. Forventet:
    resten lukkes når den kursen er på stoppen, selv om den andre er én
    spread unna å passere."""
    _lose_the_amends(bot)
    stop = bot.state.trail_level
    assert stop is not None
    is_sell = bot.broker.direction == "sell"
    bot.quote(round(stop - PIP, 5) if is_sell else stop)
    assert (bot.broker.ask if is_sell else bot.broker.bid) == pytest.approx(stop)

    bot.wait()

    assert bot.broker.volume == 0


@pytest.mark.parametrize("target_left", [False, True], ids=["uten mål", "målet står igjen"])
def test_rest_is_left_to_the_broker_when_it_has_the_stop(bot: Bot, target_left: bool) -> None:
    """Kursen er forbi stoppen, men megleren har den og lukker selv.
    Forventet: boten sender ingen lukking."""
    take_t1(bot)
    if target_left:
        bot.broker.target = bot.level(T1)
    bot.quote(bot.level(T1 + 5 * PIP - (SWING_TRAIL + 1) * ATR))

    bot.wait()

    assert bot.broker.sales == [HALF]
    assert len(bot.states) == 1


@pytest.mark.parametrize("age", [61, math.inf], ids=["stått stille", "ikke rørt seg"])
def test_rest_is_not_closed_on_an_old_quote(bot: Bot, age: float) -> None:
    """Kursen har stått stille lenge, eller helt siden innloggingen: markedet
    er trolig stengt. Forventet: boten lukker ikke på den. Den sender stoppen,
    og lukker først når en fersk kurs bekrefter det."""
    bot.config.t1_check.max_quote_age_sec = 60
    _lose_the_amends(bot)
    bot.quote(bot.level(T1 + 5 * PIP - (SWING_TRAIL + 1) * ATR))
    bot.broker.quote_age = age
    bot.broker.checks.popleft()
    before = len(bot.broker.amends)

    bot.reconcile()
    bot.receive()
    assert bot.broker.sales == [HALF]
    assert len(bot.broker.amends) == before + 1

    bot.broker.quote_age = 0
    bot.wait()
    assert bot.broker.volume == 0


def test_unknown_quote_never_closes_the_rest(bot: Bot) -> None:
    _lose_the_amends(bot)
    bot.client.last_bid.clear()
    bot.client.last_ask.clear()

    bot.wait()

    assert bot.broker.sales == [HALF]
    assert _has_only_the_bots_stop(bot)


def test_rest_is_kept_when_the_close_could_not_be_sent(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forbindelsen ryker akkurat da. Forventet: boten styrer resten videre,
    og linja i loggen står åpen."""
    _lose_the_amends(bot)
    bot.quote(bot.level(T1 + 5 * PIP - (SWING_TRAIL + 1) * ATR))
    monkeypatch.setattr(bot.client, "close_position", lambda **_: None)

    bot.wait()

    assert len(bot.states) == 1
    assert bot.line()["result"] is None


def test_only_what_is_left_is_closed_when_some_was_sold_by_hand(bot: Bot) -> None:
    """Du solgte litt av resten i cTrader mens forbindelsen var nede.
    Forventet: boten ber bare om å lukke det som er igjen. Mer enn det ville
    megleren avvist."""
    _lose_the_amends(bot)
    bot.broker.sell(1000)
    bot.broker.events.clear()
    bot.quote(bot.level(T1 + 5 * PIP - (SWING_TRAIL + 1) * ATR))

    bot.wait()

    assert (bot.broker.sales, bot.broker.volume) == ([HALF, HALF - 1000], 0)


def test_rest_is_not_closed_while_the_t1_sale_is_still_on_its_way(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Megleren har fortsatt hele volumet: salget er ikke utført ennå, og en
    lukking nå ville trolig blitt avvist. Forventet: ingen lukking før salget
    er bekreftet."""
    asked: list[int] = []
    monkeypatch.setattr(
        bot.client, "close_position", lambda *, volume, **_: asked.append(volume) or SENT
    )
    bot.broker.refuse_amends = True
    bot.open()
    bot.candle(bot.level(T1 + 5 * PIP))
    bot.quote(bot.level(T1 + 5 * PIP - (SWING_TRAIL + 1) * ATR))
    bot.broker.checks.popleft()

    bot.reconcile()
    assert (asked, bot.broker.volume) == ([HALF], VOLUME)

    bot.broker.sell(HALF)
    bot.receive()
    bot.wait()
    assert asked == [HALF, HALF]


# ─────────────────────────────────────────────────────────────
# Avstemming mens en lukking er underveis
# ─────────────────────────────────────────────────────────────


def _close_the_rest_without_an_answer(bot: Bot, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Candlen lukker forbi stoppen, og boten ber megleren lukke resten.
    Svaret er ikke kommet, så posisjonen står fortsatt i meglerens liste."""
    take_t1(bot)
    bot.broker.checks.clear()
    asked: list[int] = []
    monkeypatch.setattr(
        bot.client, "close_position", lambda *, volume, **_: asked.append(volume) or SENT
    )
    bot.candle(bot.level(T1 + 5 * PIP - (SWING_TRAIL + 1) * ATR))
    assert (asked, bot.states) == ([HALF], [])
    return asked


def test_position_being_closed_is_not_taken_over_again(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Avstemmingen kommer mellom lukkingen og svaret på den, også helt på
    slutten av fristen. Forventet: boten tar ikke posisjonen over som ny, og
    resultatet føres én gang."""
    _close_the_rest_without_an_answer(bot, monkeypatch)

    bot.reconcile()
    assert bot.states == []
    limit = bot.config.entry_guard.unanswered_order_sec
    bot.exit._close_sent[POSITION_ID] -= timedelta(seconds=limit - 1)
    bot.reconcile()
    assert bot.states == []

    bot.broker.sell(HALF)
    bot.receive()
    bot.reconcile()
    assert bot.line()["pnl"]["pnl_usd"] == pytest.approx(bot.broker.result)


def test_position_is_taken_over_when_the_close_never_happened(
    bot: Bot, config: ReloadableConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Megleren lukket den aldri (avvist, eller tapt i et brudd). Forventet:
    når fristen for svar er ute, tar neste avstemming den over igjen."""
    _close_the_rest_without_an_answer(bot, monkeypatch)
    bot.exit._close_sent[POSITION_ID] -= timedelta(seconds=config.entry_guard.unanswered_order_sec)

    bot.reconcile()

    assert [s.position_id for s in bot.states] == [POSITION_ID]


def test_position_closed_whole_at_t1_is_not_taken_over_again(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Samme når T1 tar hele posisjonen."""
    state = bot.open()
    state.horizon_config["exit_t1_close_pct"] = 1.0
    monkeypatch.setattr(bot.client, "close_position", lambda **_: SENT)
    bot.candle(bot.level(T1 + 5 * PIP))
    assert bot.states == []

    bot.reconcile()

    assert bot.states == []


# ─────────────────────────────────────────────────────────────
# Etter et brudd og etter en omstart
# ─────────────────────────────────────────────────────────────


def test_first_reconcile_after_a_lost_connection_restores_the_stop(bot: Bot) -> None:
    """Forbindelsen dør rett etter salget: kontrollen boten bestilte går
    aldri ut. Forventet: avstemmingen etter ny innlogging retter stoppen."""
    _lose_the_amends(bot)
    bot.broker.checks.clear()

    bot.reconcile()

    assert _has_only_the_bots_stop(bot)


def test_takeover_after_restart_restores_the_stop_without_waiting_for_a_candle(bot: Bot) -> None:
    """Boten starter på nytt før stoppen er rettet. Forventet: den første
    avstemmingen gir resten stoppen fra T1-salget."""
    _lose_the_amends(bot)
    wanted = bot.state.trail_level

    fresh = bot.restart()

    assert fresh.broker.stop == pytest.approx(wanted)
    assert (fresh.broker.target, fresh.broker.trailing) == (0.0, True)
    assert fresh.broker.sales == [HALF]


def test_takeover_closes_the_rest_when_the_stop_was_passed_while_the_bot_was_down(
    bot: Bot,
) -> None:
    _lose_the_amends(bot)
    bot.quote(bot.level(T1 + 5 * PIP - (SWING_TRAIL + 1) * ATR))

    fresh = bot.restart()
    fresh.receive()

    assert (fresh.states, fresh.broker.volume) == ([], 0)
    line = fresh.line()
    assert line["exit_reason"] == "SL-BREACH"
    assert line["pnl"]["pnl_usd"] == pytest.approx(fresh.broker.result)


# ─────────────────────────────────────────────────────────────
# Det som ikke skal røres
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("horizon", ["SCALP", "SWING", "MAKRO"])
def test_stop_and_target_are_left_alone_before_t1(
    bot: Bot, horizon: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Du har flyttet stoppen for hånd i cTrader før T1. Forventet: boten sier
    fra, men endrer ingenting. MAKRO har ikke noe T1 og røres aldri."""
    bot.open(horizon)
    bot.broker.stop = bot.level(STOP - 20 * PIP)

    bot.reconcile()

    assert bot.broker.amends == []
    assert bot.broker.stop == pytest.approx(bot.level(STOP - 20 * PIP))
    assert "Ingenting er endret" in _messages(caplog, "[RECONCILE-AVVIK]")[0]


def test_stop_moved_by_hand_before_t1_is_kept_when_the_trail_is_refused(
    config: ReloadableConfig, tmp_path: Path
) -> None:
    """En SCALP som har stått lenge, trailes før T1 er tatt. Candlen har
    snudd, så kursen er alt forbi det nye nivået, og megleren avviser det.
    Forventet: stoppen du har flyttet for hånd blir stående. Boten skal ikke
    sende den opprinnelige i stedet."""
    bot = Bot(Broker("sell"), config, tmp_path)
    state = bot.open("SCALP")
    state.candles_since_entry = state.expiry_candles
    by_hand = bot.level(ENTRY + 20 * PIP)
    bot.broker.stop = by_hand
    low = bot.level(ENTRY + 80 * PIP)

    bot.candle(low, bid=low + 40 * PIP)
    bot.wait()

    assert state.trail_active
    assert bot.broker.stop == pytest.approx(by_hand)
    assert bot.broker.target == pytest.approx(bot.level(T1))


def test_target_is_kept_when_a_scalp_is_trailed_before_t1(bot: Bot) -> None:
    """En SCALP som har stått lenge, trailes før T1 er tatt, og målet gjelder
    fortsatt. Forventet: avstemmingen lar både stopp og mål stå."""
    state = bot.open("SCALP")
    state.candles_since_entry = state.expiry_candles
    bot.candle(bot.level(ENTRY + 0.8 * (T1 - ENTRY)))
    assert (state.trail_active, state.t1_price_reached) == (True, False)
    before = list(bot.broker.amends)

    bot.reconcile()

    assert bot.broker.amends == before
    assert bot.broker.target == pytest.approx(bot.level(T1))


def test_rest_is_not_reported_as_unchanged_when_the_bot_fixes_it(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    _lose_the_amends(bot)

    bot.wait()

    assert _messages(caplog, "[RECONCILE-AVVIK]") == []


def test_position_with_unknown_t1_is_left_alone(bot: Bot) -> None:
    """Verken megler eller logg kjenner T1. Da vet ikke boten om noe er solgt,
    og trailingen er en nødløsning. Forventet: avstemmingen endrer ingenting."""
    bot.open()
    bot.rewrite_line(lambda line: line["signal"].update(t1=None))
    bot.broker.target = 0.0
    fresh = bot.restart()
    fresh.broker.stop = fresh.level(STOP - 20 * PIP)

    fresh.reconcile()

    assert fresh.state.trail_active
    assert fresh.broker.amends == []


# ─────────────────────────────────────────────────────────────
# Boten tror ikke på en stopp megleren ikke kan ha
# ─────────────────────────────────────────────────────────────


def test_trail_level_the_price_has_already_passed_is_not_used(
    config: ReloadableConfig, tmp_path: Path
) -> None:
    """Live-candles har close = low. I en candle som har snudd kraftig opp
    igjen, havner trailen til et salg under kursen. Megleren kan ikke ha den.
    Forventet: resten står med break-even og lukkes ikke på det nivået, heller
    ikke når neste candle er lik."""
    bot = Bot(Broker("sell"), config, tmp_path)
    bot.open()
    low = bot.level(T1 + 5 * PIP)
    trail = low + SWING_TRAIL * ATR

    bot.candle(low, bid=trail + 5 * PIP)
    bot.wait()
    assert bot.state.trail_level is None
    bot.candle(low, bid=trail + 5 * PIP)

    assert bot.broker.sales == [HALF]
    assert trail < bot.broker.ask < bot.broker.stop
    assert _has_only_the_bots_stop(bot)
    assert bot.broker.stop == pytest.approx(ENTRY + PIP + 0.1 * ATR, abs=PIP)


def test_trail_that_is_passed_later_still_counts(config: ReloadableConfig, tmp_path: Path) -> None:
    """En trail som var gyldig da den ble satt, løsnes ikke av en candle der
    det nye nivået er passert."""
    bot = Bot(Broker("sell"), config, tmp_path)
    take_t1(bot)
    trail = bot.state.trail_level
    assert trail is not None

    low = bot.level(T1 + 30 * PIP)
    bot.candle(low, bid=low + SWING_TRAIL * ATR + 5 * PIP)

    assert bot.state.trail_level == pytest.approx(trail)
    assert bot.broker.stop == pytest.approx(trail)
    assert bot.broker.trailing


def test_first_trail_without_any_stop_is_never_sent_as_no_stop(
    config: ReloadableConfig, tmp_path: Path
) -> None:
    """Finnes det verken stopp eller en trail megleren kan ha, sendes ingen
    endring. Uten stopp i endringen ville megleren fjernet den."""
    bot = Bot(Broker("sell"), config, tmp_path)
    state = bot.open()
    state.t1_price_reached = state.trail_active = True
    state.stop_price = 0.0
    low = bot.level(T1 + 5 * PIP)
    bot.quote(low + 2 * SWING_TRAIL * ATR)

    bot.exit._update_trail(state, low, SID, SWING_TRAIL)

    assert bot.broker.amends == []
