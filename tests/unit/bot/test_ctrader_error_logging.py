# pyright: reportAttributeAccessIssue=false, reportArgumentType=false
"""Logiske tester: feilsvar og tidsavbrudd fra megler skal synes i loggen.

Bakgrunn (gjennomgangen 2026-12-22): alle `ProtoOAErrorRes` utenfor
auth-lista gikk til en callback som ikke var koblet til noe, og `send()`
svelget tidsavbrudd. 22. des 2026 slo en BE/trail-amend ikke inn, og ingen
logglinje sier hvorfor. 12. des godkjente megler aldri konto-innloggingen i
fire timer — svaret (om det kom et) står ingen steder.

Testene kjører ekte `CtraderClient` + ekte `ctrader_open_api.Client` mot
falsk megler (ctrader_fakes.py), slik at koblingen mellom feilsvar og
forespørsel (clientMsgId) prøves mot biblioteket slik det faktisk er.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthReq,
    ProtoOAAmendPositionSLTPReq,
    ProtoOAApplicationAuthReq,
    ProtoOAClosePositionReq,
    ProtoOADealListByPositionIdReq,
    ProtoOAErrorRes,
    ProtoOAReconcileReq,
)
from twisted.internet.error import ConnectionDone

import bedrock.bot.ctrader_client as cc
from bedrock.bot.config import StartupOnlyConfig
from tests.unit.bot.ctrader_fakes import (
    ACCOUNT_ID,
    BOT_LOGGER,
    Rig,
    build_rig,
    capture_bot_log,
    log_lines,
)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Rig:
    """Innlogget bot der oppstarts-forespørslene er ferdige."""
    capture_bot_log(caplog)
    r = build_rig(monkeypatch)
    r.login()
    caplog.clear()
    return r


# ─────────────────────────────────────────────────────────────
# Feilsvar
# ─────────────────────────────────────────────────────────────


def test_error_response_gives_one_warning_with_code_description_and_request(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt at megler avviser en SL-endring med feilsvar: én WARNING-linje
    med feilkode, beskrivelse og hvilken forespørsel det gjaldt (type +
    posisjon). Callbacken `on_error_res` får fortsatt hendelsen."""
    seen: list[Any] = []
    rig.bot._callbacks.on_error_res = seen.append
    rig.broker.reject_once[ProtoOAAmendPositionSLTPReq] = (
        "POSITION_NOT_FOUND",
        "Position 17804016 not found",
    )

    rig.bot.amend_sl_tp(position_id=17804016, stop_loss=1.0855)
    rig.run(3)

    warnings = log_lines(caplog, "POSITION_NOT_FOUND", level=logging.WARNING)
    assert len(warnings) == 1
    assert "Position 17804016 not found" in warnings[0]
    assert "ProtoOAAmendPositionSLTPReq" in warnings[0]
    assert "positionId=17804016" in warnings[0]
    assert len(seen) == 1 and seen[0].errorCode == "POSITION_NOT_FOUND"
    assert rig.fatal == []


def test_error_response_without_known_request_is_still_logged(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Et feilsvar uten meldings-id (eller til en forespørsel vi ikke kjenner)
    skal også gi én WARNING med kode og beskrivelse."""
    err = ProtoOAErrorRes()
    err.ctidTraderAccountId = ACCOUNT_ID
    err.errorCode = "SERVER_IS_UNDER_MAINTENANCE"
    err.description = "Server is under maintenance"
    err.maintenanceEndTimestamp = 1_797_100_000

    rig.transport.deliver(err)
    rig.run(1)

    warnings = log_lines(caplog, "SERVER_IS_UNDER_MAINTENANCE", level=logging.WARNING)
    assert len(warnings) == 1
    assert "Server is under maintenance" in warnings[0]
    assert "ukjent forespørsel" in warnings[0]
    assert "vedlikehold til" in warnings[0]


def test_common_error_res_is_logged_and_not_reported_as_unhandled(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """`ProtoErrorRes` (payloadType 50) kommer fra proxy-laget og har samme
    felter. Den skal logges som feilsvar og gå til samme callback."""
    seen: list[Any] = []
    rig.bot._callbacks.on_error_res = seen.append

    rig.broker.push_common_error(rig.transport, "INVALID_REQUEST", "Malformed message")
    rig.run(1)

    warnings = log_lines(caplog, "INVALID_REQUEST", level=logging.WARNING)
    assert len(warnings) == 1 and "Malformed message" in warnings[0]
    assert log_lines(caplog, "Uhåndtert type") == []
    assert [e.errorCode for e in seen] == ["INVALID_REQUEST"]


def test_rejected_login_is_logged_without_leaking_the_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt at megler avviser konto-innloggingen (her: vedlikehold, som trolig
    var tilfellet 12. des 2026 15:35–19:42): feilsvaret skal stå i loggen med
    kode og forespørsel — og verken token eller app-hemmelighet skal stå der."""
    capture_bot_log(caplog)
    rig = build_rig(monkeypatch, access_token="HEMMELIG-TOKEN-123")
    rig.broker.valid_tokens = {"HEMMELIG-TOKEN-123"}
    rig.broker.account_auth_error = "SERVER_IS_UNDER_MAINTENANCE"

    rig.run(10)

    warnings = log_lines(caplog, "SERVER_IS_UNDER_MAINTENANCE", level=logging.WARNING)
    assert len(warnings) == 1
    assert "ProtoOAAccountAuthReq" in warnings[0]
    everything = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "HEMMELIG-TOKEN-123" not in everything
    assert "csecret" not in everything
    assert rig.fatal == []


def test_secrets_echoed_in_an_error_description_are_masked(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Skulle megler gjengi tokenet i beskrivelsen, skal det ikke havne i
    journalen."""
    err = ProtoOAErrorRes()
    err.ctidTraderAccountId = ACCOUNT_ID
    err.errorCode = "INVALID_REQUEST"
    err.description = "Bad token OLD-A for client secret csecret"

    rig.transport.deliver(err)
    rig.run(1)

    warnings = log_lines(caplog, "INVALID_REQUEST", level=logging.WARNING)
    assert len(warnings) == 1
    assert "OLD-A" not in warnings[0] and "csecret" not in warnings[0]


# ─────────────────────────────────────────────────────────────
# Tidsavbrudd
# ─────────────────────────────────────────────────────────────


def test_normal_startup_and_an_hour_of_operation_log_no_warnings(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """De nye logglinjene skal ikke gi støy når alt er som det skal. Gitt en
    vanlig oppstart (ca. 130 forespørsler gjennom bibliotekets kø på 5 i
    sekundet) og en time med frisk megler: ingen WARNING eller ERROR fra
    transport-laget, og ingen forespørsler igjen i oversikten."""
    capture_bot_log(caplog)
    rig = build_rig(monkeypatch)
    rig.login()

    rig.run(3600, step=0.5)

    noisy = [
        f"{rec.levelname} {rec.getMessage()}"
        for rec in caplog.records
        if rec.name == BOT_LOGGER and rec.levelno >= logging.WARNING
    ]
    assert noisy == []
    assert rig.bot._pending_requests == {}
    assert len(rig.endpoint.transports) == 1 and rig.fatal == []


def test_request_timeout_is_logged_with_message_type(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt at megler aldri svarer på en SL-endring: etter 30 s skal det stå
    én WARNING med meldingstype og posisjon. Kallerens Deferred fyrer med
    None som før (feilen svelges, men ikke i stillhet)."""
    rig.broker.silent.add(ProtoOAAmendPositionSLTPReq)
    results: list[Any] = []

    d = rig.bot.amend_sl_tp(position_id=17804016, stop_loss=1.0855)
    d.addCallback(results.append)
    rig.run(29)
    assert log_lines(caplog, "[TIDSAVBRUDD]") == []
    rig.run(3)

    lines = log_lines(caplog, "[TIDSAVBRUDD]", level=logging.WARNING)
    assert len(lines) == 1
    assert "ProtoOAAmendPositionSLTPReq" in lines[0]
    assert "positionId=17804016" in lines[0]
    assert "30" in lines[0]
    assert results == [None]


def test_heartbeat_timeouts_do_not_fill_the_log(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    """Botens hjerteslag (hvert 25. s) får aldri et svar med samme meldings-id
    og «tidsavbryter» derfor alltid. Gitt 20 min frisk forbindelse: ingen
    tidsavbrudd-linjer i det hele tatt."""
    rig.run(1200, step=0.5)

    assert log_lines(caplog, "[TIDSAVBRUDD]") == []
    assert log_lines(caplog, "Heartbeat") == []
    assert not rig.transport.dead


def test_answered_requests_leave_nothing_behind(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    """Besvarte forespørsler skal verken logges eller bli liggende i
    oversikten over ventende forespørsler."""
    rig.bot.amend_sl_tp(position_id=1, stop_loss=1.1)
    rig.bot.send_reconcile()
    rig.run(40)

    assert log_lines(caplog, "[TIDSAVBRUDD]") == []
    assert log_lines(caplog, "[FEILSVAR]") == []
    assert rig.bot._pending_requests == {}


def test_requests_lost_with_the_connection_are_named_once_not_one_line_each(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt to forespørsler uten svar idet forbindelsen faller: de nevnes i
    [FRAKOBLET]-linja (en amend som gikk tapt er viktig å se), og gir ikke en
    tidsavbrudd-linje hver 30 s senere."""
    rig.broker.silent.update({ProtoOAAmendPositionSLTPReq, ProtoOAClosePositionReq})
    rig.bot.amend_sl_tp(position_id=17804016, stop_loss=1.0855)
    rig.bot.close_position(position_id=17777623, volume=1000)
    rig.run(2)

    rig.transport.lost(ConnectionDone())
    rig.run(60)

    lines = log_lines(caplog, "[FRAKOBLET]")
    assert len(lines) == 1
    assert "ProtoOAAmendPositionSLTPReq positionId=17804016" in lines[0]
    assert "ProtoOAClosePositionReq positionId=17777623" in lines[0]
    assert log_lines(caplog, "[TIDSAVBRUDD]") == []


def test_order_request_made_without_login_is_logged_as_not_sent(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Gitt at nettet er nede og boten prøver å endre en stopp: forespørselen
    blir ikke sendt, og det skal synes — én WARNING som sier hvilken. Den
    skal heller ikke bli liggende og gå ut når forbindelsen er tilbake."""
    rig.endpoint.mode = "refuse"
    rig.transport.lost(ConnectionDone())
    rig.run(5)
    caplog.clear()

    result = rig.bot.amend_sl_tp(position_id=17804016, stop_loss=1.0855)
    rig.run(120)

    assert result is None
    assert log_lines(caplog, "[TIDSAVBRUDD]") == []
    not_sent = log_lines(caplog, "ikke sendt", level=logging.WARNING)
    assert len(not_sent) == 1
    assert "ProtoOAAmendPositionSLTPReq positionId=17804016" in not_sent[0]

    rig.endpoint.mode = "accept"
    rig.run_until(lambda: rig.logged_in() and not rig.transport.dead, timeout=200)
    rig.run(10)
    assert rig.broker.of_kind(ProtoOAAmendPositionSLTPReq) == []


def test_background_requests_without_connection_stay_quiet(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Avstemmingen hvert 15. min og andre bakgrunns-forespørsler skal ikke gi
    WARNING når nettet er nede — frakoblingen står allerede i loggen."""
    rig.endpoint.mode = "refuse"
    rig.transport.lost(ConnectionDone())
    rig.run(5)
    caplog.clear()

    rig.run(3600, step=1.0)

    assert log_lines(caplog, "[TIDSAVBRUDD]") == []
    assert log_lines(caplog, "ProtoOAReconcileReq", level=logging.WARNING) == []


def test_position_deals_lookup_still_reports_none_on_real_timeout(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """`request_position_deals` bygger på at `send()` gir None ved
    tidsavbrudd. Gitt at megler ikke svarer: `on_result(pos, None)` kalles
    etter 30 s, og tidsavbruddet står i loggen."""
    rig.broker.silent.add(ProtoOADealListByPositionIdReq)
    got: list[tuple[int, Any]] = []

    rig.bot.request_position_deals(42, 1000, 2000, lambda pid, deals: got.append((pid, deals)))
    rig.run(31)

    assert got == [(42, None)]
    lines = log_lines(caplog, "[TIDSAVBRUDD]", level=logging.WARNING)
    assert len(lines) == 1 and "ProtoOADealListByPositionIdReq" in lines[0]


def test_position_deals_lookup_delivers_deals_through_real_library(rig: Rig) -> None:
    got: list[tuple[int, Any]] = []

    rig.bot.request_position_deals(42, 1000, 2000, lambda pid, deals: got.append((pid, deals)))
    rig.run(3)

    assert got == [(42, [])]


# ─────────────────────────────────────────────────────────────
# Enhetsnivå
# ─────────────────────────────────────────────────────────────


def _bare_bot() -> cc.CtraderClient:
    creds = cc.CtraderCredentials(
        client_id="cid", client_secret="cs", access_token="tok", account_id=ACCOUNT_ID
    )
    return cc.CtraderClient(credentials=creds, demo=True, startup_config=StartupOnlyConfig())


def test_exception_while_sending_is_logged_as_warning(caplog: pytest.LogCaptureFixture) -> None:
    """En forespørsel som ikke kom av gårde fordi biblioteket kastet, ble
    logget på DEBUG — usynlig i drift. Nå WARNING med meldingstype."""
    capture_bot_log(caplog)
    bot = _bare_bot()
    lib = MagicMock()
    lib.send.side_effect = RuntimeError("boom")
    bot.client = lib
    bot._account_authed = True
    req = ProtoOAClosePositionReq()
    req.ctidTraderAccountId = ACCOUNT_ID
    req.positionId = 7
    req.volume = 100

    assert bot.send(req) is None

    lines = log_lines(caplog, "[SEND]", level=logging.WARNING)
    assert len(lines) == 1
    assert "ProtoOAClosePositionReq positionId=7" in lines[0] and "boom" in lines[0]


def test_only_login_messages_pass_before_the_account_is_logged_in(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Før kontoen er innlogget slipper `send()` bare innloggings-meldingene
    gjennom. En ordre-forespørsel som stoppes gir WARNING, en
    bakgrunns-forespørsel bare DEBUG."""
    capture_bot_log(caplog)
    bot = _bare_bot()
    lib = MagicMock()
    bot.client = lib
    close = ProtoOAClosePositionReq()
    close.ctidTraderAccountId = ACCOUNT_ID
    close.positionId = 7
    close.volume = 100

    assert bot.send(ProtoOAApplicationAuthReq()) is lib.send.return_value
    assert bot.send(ProtoOAAccountAuthReq()) is lib.send.return_value
    assert lib.send.call_count == 2
    assert bot.send(ProtoOAReconcileReq()) is None
    assert bot.send(close) is None
    assert lib.send.call_count == 2

    warnings = log_lines(caplog, "ikke sendt", level=logging.WARNING)
    assert len(warnings) == 1 and "ProtoOAClosePositionReq positionId=7" in warnings[0]
    quiet = log_lines(caplog, "ProtoOAReconcileReq", level=logging.DEBUG)
    assert len(quiet) == 1 and "ikke sendt" in quiet[0]

    bot._account_authed = True
    assert bot.send(close) is lib.send.return_value
    assert lib.send.call_count == 3


def test_error_logging_never_raises_on_odd_events(caplog: pytest.LogCaptureFixture) -> None:
    """Loggingen kjører i reactor-callbacken for innkommende meldinger og må
    tåle alt — også et objekt uten de forventede feltene."""
    capture_bot_log(caplog)
    bot = _bare_bot()

    bot._on_error_res(object())  # skal ikke kaste
    bot._on_error_res(MagicMock())  # skal ikke kaste

    assert len(log_lines(caplog, "[FEILSVAR]", level=logging.WARNING)) == 2
