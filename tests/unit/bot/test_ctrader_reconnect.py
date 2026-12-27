# pyright: reportAttributeAccessIssue=false, reportArgumentType=false
"""Logiske tester: død forbindelse, gjenoppkobling og nødutgang i `bot.ctrader_client`.

Bakgrunn (gjennomgangen 2026-12-22, funn ops-4/ops-9):
- Watchdogen lukket en død forbindelse høflig og ventet på motparten. Etter
  hver oppvåkning fra dvale tok det 997–1 021 s før boten var [KLAR], og
  14. des 2026 hang prosessen i 5,6 døgn.
- Helgene 5. og 13. des tok megler imot og lukket etter 1 s; budsjettet
  (5 på 600 s) ga 135 × exit 79. Det skal ikke bli verre.

Testene kjører EKTE `CtraderClient`, ekte `ctrader_open_api.Client` og ekte
Twisted `ClientService` mot falsk megler/transport/klokke (ctrader_fakes.py).
Ingen nett, ingen ekte secrets.
"""

from __future__ import annotations

import gc
import logging
import math
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, call

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthReq,
    ProtoOAGetTrendbarsReq,
    ProtoOAReconcileReq,
)
from pydantic import ValidationError
from twisted.internet.error import ConnectionDone
from twisted.logger import globalLogPublisher

import bedrock.bot.ctrader_client as cc
from bedrock.bot.config import (
    BotConfig,
    ReconnectConfig,
    StartupOnlyConfig,
    load_bot_config,
    load_bot_config_from_yaml_string,
)
from tests.unit.bot.ctrader_fakes import (
    ACCOUNT_ID,
    Rig,
    build_rig,
    capture_bot_log,
    log_lines,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Rig:
    capture_bot_log(caplog)
    return build_rig(monkeypatch)


def _bare_bot() -> cc.CtraderClient:
    creds = cc.CtraderCredentials(
        client_id="cid", client_secret="cs", access_token="tok", account_id=ACCOUNT_ID
    )
    return cc.CtraderClient(credentials=creds, demo=True, startup_config=StartupOnlyConfig())


def _logged_in_on_second_connection(rig: Rig) -> Callable[[], bool]:
    """Sann når boten har koblet til på NYTT og fått kontoen innlogget der."""
    return lambda: len(rig.endpoint.transports) == 2 and rig.logged_in(2)


# ─────────────────────────────────────────────────────────────
# A. Død forbindelse avbrytes — ny innlogging innen sekunder
# ─────────────────────────────────────────────────────────────


def test_dead_peer_is_aborted_and_account_is_logged_in_again_within_seconds(rig: Rig) -> None:
    """Gitt en forbindelse der motparten har sluttet å svare (transporten
    «lever», ingen data kommer, og en høflig lukking blir aldri besvart):
    når stillheten passerer watchdog-terskelen skal forbindelsen AVBRYTES, og
    ny tilkobling + konto-innlogging skal være på plass innen sekunder — ikke
    etter 995 s, og ikke aldri (14. des 2026 00:20:55)."""
    rig.login()
    old = rig.transport
    old.peer_silent = True

    waited = rig.run_until(lambda: old.abort_called + old.lose_called > 0, timeout=400)
    assert waited <= 340, "watchdogen skal slå til etter 300 s stillhet + høyst én runde"

    # Én time på den falske klokka er nok til å skille «sekunder» fra «aldri».
    took = rig.run_until(
        lambda: len(rig.endpoint.transports) == 2 and rig.logged_in(2), timeout=3600, step=0.5
    )
    assert took < 10, f"ny konto-innlogging tok {took:.0f} s etter watchdogen"
    assert old.abort_called == 1, "død forbindelse skal avbrytes (abortConnection)"
    assert old.lose_called == 0, "høflig lukking venter på en motpart som aldri svarer"
    assert rig.broker.account_auth_tokens()[-1] == (2, "OLD-A")
    rig.run_until(lambda: rig.ready(2), timeout=10)
    assert rig.fatal == []


@pytest.mark.parametrize(
    ("slept", "kernel_gives_up_after"),
    [
        # 12. des 2026 11:07: lang dvale; kjernen ga opp den gamle
        # forbindelsen ca. 995 s etter oppvåkning → [KLAR] etter 1 007 s.
        (29_248, 995.0),
        # 14. des 2026 00:20: 9 min dvale; den gamle forbindelsen døde aldri
        # → prosessen sto stum i 5,6 døgn.
        (545, None),
    ],
)
def test_wakeup_from_sleep_is_ready_in_seconds(
    rig: Rig, slept: int, kernel_gives_up_after: float | None
) -> None:
    """Gitt dvale der den gamle forbindelsen er død når maskinen våkner (en
    høflig lukking blir enten besvart av kjernen etter ca. 995 s eller
    aldri): boten skal være [KLAR] sekunder etter oppvåkning."""
    rig.login()
    old = rig.transport
    old.kernel_gives_up_after = kernel_gives_up_after

    rig.sleep(slept)

    took = rig.run_until(
        lambda: len(rig.endpoint.transports) == 2 and rig.ready(2), timeout=1200, step=0.25
    )
    assert took < 15, f"[KLAR] kom {took:.0f} s etter oppvåkning"
    assert old.abort_called == 1 and old.lose_called == 0
    # Oppvåkningen teller 1 mot reconnect-budsjettet, som før.
    assert len(rig.bot._reconnect_times) == 1
    assert rig.fatal == []


def test_wakeup_with_network_down_for_a_while_logs_in_when_network_returns(rig: Rig) -> None:
    """Gitt at nettet er nede de første 40 s etter oppvåkning (Wi-Fi kobler
    til): forsøkene feiler uten å telle mot budsjettet, og boten logger inn
    på første forsøk etter at nettet er tilbake."""
    rig.login()
    rig.endpoint.mode = "refuse"
    rig.sleep(8 * 3600)
    t_wake = rig.clock.seconds()
    rig.clock.callLater(40, setattr, rig.endpoint, "mode", "accept")

    took = rig.run_until(_logged_in_on_second_connection(rig), timeout=300)

    assert 40 <= took <= 40 + 62, "innlogging innen bibliotekets pause (maks 60 s + 1) etter nett"
    failed = [t for t in rig.endpoint.attempts if t_wake < t <= t_wake + 40]
    assert len(failed) >= 4, "biblioteket skal prøve flere ganger mens nettet er nede"
    assert len(rig.bot._reconnect_times) == 1, "feilede forsøk teller ikke mot budsjettet"
    assert rig.fatal == []


# ─────────────────────────────────────────────────────────────
# B. Ingen evig henging: frist → exit 79 én gang
# ─────────────────────────────────────────────────────────────


def test_abort_that_never_takes_effect_ends_with_exit_79_exactly_once(rig: Rig) -> None:
    """Gitt at den avbrutte forbindelsen aldri blir borte (fastlåst
    transport): boten skal ikke bli stående stum. Innen fristen
    (`stall_exit_sec` = 120 s, pluss høyst én watchdog-runde) → exit 79, og
    bare én gang."""
    rig.login()
    old = rig.transport
    old.peer_silent = True
    old.abort_ignored = True
    rig.run_until(lambda: old.abort_called + old.lose_called > 0, timeout=400)

    took = rig.run_until(lambda: rig.fatal != [], timeout=3600, step=1.0)

    assert rig.fatal == [79]
    assert 120 <= took <= 151
    rig.run(1800, step=1.0)
    assert rig.fatal == [79], "nødutgangen skal bare fyre én gang"
    assert len(rig.endpoint.transports) == 1


def test_reconnect_attempt_that_never_completes_ends_with_exit_79_once(rig: Rig) -> None:
    """Gitt at forbindelsen er avbrutt, men det nye tilkoblingsforsøket
    verken lykkes eller feiler (ingen livstegn fra gjenoppkoblingen): exit 79
    innen fristen, én gang."""
    rig.login()
    old = rig.transport
    old.peer_silent = True
    rig.endpoint.mode = "hang"
    rig.run_until(lambda: old.dead, timeout=400)

    took = rig.run_until(lambda: rig.fatal != [], timeout=3600, step=1.0)

    assert rig.fatal == [79]
    assert 120 <= took <= 152
    rig.run(1800, step=1.0)
    assert rig.fatal == [79]


def test_network_down_for_hours_never_exits_and_recovers_when_network_returns(rig: Rig) -> None:
    """Gitt at ingen TCP-forbindelse er mulig i 6 timer (nettet er nede):
    fristen skal IKKE gi exit 79 — en restart hjelper ikke og nullstiller
    tilstand i minnet for åpne posisjoner. Biblioteket prøver videre (pause
    opp til ca. 60 s), og boten logger inn når nettet er tilbake."""
    rig.login()
    old = rig.transport
    old.peer_silent = True
    rig.endpoint.mode = "refuse"
    rig.run_until(lambda: old.dead, timeout=400)
    n0 = len(rig.endpoint.attempts)

    rig.run(6 * 3600, step=1.0)

    assert rig.fatal == [], "nett nede skal ikke gi restart"
    attempts = rig.endpoint.attempts[n0:]
    assert len(attempts) > 300, "biblioteket skal fortsette å prøve"
    gaps = [b - a for a, b in pairwise(attempts)]
    assert max(gaps) <= 62
    assert len(rig.bot._reconnect_times) == 1, "feilede forsøk teller ikke mot budsjettet"

    rig.endpoint.mode = "accept"
    took = rig.run_until(_logged_in_on_second_connection(rig), timeout=200)
    assert took <= 65
    assert rig.fatal == []


def test_network_down_is_visible_in_the_log_without_flooding_it(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Feilede tilkoblingsforsøk var usynlige. Nå: en linje ved første feil
    og deretter en linje per tiende forsøk — ikke en per forsøk."""
    rig.login()
    rig.endpoint.mode = "refuse"
    rig.transport.lost(ConnectionDone())
    n0 = len(rig.endpoint.attempts)

    rig.run(3600, step=1.0)

    failed = len(rig.endpoint.attempts) - n0
    lines = log_lines(caplog, "[TILKOBLING]", level=logging.WARNING)
    assert failed > 60
    assert 1 <= len(lines) <= failed // 10 + 1
    assert "1 på rad" in lines[0]


def test_network_down_leaves_no_unhandled_errors_in_the_library(rig: Rig) -> None:
    """Gitt nett nede i en time: boten skal ikke gi biblioteket forespørsler
    det må holde igjen. Et hjerteslag som ble holdt igjen og tidsavbrøt (10 s)
    ga «Unhandled error in Deferred: AlreadyCalledError» — en traceback i
    journalen — ved neste feilede tilkoblingsforsøk. Med gjenoppkobling
    sekunder etter oppvåkning, før Wi-Fi er oppe, ville det blitt hverdagen."""
    events: list[dict[str, Any]] = []
    observer = events.append
    globalLogPublisher.addObserver(observer)
    try:
        rig.login()
        rig.endpoint.mode = "refuse"
        rig.transport.lost(ConnectionDone())
        rig.run(3600, step=1.0)
        gc.collect()
    finally:
        globalLogPublisher.removeObserver(observer)

    unhandled = [e for e in events if "Unhandled error" in str(e.get("log_format", ""))]
    assert unhandled == []
    assert rig.fatal == []


def test_second_sleep_right_after_wakeup_does_not_trigger_the_emergency_exit(rig: Rig) -> None:
    """Gitt at lokket lukkes igjen 3 s etter oppvåkning, før nettet er oppe:
    fristen telles i våkne watchdog-runder, så åtte nye timer i dvale skal
    ikke utløse nødutgangen. Boten logger inn etter neste oppvåkning."""
    rig.login()
    rig.endpoint.mode = "refuse"
    rig.sleep(8 * 3600)
    rig.run(3.0)

    rig.clock.advance(8 * 3600)
    rig.endpoint.mode = "accept"
    took = rig.run_until(_logged_in_on_second_connection(rig), timeout=200)

    assert took <= 65
    assert rig.fatal == []


def test_first_connection_attempt_that_never_completes_ends_with_exit_79(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gitt en fersk prosess (f.eks. etter nødutgangen) der det FØRSTE
    tilkoblingsforsøket verken lykkes eller feiler: også den skal ut, ikke
    bli stående stum. Vakta går derfor fra oppstart, ikke fra første
    tilkobling."""
    rig = build_rig(monkeypatch, endpoint_mode="hang", watchdog_from_start=True)

    took = rig.run_until(lambda: rig.fatal != [], timeout=3600, step=1.0)

    assert rig.fatal == [79]
    assert 120 <= took <= 151
    assert rig.endpoint.transports == []


def test_network_down_at_process_start_waits_for_the_network_without_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gitt en fersk prosess uten nett (maskinen startet før Wi-Fi): forsøkene
    feiler, det er livstegn, og boten venter — ingen restart-løkke fra
    nødutgangen. Når nettet kommer, logger den inn."""
    rig = build_rig(monkeypatch, endpoint_mode="refuse", watchdog_from_start=True)

    rig.run(3 * 3600, step=1.0)

    assert rig.fatal == []
    assert len(rig.endpoint.attempts) > 150
    assert rig.bot._reconnect_times == []

    rig.endpoint.mode = "accept"
    took = rig.run_until(lambda: rig.logged_in(1), timeout=200)
    assert took <= 65
    assert rig.fatal == []


# ─────────────────────────────────────────────────────────────
# Watchdogen og frakoblet klient
# ─────────────────────────────────────────────────────────────


def test_watchdog_leaves_a_disconnected_client_alone_and_spares_the_next_connection(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt at klienten er frakoblet i 30 min (megler lukket, nett nede) med
    spot-stillhet langt over terskelen: watchdogen skal ikke «avbryte» noe,
    og ingenting den gjorde mens den var frakoblet skal ta ned den neste,
    gode forbindelsen."""
    rig.login()
    rig.endpoint.mode = "refuse"
    rig.transport.lost(ConnectionDone())

    rig.run(1800, step=1.0)

    assert rig.fatal == []
    assert [ln for ln in log_lines(caplog, "[WATCHDOG]") if "avbryter" in ln] == []

    rig.endpoint.mode = "accept"
    rig.run_until(lambda: len(rig.endpoint.transports) == 2 and rig.ready(2), timeout=200)
    new = rig.transport
    rig.run(240, step=0.5)

    assert not new.dead
    assert new.abort_called == 0 and new.lose_called == 0
    assert len(rig.endpoint.transports) == 2
    assert rig.fatal == []


def test_server_closing_the_connection_reconnects_and_logs_in_without_exit(rig: Rig) -> None:
    """Gitt at megler lukker forbindelsen: biblioteket kobler til på nytt
    etter 1,5–2,5 s og boten logger inn. Én frakobling = 1 mot budsjettet."""
    rig.login()

    rig.transport.lost(ConnectionDone())
    took = rig.run_until(_logged_in_on_second_connection(rig), timeout=60)

    assert took < 8
    assert len(rig.bot._reconnect_times) == 1
    assert rig.fatal == []


def test_disconnect_log_names_the_reason_and_no_longer_promises_ten_seconds(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Loggen sa «prøver igjen om 10 sek», og koden planla et
    `startService`-kall som biblioteket ignorerer. Begge deler er borte."""
    rig.login()

    rig.transport.lost(ConnectionDone())
    rig.run(0.5)

    lines = log_lines(caplog, "[FRAKOBLET]")
    assert len(lines) == 1
    assert "10 sek" not in lines[0]
    assert "ConnectionDone" in lines[0] and "closed cleanly" in lines[0]
    assert "Avbrutt av boten" not in lines[0]
    assert "\n" not in lines[0], "årsaken skal stå på én linje"
    pending = [c for c in rig.clock.getDelayedCalls() if c.func == rig.lib.startService]
    assert pending == []


def test_disconnect_log_says_when_the_bot_itself_aborted_the_connection(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Etter et avbrudd melder TLS-laget «ConnectionLost … non-clean», som
    ser ut som et nettbrudd. Linja skal si at det var boten som avbrøt."""
    rig.login()
    rig.transport.peer_silent = True

    rig.run_until(lambda: len(rig.endpoint.transports) == 2, timeout=400)

    watchdog = [ln for ln in log_lines(caplog, "[WATCHDOG]") if "avbryter" in ln]
    lines = log_lines(caplog, "[FRAKOBLET]")
    assert len(watchdog) == 1 and len(lines) == 1
    assert lines[0].startswith("[FRAKOBLET] Avbrutt av boten: ConnectionLost")


# ─────────────────────────────────────────────────────────────
# Helge-oppførselen: budsjettet er uendret
# ─────────────────────────────────────────────────────────────


def test_server_accepting_and_closing_after_one_second_exits_79_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Helge-episodene 5. og 13. des 2026: megler tok imot og lukket etter
    1,04 s. Seks tilkoblinger, sjette frakobling → exit 79 etter ca. 17 s.
    Rettingen skal ikke endre dette (verken bedre eller verre)."""
    rig = build_rig(monkeypatch)
    rig.endpoint.server_closes_after = 1.04

    took = rig.run_until(lambda: rig.fatal != [], timeout=120, step=0.01)

    assert rig.fatal == [79]
    assert len(rig.endpoint.transports) == 6
    assert len(rig.bot._reconnect_times) == 6
    # 6 × 1,04 s oppe + 5 × (1,5–2,5 s pause + 0,05 s tilkobling)
    assert 13.5 <= took <= 19.5
    assert all(t.abort_called == 0 for t in rig.endpoint.transports)


# ─────────────────────────────────────────────────────────────
# C. TCP oppe uten konto-innlogging → avbryt og prøv på nytt
# ─────────────────────────────────────────────────────────────


def test_connection_without_account_login_is_aborted_and_retried_without_restart(
    rig: Rig,
) -> None:
    """12. des 2026 15:35–19:42: megler tok imot og godkjente applikasjonen,
    men konto-innloggingen ble aldri godkjent (46 runder à 330 s). Gitt samme
    megler-oppførsel i 30 min: forbindelsen avbrytes etter
    `account_auth_timeout_sec` (180 s, pluss høyst én watchdog-runde) og
    boten prøver på nytt i samme prosess — uten exit, for en restart hjelper
    ikke når megler er problemet. Når megler svarer igjen, logges kontoen inn."""
    rig.broker.answer_account_auth = False

    rig.run(1800, step=0.5)

    assert rig.fatal == [], "gjentatte innloggings-tidsavbrudd alene skal ikke gi restart"
    finished = rig.endpoint.transports[:-1]
    assert 8 <= len(finished) <= 10, "ny forbindelse ca. hvert 210. s"
    assert all(t.abort_called == 1 and t.lose_called == 0 for t in finished)
    assert all(
        len(rig.broker.of_kind(ProtoOAAccountAuthReq, conn=t.number)) == 1 for t in finished
    ), "hver forbindelse skal ha forsøkt konto-innlogging én gang"

    rig.broker.answer_account_auth = True
    took = rig.run_until(lambda: rig.logged_in() and not rig.transport.dead, timeout=400)
    assert took <= 215
    assert rig.fatal == []


def test_slow_but_successful_login_is_not_aborted(rig: Rig) -> None:
    """Innlogging har tatt opptil 10 s i drift (kø foran app-auth). Gitt at
    megler bruker 9 s på hvert svar: ingen avbrudd, og kontoen logges inn."""
    rig.broker.latency = 9.0

    rig.run_until(lambda: rig.logged_in(1), timeout=60)
    rig.run(200, step=0.5)

    assert len(rig.endpoint.transports) == 1
    assert rig.transport.abort_called == 0 and not rig.transport.dead
    assert rig.fatal == []


# ─────────────────────────────────────────────────────────────
# Sikkerhetsnett i selve mekanikken
# ─────────────────────────────────────────────────────────────


def test_watchdog_round_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """En exception ut av watchdog-runden stopper LoopingCall for godt — da
    er både spot-vakten og nødutgangen borte uten at noe synes."""
    bot = _bare_bot()
    bot._account_authed = True  # innlogget → runden leser klokka
    bot._last_spot_time = 0.0

    def _boom() -> float:
        raise RuntimeError("klokka feilet")

    monkeypatch.setattr(cc, "time", SimpleNamespace(time=_boom))

    bot._watchdog_check()  # skal ikke kaste

    bot._account_authed = False  # ikke innlogget → runden leser config
    bot._startup = None  # type: ignore[assignment]
    bot._watchdog_check()  # skal ikke kaste


def test_retry_policy_follows_twisted_backoff_and_always_returns_a_delay() -> None:
    """`_retry_policy` kalles av ClientService inne i tilstandsmaskinen. Den
    skal gi samme pause som Twisteds standard (1,5^n s, maks 60 s, + 0–1 s)
    og aldri kaste — da stopper gjenoppkoblingen."""
    bot = _bare_bot()
    for attempt in (1, 2, 5, 12, 300):
        delay = bot._retry_policy(attempt)
        base = min(1.5**attempt, 60.0)
        assert base <= delay <= base + 1.0

    bot._connect_failures = "ødelagt"  # type: ignore[assignment]
    assert 1.5 <= bot._retry_policy(1) <= 2.5


def test_start_hands_retry_policy_and_callbacks_to_the_library_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nødutgangen bygger på at biblioteket melder fra om hvert nytt
    tilkoblingsforsøk. `start()` må derfor gi `Client` retry-policyen."""
    client_cls = MagicMock()
    monkeypatch.setattr(cc, "Client", client_cls)
    monkeypatch.setattr(cc, "reactor", MagicMock())
    task_mock = MagicMock()
    task_mock.LoopingCall.return_value.running = False
    monkeypatch.setattr(cc, "task", task_mock)
    bot = _bare_bot()

    bot.start()

    assert client_cls.call_args.kwargs["retryPolicy"] == bot._retry_policy
    lib = client_cls.return_value
    lib.setConnectedCallback.assert_called_once_with(bot._on_connected)
    lib.setDisconnectedCallback.assert_called_once_with(bot._on_disconnected)
    lib.setMessageReceivedCallback.assert_called_once_with(bot._on_message)
    lib.startService.assert_called_once_with()
    # Vakta går fra oppstart: en LoopingCall på watchdog-runden, startet.
    looping_call = cc.task.LoopingCall
    assert call(bot._watchdog_check) in looping_call.call_args_list
    looping_call.return_value.start.assert_called_once_with(30, now=False)


def test_abort_is_refused_when_library_is_not_connected() -> None:
    """`_abort_connection` skal aldri legge igjen en lytter som fyrer på
    NESTE forbindelse: er klienten ikke tilkoblet nå, gjør den ingenting."""
    bot = _bare_bot()
    assert bot._abort_connection() is False  # ingen klient

    lib = MagicMock()
    lib.isConnected = False
    bot.client = lib
    assert bot._abort_connection() is False
    lib.whenConnected.assert_not_called()
    assert bot._reconnecting is False


def test_first_fatal_exit_code_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gitt exit 78 (dødt token) og deretter frakoblingen som følger av at
    reactor stopper: exit-koden skal fortsatt være 78 — en 79 ville fått
    systemd til å starte boten på nytt mot det samme døde tokenet."""
    reactor = MagicMock()
    reactor.running = True
    monkeypatch.setattr(cc, "reactor", reactor)
    bot = _bare_bot()
    bot._reconnect_times = [cc.time.time()] * 5  # budsjettet er alt brukt opp

    bot._fatal_exit(78)
    bot._on_disconnected(MagicMock(), "reactor stopper")
    bot._fatal_exit(79)

    assert bot.fatal_exit_code == 78
    assert len(bot._reconnect_times) == 5, "frakobling under avslutning teller ikke"
    stops = [c for c in reactor.callLater.call_args_list if c.args[1] == reactor.stop]
    assert len(stops) == 1


# ─────────────────────────────────────────────────────────────
# Avstemming på bestilling, og hvor fersk kursen er
# ─────────────────────────────────────────────────────────────


def test_ordered_reconcile_goes_out_after_the_delay(rig: Rig) -> None:
    """Boten vil vite hva megleren har noen sekunder etter et salg. Gitt en
    bestilt avstemming om 3 s: den går ut da (pluss inntil ett sekund, som er
    takten biblioteket sender i), én gang."""
    rig.login()
    before = len(rig.broker.of_kind(ProtoOAReconcileReq))

    rig.bot.send_reconcile_in(3)
    rig.run(2.75)
    assert len(rig.broker.of_kind(ProtoOAReconcileReq)) == before

    rig.run(2)
    assert len(rig.broker.of_kind(ProtoOAReconcileReq)) == before + 1


def test_a_second_order_postpones_the_reconcile_that_is_waiting(rig: Rig) -> None:
    """To posisjoner tar T1 rett etter hverandre, og begge vil ha en
    avstemming. Svaret gjelder begge. Forventet: én avstemming, 3 s etter den
    siste bestillingen. Når den er gått ut, kan en ny bestilles."""
    rig.login()
    before = len(rig.broker.of_kind(ProtoOAReconcileReq))

    rig.bot.send_reconcile_in(3)
    rig.run(2)
    rig.bot.send_reconcile_in(3)
    rig.run(2.75)
    assert len(rig.broker.of_kind(ProtoOAReconcileReq)) == before

    rig.run(10)
    assert len(rig.broker.of_kind(ProtoOAReconcileReq)) == before + 1

    rig.bot.send_reconcile_in(3)
    rig.run(5)
    assert len(rig.broker.of_kind(ProtoOAReconcileReq)) == before + 2


def test_ordered_reconcile_does_not_disturb_a_new_login(rig: Rig) -> None:
    """Forbindelsen faller før den bestilte avstemmingen går ut. Forventet:
    ingenting sendes før innloggingen på den nye forbindelsen, og boten
    avstemmer der uansett."""
    rig.login()
    rig.bot.send_reconcile_in(3)
    rig.transport.lost(ConnectionDone())

    rig.run_until(_logged_in_on_second_connection(rig), timeout=30)
    rig.run(60)

    assert rig.broker.sent_before_login(rig.transport) == []
    assert rig.broker.of_kind(ProtoOAReconcileReq, conn=2)
    assert rig.fatal == []


def test_quote_is_as_old_as_its_last_move(rig: Rig) -> None:
    """Kursen rører seg, og står så stille mens megleren fortsetter å sende
    den. Forventet: alderen regnes fra den siste bevegelsen, også når bare
    bid eller ask endret seg. Et symbol uten kurs er uendelig gammelt."""
    rig.login()
    for quote in [(108_520, 108_530), (108_521, 108_530), (108_521, 108_531)]:
        rig.run(100)
        assert rig.bot.quote_age_sec(1) >= 90
        rig.broker.quotes[1] = quote
        rig.run(10)
        assert rig.bot.quote_age_sec(1) <= 10
    assert rig.bot.quote_age_sec(999) == math.inf


def test_quote_repeated_at_login_is_not_a_new_quote(rig: Rig) -> None:
    """Markedet stenger mens boten er frakoblet, på en annen kurs enn den
    boten så sist. Ved innlogging sender megleren siste kurs på nytt, én gang
    per abonnement. Forventet: boten kjenner kursen, men regner den ikke som
    ny før den rører seg, og hvert symbol for seg. Ellers ville den handlet
    på den i et stengt marked."""
    rig.login()
    rig.broker.quotes[1] = (108_520, 108_530)
    rig.run(10)
    assert rig.bot.quote_age_sec(1) <= 10

    rig.broker.quotes = {1: (108_600, 108_610), 2: (4_221_800, 4_226_000)}
    rig.broker.spot_interval = None
    rig.transport.lost(ConnectionDone())
    rig.run_until(_logged_in_on_second_connection(rig), timeout=30)
    rig.run(60)
    assert rig.bot.last_bid[1] == pytest.approx(1.086)
    assert rig.bot.last_bid[2] == pytest.approx(42.218)
    assert [rig.bot.quote_age_sec(sid) for sid in (1, 2)] == [math.inf, math.inf]

    rig.broker.quotes[1] = (108_601, 108_610)
    rig.broker.send_quote(rig.transport)
    rig.run(1)
    assert rig.bot.quote_age_sec(1) <= 1
    assert rig.bot.quote_age_sec(2) == math.inf


# ─────────────────────────────────────────────────────────────
# Config: nye terskler er bakoverkompatible
# ─────────────────────────────────────────────────────────────


def test_new_reconnect_thresholds_have_defaults_and_match_bundled_yaml() -> None:
    rc: Any = ReconnectConfig()
    assert rc.account_auth_timeout_sec == 180
    assert rc.stall_exit_sec == 120
    # Budsjettet er uendret.
    assert (rc.window_sec, rc.max_in_window) == (600, 5)
    bundled: Any = load_bot_config(REPO_ROOT / "config" / "bot.yaml").startup_only.reconnect
    assert bundled == rc


def test_bot_yaml_without_the_new_keys_still_loads() -> None:
    """En bot.yaml fra før endringen (bare budsjett-nøklene) skal laste og gi
    standardverdiene — boten må ikke krasje ved oppstart på gammel config."""
    old_yaml = "startup_only:\n  reconnect:\n    window_sec: 600\n    max_in_window: 5\n"
    cfg: Any = load_bot_config_from_yaml_string(old_yaml)
    assert cfg.startup_only.reconnect == BotConfig().startup_only.reconnect
    assert cfg.startup_only.reconnect.account_auth_timeout_sec == 180


def test_auth_timeout_default_leaves_room_in_the_reconnect_budget() -> None:
    """Hvert innloggings-tidsavbrudd gir én frakobling. Med standardverdiene
    skal de ikke fylle budsjettet: under megler-vedlikehold kommer det også
    vanlige frakoblinger, og to slike i samme vindu må det være plass til
    uten restart."""
    rc: Any = ReconnectConfig()
    timeouts_in_window = rc.window_sec // rc.account_auth_timeout_sec
    assert timeouts_in_window + 2 <= rc.max_in_window


def test_hourly_history_reaches_past_the_longest_closing_time(rig: Rig) -> None:
    """ATR på 1 time trenger 15 candles. I julen 2026 var Cocoa stengt fra
    torsdag 24. desember kl. 19 til mandag 28. kl. 10:45, og den har bare ni
    candles om dagen. Forventet: logger boten inn like før åpning, rekker den
    tilbake til ettermiddagen onsdag 23."""
    rig.login()

    asked = [r.payload for r in rig.broker.of_kind(ProtoOAGetTrendbarsReq)]
    hours = {
        (r.toTimestamp - r.fromTimestamp) / 3_600_000 for r in asked if r.period == cc.H1_PERIOD
    }

    assert hours and min(hours) >= 117


def test_requested_stop_after_many_breaks_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt fem brudd de siste ti minuttene, og at operatøren stopper boten:
    forbindelsen som rives under avslutningen er ikke brudd nr. seks. Ingen
    exit 79, og dermed ikke varsel om at boten feilet."""
    capture_bot_log(caplog)
    monkeypatch.setattr(cc, "reactor", MagicMock())
    bot = _bare_bot()
    bot._reconnect_times = [cc.time.time()] * 5

    bot._on_reactor_shutdown()
    bot._on_disconnected(MagicMock(), "reactor stopper")

    assert bot.fatal_exit_code is None
    assert len(bot._reconnect_times) == 5
    (line,) = log_lines(caplog, "[FRAKOBLET]")
    assert "boten avslutter" in line


def test_start_hooks_into_reactor_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """`start()` må melde seg på reactor-ens avslutning, før `run()`."""
    reactor = MagicMock()
    monkeypatch.setattr(cc, "Client", MagicMock())
    monkeypatch.setattr(cc, "reactor", reactor)
    monkeypatch.setattr(cc, "task", MagicMock())
    bot = _bare_bot()

    bot.start()

    hook = call.addSystemEventTrigger("before", "shutdown", bot._on_reactor_shutdown)
    assert reactor.mock_calls.index(hook) < reactor.mock_calls.index(call.run())


@pytest.mark.parametrize("key", ["account_auth_timeout_sec", "stall_exit_sec"])
def test_new_thresholds_must_be_positive(key: str) -> None:
    with pytest.raises(ValidationError):
        ReconnectConfig(**{key: 0})
