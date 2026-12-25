# pyright: reportAttributeAccessIssue=false, reportArgumentType=false
"""Logiske tester: full innlogging (applikasjon → konto) etter token-bytte.

Bakgrunn (gjennomgangen 2026-12-22):
- 12. des 2026 00:53:13 løp tokenet ut. Boten fornyet det og sendte bare
  applikasjons-innloggingen på nytt på den åpne forbindelsen. Megler svarte
  ikke med godkjenning (applikasjonen var alt innlogget), konto-innloggingen
  med nytt token ble aldri sendt, og boten sto uten kontotilgang i 10,5 timer
  mens spot-data fortsatte å komme.
- Engangs-flaggene for disk-reload og refresh ble aldri nullstilt: neste
  token-feil i samme prosess ga exit 78, som systemd aldri restarter
  (boten var død 11.–24. nov 2026).
- Auth-kodelista hadde fire navn som ikke finnes i protokollen, og melding
  2164/2147 ble bare logget som «Uhåndtert type».

Alt som berører tokens er falskt: `load_secrets`, `update_secrets_env_var`
og `refresh_ctrader_access_token` byttes ut i `build_rig`.
"""

from __future__ import annotations

from itertools import pairwise
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from ctrader_open_api.messages.OpenApiCommonModelMessages_pb2 import ProtoErrorCode
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthReq,
    ProtoOAApplicationAuthReq,
    ProtoOAErrorRes,
    ProtoOAReconcileReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAErrorCode
from twisted.internet.error import ConnectionDone

import bedrock.bot.ctrader_client as cc
from bedrock.bot.config import StartupOnlyConfig
from tests.unit.bot.ctrader_fakes import (
    ACCOUNT_ID,
    Rig,
    build_rig,
    capture_bot_log,
    log_lines,
)

ACCESS_KEY = "CTRADER_ACCESS_TOKEN"
REFRESH_KEY = "CTRADER_REFRESH_TOKEN"


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Rig:
    capture_bot_log(caplog)
    r = build_rig(monkeypatch)
    # Disk = minne ved start, som i drift.
    r.disk.update({ACCESS_KEY: "OLD-A", REFRESH_KEY: "OLD-R"})
    return r


def _expire_token(rig: Rig, *, new_valid: str) -> None:
    """Tokenet i bruk løper ut hos megler; `new_valid` er det eneste gyldige.
    Megler oppdager det på neste konto-forespørsel (her: en avstemming)."""
    rig.broker.valid_tokens = {new_valid}
    rig.bot.send_reconcile()


def _wait_logged_in_with(rig: Rig, token: str, timeout: float = 600) -> float:
    """Kjør til megler har godkjent en konto-innlogging med `token` og boten
    har gått videre på den forbindelsen."""

    def _done() -> bool:
        tokens = rig.broker.account_auth_tokens()
        return bool(tokens) and tokens[-1][1] == token and rig.logged_in(tokens[-1][0])

    return rig.run_until(_done, timeout=timeout)


# ─────────────────────────────────────────────────────────────
# Token utløper midt i en økt
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("style", ["event+error", "error", "event"])
def test_token_expiring_mid_session_ends_with_account_logged_in_on_new_token(
    rig: Rig, style: str
) -> None:
    """Gitt en innlogget økt der tokenet løper ut (megler sender 2164 og/eller
    feilsvar med token-kode): boten fornyer tokenet (falsk OAuth), og
    konto-innloggingen sendes med det NYE tokenet innen sekunder. Etter
    vellykket innlogging er engangs-flaggene nullstilt."""
    rig.login()
    rig.broker.expiry_style = style
    rig.refresh_results.append(("NEW-A", "NEW-R"))

    _expire_token(rig, new_valid="NEW-A")
    took = _wait_logged_in_with(rig, "NEW-A")

    assert took < 15, f"ny konto-innlogging tok {took:.0f} s"
    assert rig.refresh_calls == ["OLD-R"]
    assert (ACCESS_KEY, "NEW-A") in rig.secret_writes
    assert (REFRESH_KEY, "NEW-R") in rig.secret_writes
    assert rig.bot._creds.access_token == "NEW-A"
    assert rig.bot._creds.refresh_token == "NEW-R"
    assert rig.bot._refresh_attempted is False
    assert rig.bot._disk_reload_attempted is False
    assert rig.fatal == []
    # Applikasjons-innlogging sendes aldri to ganger på samme forbindelse.
    for tr in rig.endpoint.transports:
        assert len(rig.broker.of_kind(ProtoOAApplicationAuthReq, conn=tr.number)) <= 1
    rig.run_until(lambda: rig.ready(), timeout=10)


def test_second_token_expiry_later_in_the_same_process_is_handled_again(rig: Rig) -> None:
    """Gitt at tokenet er fornyet én gang og innloggingen lyktes: en ny
    token-feil senere i samme prosess (neste utløp, ca. 30 dager etter) skal
    håndteres på samme måte — ikke gi exit 78."""
    rig.login()
    rig.refresh_results.extend([("NEW-A", "NEW-R"), ("NEW2-A", "NEW2-R")])
    _expire_token(rig, new_valid="NEW-A")
    _wait_logged_in_with(rig, "NEW-A")
    rig.run(700, step=0.5)  # forbi reconnect-vinduet på 600 s

    _expire_token(rig, new_valid="NEW2-A")
    took = _wait_logged_in_with(rig, "NEW2-A")

    assert took < 15
    assert rig.refresh_calls == ["OLD-R", "NEW-R"]
    assert rig.bot._creds.access_token == "NEW2-A"
    assert rig.fatal == []


def test_token_rotated_by_another_process_is_picked_up_from_disk_without_refresh(
    rig: Rig,
) -> None:
    """Disk-reload-stien: tokens deles med et annet prosjekt som også fornyer
    dem. Gitt at secrets.env har nyere tokens enn prosessen når megler avviser
    tokenet: konto-innloggingen gjøres med tokenet fra disk, uten OAuth-kall."""
    rig.login()
    rig.disk.update({ACCESS_KEY: "DISK-A", REFRESH_KEY: "DISK-R"})

    _expire_token(rig, new_valid="DISK-A")
    took = _wait_logged_in_with(rig, "DISK-A")

    assert took < 15
    assert rig.refresh_calls == []
    assert rig.secret_writes == []
    assert rig.bot._creds.refresh_token == "DISK-R"
    assert rig.bot._disk_reload_attempted is False, "nullstilt etter vellykket innlogging"
    assert rig.fatal == []


def test_stale_token_at_startup_is_replaced_from_disk_within_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """11. nov 2026: prosessen hadde et utdatert token i minnet, disk hadde
    gyldige. Gitt samme situasjon ved (re)tilkobling: megler avviser
    konto-innloggingen, boten leser disk og logger inn med det — innen
    sekunder, ikke etter fem minutters watchdog-runde."""
    rig = build_rig(monkeypatch, access_token="STALE-A")
    rig.disk.update({ACCESS_KEY: "DISK-A", REFRESH_KEY: "DISK-R"})
    rig.broker.valid_tokens = {"DISK-A"}

    took = _wait_logged_in_with(rig, "DISK-A")

    assert took < 15
    assert [tok for _conn, tok in rig.broker.account_auth_tokens()] == ["STALE-A", "DISK-A"]
    assert rig.refresh_calls == []
    assert rig.fatal == []


# ─────────────────────────────────────────────────────────────
# Token virkelig dødt → exit 78, ingen løkke
# ─────────────────────────────────────────────────────────────


def test_dead_refresh_token_gives_exit_78_and_no_loop(rig: Rig) -> None:
    """Gitt at OAuth avviser refresh-tokenet (som 11. nov 2026: «ACCESS_DENIED»)
    og disk ikke har noe nyere: exit 78 som før — operatør må lage nytt token.
    Ingen nye refresh-forsøk etterpå."""
    rig.login()
    rig.refresh_results.append(cc.RefreshTokenError(200, "{'errorCode': 'ACCESS_DENIED'}"))

    _expire_token(rig, new_valid="FINNES-IKKE")
    rig.run_until(lambda: rig.fatal != [], timeout=60)

    assert rig.fatal[0] == 78
    rig.run(600, step=0.5)
    assert set(rig.fatal) == {78}
    assert rig.refresh_calls == ["OLD-R"], "ett refresh-forsøk, ingen løkke mot OAuth"
    assert rig.secret_writes == []


@pytest.mark.parametrize("written_after", [0.0, 0.25, 2.0])
def test_token_renewed_by_the_other_program_a_moment_before_is_picked_up(
    rig: Rig, written_after: float
) -> None:
    """Boten og Regnbue våkner samtidig med utløpt token. Regnbue fornyer
    først, så botens fornyelse avslås, og de nye tokenene kommer på disk et
    øyeblikk senere. Forventet: boten logger inn med dem. (Før: exit 78, som
    aldri restartes, med gyldige tokens på disk — som 11.–24. nov 2026.)"""
    rig.login()
    rig.refresh_results.append(cc.RefreshTokenError(200, "{'errorCode': 'ACCESS_DENIED'}"))
    _expire_token(rig, new_valid="REGNBUE-A")
    rig.run_until(lambda: rig.refresh_calls != [], timeout=60, step=0.05)

    rig.clock.callLater(
        written_after,
        lambda: rig.disk.update({ACCESS_KEY: "REGNBUE-A", REFRESH_KEY: "REGNBUE-R"}),
    )
    took = _wait_logged_in_with(rig, "REGNBUE-A")

    assert took < 15
    assert rig.fatal == []
    assert rig.refresh_calls == ["OLD-R"]
    assert rig.secret_writes == [], "boten skal ikke skrive over tokenene Regnbue lagret"
    assert rig.bot._creds.refresh_token == "REGNBUE-R"


@pytest.mark.parametrize("status", [None, 429, 503])
def test_oauth_server_not_answering_is_retried_at_a_calm_pace(
    rig: Rig, caplog: pytest.LogCaptureFixture, status: int | None
) -> None:
    """Nettfeil, 429 eller 5xx fra OAuth sier ingenting om tokenet. Gitt to
    slike og deretter et svar: ingen exit, og minst innloggingsfristen
    (180 s) mellom forsøkene, så det ikke blir en tett løkke."""
    rig.login()
    down = cc.RefreshTokenError(status, "nede")
    rig.refresh_results.extend([down, down, ("NEW-A", "NEW-R")])
    _expire_token(rig, new_valid="NEW-A")

    rig.run_until(lambda: len(rig.refresh_calls) == 1, timeout=60)
    second = rig.run_until(lambda: len(rig.refresh_calls) == 2, timeout=600)
    third = rig.run_until(lambda: len(rig.refresh_calls) == 3, timeout=600)
    _wait_logged_in_with(rig, "NEW-A")

    assert 180 <= second <= 230
    assert 180 <= third <= 230
    assert rig.fatal == []
    assert len(log_lines(caplog, "OAuth-serveren svarte ikke")) == 2


def test_oauth_is_not_hammered_when_broker_closes_after_the_rejected_login(rig: Rig) -> None:
    """OAuth er nede, og megler lukker forbindelsen et halvt minutt etter hver
    avvist innlogging. Biblioteket kobler da til igjen lenge før
    innloggingsfristen. Forventet: fortsatt minst 180 s mellom kallene til
    OAuth. (Uten egen pause: et nytt kall ved hver tilkobling.)"""
    rig.login()
    rig.refresh_results.extend([cc.RefreshTokenError(429, "for mange kall")] * 20)
    called_at: list[float] = []
    real_answer = rig.broker._answer

    def _answer_and_close(tr: Any, payload: Any, msg_id: Any) -> None:
        real_answer(tr, payload, msg_id)
        rejected = isinstance(payload, ProtoOAAccountAuthReq)
        if rejected and payload.accessToken not in rig.broker.valid_tokens:
            rig.clock.callLater(100, tr.lost, ConnectionDone())

    rig.broker._answer = _answer_and_close
    _expire_token(rig, new_valid="FINNES-IKKE")
    for _ in range(1800):
        before = len(rig.refresh_calls)
        rig.run(1, step=0.5)
        if len(rig.refresh_calls) > before:
            called_at.append(rig.clock.seconds())

    gaps = [b - a for a, b in pairwise(called_at)]
    assert len(gaps) >= 3
    assert min(gaps) >= 179
    assert 78 not in rig.fatal


def test_several_token_errors_on_one_connection_give_one_oauth_call(rig: Rig) -> None:
    """Tre forespørsler i lufta når tokenet løper ut gir tre feilsvar i samme
    segment. OAuth svarer ikke på det første. Forventet: de to andre gir ikke
    hvert sitt kall (som hver kan stoppe boten i 15 s)."""
    rig.login()
    rig.refresh_results.extend([cc.RefreshTokenError(None, "nettverksfeil")] * 5)
    rig.broker.valid_tokens = set()
    tr = rig.transport
    tr.session.account_authed = False
    errors = []
    for _ in range(3):
        err = ProtoOAErrorRes()
        err.ctidTraderAccountId = ACCOUNT_ID
        err.errorCode = "OA_AUTH_TOKEN_EXPIRED"
        errors.append((err, None))

    tr.deliver_many(errors)

    assert len(rig.refresh_calls) == 1
    assert rig.fatal == []


def test_refreshed_token_that_is_also_rejected_gives_exit_78_after_one_refresh(rig: Rig) -> None:
    """Vernet mot evig refresh-løkke: flaggene nullstilles bare av en
    VELLYKKET konto-innlogging. Gitt at megler avviser også det nye tokenet:
    exit 78 etter ett refresh-kall."""
    rig.login()
    rig.refresh_results.append(("NEW-A", "NEW-R"))

    _expire_token(rig, new_valid="FINNES-IKKE")
    rig.run_until(lambda: rig.fatal != [], timeout=60)

    assert rig.fatal[0] == 78
    assert rig.refresh_calls == ["OLD-R"]
    assert [tok for _conn, tok in rig.broker.account_auth_tokens()][-1] == "NEW-A"


def test_two_token_errors_in_one_segment_use_only_one_refresh(rig: Rig) -> None:
    """Gitt to forespørsler i lufta når tokenet løper ut, slik at megler
    sender to feilsvar med token-kode rett etter hverandre: det andre gjelder
    samme hendelse og skal ikke bruke opp engangs-forsøket og gi exit 78."""
    rig.login()
    rig.refresh_results.append(("NEW-A", "NEW-R"))
    rig.broker.valid_tokens = {"NEW-A"}
    tr = rig.transport
    tr.session.account_authed = False
    err1, err2 = ProtoOAErrorRes(), ProtoOAErrorRes()
    for err in (err1, err2):
        err.ctidTraderAccountId = ACCOUNT_ID
        err.errorCode = "OA_AUTH_TOKEN_EXPIRED"
        err.description = "Access token expired"

    tr.deliver_many([(err1, None), (err2, None)])
    took = _wait_logged_in_with(rig, "NEW-A")

    assert took < 15
    assert rig.refresh_calls == ["OLD-R"]
    assert rig.fatal == []


# ─────────────────────────────────────────────────────────────
# 2164 / 2147: megler dropper konto-sesjonen
# ─────────────────────────────────────────────────────────────


def test_account_disconnect_event_gives_immediate_relogin_with_same_token(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt 2164 (megler har lukket konto-sesjonen) mens tokenet fortsatt er
    gyldig: boten logger inn på nytt straks med samme token — ikke etter fem
    minutters spot-stillhet, og uten å røre tokens."""
    rig.login()

    rig.broker.push_account_disconnect(rig.transport)
    took = rig.run_until(
        lambda: len(rig.endpoint.transports) == 2 and rig.logged_in(2), timeout=600
    )

    assert took < 10
    assert rig.broker.account_auth_tokens() == [(1, "OLD-A"), (2, "OLD-A")]
    assert rig.refresh_calls == [] and rig.disk_reads == []
    assert log_lines(caplog, "Uhåndtert type: 2164") == []
    assert rig.fatal == []


def test_account_disconnect_event_for_another_account_is_ignored(rig: Rig) -> None:
    rig.login()

    rig.broker.push_account_disconnect(rig.transport, account_id=999)
    rig.run(60, step=0.5)

    assert len(rig.endpoint.transports) == 1
    assert rig.transport.abort_called == 0 and not rig.transport.dead
    assert rig.bot._account_authed is True


def test_token_invalidated_event_leads_to_login_with_tokens_from_disk(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt 2147 (tokenet er ugyldiggjort fordi en annen prosess fornyet det)
    og at den andre prosessen har skrevet de nye tokenene til secrets.env:
    boten logger inn på nytt, får avslag på det gamle tokenet, leser disk og
    logger inn med det nye. Ingen OAuth-refresh herfra."""
    rig.login()
    rig.disk.update({ACCESS_KEY: "ROT-A", REFRESH_KEY: "ROT-R"})
    rig.broker.valid_tokens = {"ROT-A"}

    rig.broker.push_token_invalidated(rig.transport)
    took = _wait_logged_in_with(rig, "ROT-A")

    assert took < 20
    assert [tok for _conn, tok in rig.broker.account_auth_tokens()] == ["OLD-A", "OLD-A", "ROT-A"]
    assert rig.refresh_calls == []
    assert log_lines(caplog, "Uhåndtert type: 2147") == []
    assert rig.fatal == []


# ─────────────────────────────────────────────────────────────
# «Ikke innlogget»-koder → ny innlogging, ikke exit 78
# ─────────────────────────────────────────────────────────────


def test_not_authorized_error_on_logged_in_session_gives_relogin_not_exit(rig: Rig) -> None:
    """Gitt at megler har mistet konto-sesjonen uten å si fra, og svarer
    ACCOUNT_NOT_AUTHORIZED på en avstemming: boten logger inn på nytt med
    samme token. Ingen token-bytte, ingen exit."""
    rig.login()
    rig.transport.session.account_authed = False

    rig.bot.send_reconcile()
    took = rig.run_until(
        lambda: len(rig.endpoint.transports) == 2 and rig.logged_in(2), timeout=600
    )

    assert took < 10
    assert rig.broker.account_auth_tokens() == [(1, "OLD-A"), (2, "OLD-A")]
    assert rig.refresh_calls == [] and rig.disk_reads == []
    assert rig.fatal == []


def test_two_not_authorized_answers_in_one_segment_give_one_relogin(rig: Rig) -> None:
    """Gitt to forespørsler i lufta når megler har mistet konto-sesjonen, slik
    at to «ikke innlogget»-svar kommer rett etter hverandre: én ny innlogging,
    og den nye forbindelsen får stå."""
    rig.login()
    old = rig.transport
    old.session.account_authed = False
    errors: list[tuple[Any, str | None]] = []
    for code in ("ACCOUNT_NOT_AUTHORIZED", "CH_CLIENT_NOT_AUTHENTICATED"):
        err = ProtoOAErrorRes()
        err.ctidTraderAccountId = ACCOUNT_ID
        err.errorCode = code
        err.description = "Not authorized"
        errors.append((err, None))

    old.deliver_many(errors)
    took = rig.run_until(
        lambda: len(rig.endpoint.transports) == 2 and rig.logged_in(2), timeout=600
    )
    rig.run(240, step=0.5)

    assert took < 10
    assert old.abort_called == 1
    assert len(rig.endpoint.transports) == 2
    assert rig.transport.abort_called == 0 and not rig.transport.dead
    assert rig.refresh_calls == [] and rig.disk_reads == []
    assert rig.fatal == []


def test_not_authorized_answer_while_a_login_is_pending_does_not_restart_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gitt at megler svarer «ikke innlogget» mens innloggingen pågår (12. des
    2026 15:35–19:42 godkjente megler ikke kontoen på fire timer): boten skal
    ikke rive forbindelsen og prøve på nytt hvert 4. sekund — det ville brukt
    opp reconnect-budsjettet og gitt exit 79 i løkke. Fristen for
    konto-innlogging styrer takten."""
    rig = build_rig(monkeypatch)
    rig.broker.account_auth_error = "ACCOUNT_NOT_AUTHORIZED"

    rig.run(100, step=0.5)

    assert len(rig.endpoint.transports) == 1
    assert rig.transport.abort_called == 0 and not rig.transport.dead

    rig.run(500, step=0.5)

    assert 3 <= len(rig.endpoint.transports) <= 4, "ny forbindelse ca. hvert 210. s"
    assert rig.refresh_calls == [] and rig.disk_reads == []
    assert rig.fatal == []


def test_nothing_but_login_is_sent_before_the_account_is_logged_in(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt at forbindelsen faller 10 s etter [KLAR], mens oppstarts-
    forespørslene (abonnement og historikk, ca. 115 s) fortsatt fyrer etter
    planen: på den nye forbindelsen skal boten ikke sende annet enn
    innlogging før megler har godkjent kontoen. (Før ble de gamle
    forespørslene holdt igjen av biblioteket og sendt FORAN innloggingen.)"""
    rig.login(settle=False)
    rig.run(10)
    rig.transport.lost(ConnectionDone())

    rig.run_until(lambda: len(rig.endpoint.transports) == 2 and rig.ready(2), timeout=60)
    rig.run(240, step=0.5)

    new = rig.transport
    assert rig.broker.sent_before_login(new) == []
    assert log_lines(caplog, "[FEILSVAR]") == []
    assert len(rig.endpoint.transports) == 2
    assert new.abort_called == 0 and not new.dead
    assert rig.bot._account_authed is True
    assert rig.fatal == []


def test_request_made_while_disconnected_is_not_delivered_after_the_next_login(
    rig: Rig,
) -> None:
    """Gitt en avstemming som blir forsøkt sendt mens boten er frakoblet:
    den skal ikke bli liggende og gå ut på neste forbindelse (foran
    innloggingen). Avstemmingen etter ny innlogging er den som gjelder."""
    rig.login()
    rig.transport.lost(ConnectionDone())
    n0 = len(rig.broker.of_kind(ProtoOAReconcileReq))

    rig.bot.send_reconcile()
    rig.run_until(lambda: len(rig.endpoint.transports) == 2 and rig.logged_in(2), timeout=60)

    assert rig.broker.sent_before_login(rig.transport) == []
    assert len(rig.broker.of_kind(ProtoOAReconcileReq)) == n0


# ─────────────────────────────────────────────────────────────
# Kodelistene mot protokollen
# ─────────────────────────────────────────────────────────────


def test_every_auth_code_in_the_lists_exists_in_the_protocol() -> None:
    """Fire av sju navn i den gamle lista fantes ikke i protokollen og kunne
    aldri treffe. Alle navn skal finnes i den installerte pakkas enum."""
    known = set(ProtoOAErrorCode.keys()) | set(ProtoErrorCode.keys())
    listed = set(cc.AUTH_FATAL_ERROR_CODES) | set(cc.AUTH_RELOGIN_ERROR_CODES)
    assert listed - known == set()
    assert cc.AUTH_FATAL_ERROR_CODES.isdisjoint(cc.AUTH_RELOGIN_ERROR_CODES)


def test_real_token_and_login_codes_are_covered() -> None:
    assert {"OA_AUTH_TOKEN_EXPIRED", "CH_ACCESS_TOKEN_INVALID", "CH_CLIENT_AUTH_FAILURE"} <= set(
        cc.AUTH_FATAL_ERROR_CODES
    )
    assert {"ACCOUNT_NOT_AUTHORIZED", "CH_CLIENT_NOT_AUTHENTICATED"} <= set(
        cc.AUTH_RELOGIN_ERROR_CODES
    )


# ─────────────────────────────────────────────────────────────
# Enhetsnivå: flaggene
# ─────────────────────────────────────────────────────────────


def _bare_bot(refresh_token: str | None = "r") -> cc.CtraderClient:
    creds = cc.CtraderCredentials(
        client_id="cid",
        client_secret="cs",
        access_token="tok",
        account_id=ACCOUNT_ID,
        refresh_token=refresh_token,
    )
    return cc.CtraderClient(credentials=creds, demo=True, startup_config=StartupOnlyConfig())


def test_successful_account_login_resets_the_one_shot_flags() -> None:
    bot = _bare_bot()
    bot._refresh_attempted = True
    bot._disk_reload_attempted = True

    with patch.object(bot, "send"):
        bot._on_account_auth(SimpleNamespace(ctidTraderAccountId=ACCOUNT_ID))

    assert bot._refresh_attempted is False
    assert bot._disk_reload_attempted is False
    assert bot._account_authed is True


def test_login_approval_on_an_aborted_connection_is_ignored() -> None:
    """Et «godkjent» som kommer på en forbindelse boten alt har avbrutt skal
    verken regnes som innlogging eller nullstille engangs-flaggene."""
    bot = _bare_bot()
    bot._refresh_attempted = True
    bot._reconnecting = True

    with patch.object(bot, "send") as send:
        bot._on_account_auth(SimpleNamespace(ctidTraderAccountId=ACCOUNT_ID))

    assert bot._account_authed is False
    assert bot._refresh_attempted is True
    send.assert_not_called()


def test_flags_survive_a_failed_login_attempt() -> None:
    """Uten vellykket konto-innlogging mellom to token-feil står flaggene:
    første feil bruker disk-reload + refresh, andre gir exit 78."""
    bot = _bare_bot()
    err: Any = SimpleNamespace(errorCode="CH_ACCESS_TOKEN_INVALID", description="")
    with (
        patch("bedrock.bot.ctrader_client.load_secrets", return_value={}),
        patch(
            "bedrock.bot.ctrader_client.refresh_ctrader_access_token",
            return_value={"access_token": "n", "refresh_token": "nr"},
        ) as refresh,
        patch("bedrock.bot.ctrader_client.update_secrets_env_var"),
        patch.object(bot, "_fatal_exit") as fatal,
    ):
        bot._on_error_res(err)
        fatal.assert_not_called()
        bot._on_error_res(err)  # ingen vellykket innlogging imellom

    fatal.assert_called_once_with(78)
    assert refresh.call_count == 1


def test_reconcile_request_is_what_reveals_the_expiry(rig: Rig) -> None:
    """Dokumenterer forløpet 12. des 2026: megler oppdaget utløpet først da
    boten sendte neste konto-forespørsel (avstemmingen hvert 15. min)."""
    rig.login()
    rig.refresh_results.append(("NEW-A", "NEW-R"))
    rig.broker.valid_tokens = {"NEW-A"}
    n0 = len(rig.broker.of_kind(ProtoOAReconcileReq))

    took = _wait_logged_in_with(rig, "NEW-A", timeout=1000)

    assert len(rig.broker.of_kind(ProtoOAReconcileReq)) > n0
    assert took <= 915, "senest ved neste periodiske avstemming (900 s) + innlogging"
    assert rig.fatal == []
