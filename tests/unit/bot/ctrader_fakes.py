# pyright: reportAttributeAccessIssue=false, reportArgumentType=false
# ctrader-open-api leverer ingen type-stubs for proto-symbolene (se
# toppen av src/bedrock/bot/ctrader_client.py).

"""Falsk megler, transport og klokke for testene av `bot.ctrader_client`.

Ingen nett, ingen ekte secrets, ingen ekte OAuth. Det som er EKTE:
`CtraderClient`, `ctrader_open_api.Client` (med `TcpProtocol` og
sende-køen) og Twisteds `ClientService` med tilstandsmaskinen sin. Det som
er byttet ut: endepunktet (TCP), transporten, megleren i andre enden og
klokka (`twisted.internet.task.Clock`).

Endepunktet oppfører seg som det ekte på ett viktig punkt: forbindelsen
leveres ETTER at `connect()` har returnert, slik at botens
`_on_connected` kjører utenfor ClientService sin tilstandsovergang.
(Automat nekter `whenConnected()` midt i en overgang; et synkront falskt
endepunkt gjør derfor at innloggingen aldri blir sendt.)

Brukes av test_ctrader_reconnect.py, test_ctrader_token_relogin.py,
test_ctrader_error_logging.py, test_ctrader_message_ids.py og
tests/logical/test_bot_balance.py.
"""

from __future__ import annotations

import logging
import struct
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from ctrader_open_api import Client, Protobuf, TcpProtocol
from ctrader_open_api.factory import Factory
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import (
    ProtoErrorRes,
    ProtoHeartbeatEvent,
    ProtoMessage,
)
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthReq,
    ProtoOAAccountAuthRes,
    ProtoOAAccountDisconnectEvent,
    ProtoOAAccountsTokenInvalidatedEvent,
    ProtoOAAmendPositionSLTPReq,
    ProtoOAApplicationAuthReq,
    ProtoOAApplicationAuthRes,
    ProtoOACancelOrderReq,
    ProtoOAClosePositionReq,
    ProtoOADealListByPositionIdReq,
    ProtoOADealListByPositionIdRes,
    ProtoOAErrorRes,
    ProtoOAExecutionEvent,
    ProtoOAGetTrendbarsReq,
    ProtoOAGetTrendbarsRes,
    ProtoOANewOrderReq,
    ProtoOAReconcileReq,
    ProtoOAReconcileRes,
    ProtoOASpotEvent,
    ProtoOASubscribeLiveTrendbarReq,
    ProtoOASubscribeLiveTrendbarRes,
    ProtoOASubscribeSpotsReq,
    ProtoOASubscribeSpotsRes,
    ProtoOASymbolByIdReq,
    ProtoOASymbolByIdRes,
    ProtoOASymbolsListReq,
    ProtoOASymbolsListRes,
    ProtoOATraderReq,
    ProtoOATraderRes,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType
from twisted.application.internet import ClientService
from twisted.internet import defer, task
from twisted.internet.error import (
    ConnectError,
    ConnectionDone,
    ConnectionLost,
)
from twisted.python.failure import Failure

import bedrock.bot.ctrader_client as cc
from bedrock.bot.config import StartupOnlyConfig
from bedrock.bot.instruments import INSTRUMENT_MAP, PRICE_FEED_MAP

ACCOUNT_ID = 4242
BOT_LOGGER = "bedrock.bot.ctrader"
# Oppstarts-forespørslene går ut over ca. 115 s etter [KLAR].
STARTUP_SEC = 130

# Et vilkårlig, realistisk starttidspunkt for den falske klokka.
_EPOCH = 1_797_000_000.0


class FakeReactor(task.Clock):
    """`task.Clock` pluss det bot-koden bruker av reactor utover callLater."""

    running = True

    def __init__(self) -> None:
        super().__init__()
        self.rightNow = _EPOCH
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


@dataclass
class Session:
    """Meglerens bilde av én forbindelse."""

    app_authed: bool = False
    account_authed: bool = False
    token: str = ""
    # Når megler godkjente konto-innloggingen på forbindelsen (falsk klokke).
    authed_at: float | None = None


class FakeTransport:
    """Én TCP-forbindelse sett fra boten."""

    def __init__(self, endpoint: FakeEndpoint, proxy: Any, number: int) -> None:
        self.endpoint = endpoint
        self.clock = endpoint.clock
        self.proxy = proxy
        self.number = number
        self.session = Session()
        self.dead = False  # connectionLost er levert til boten
        # Motparten svarer ikke lenger: ingenting vi skriver kommer fram,
        # ingenting kommer tilbake, og en høflig lukking blir aldri fullført.
        self.peer_silent = False
        # Sekunder til kjernen gir opp en høflig lukking mot død motpart
        # (tcp_retries2 ≈ 995 s). None = aldri.
        self.kernel_gives_up_after: float | None = None
        # abortConnection biter ikke (fastlåst transport — skal aldri skje,
        # men fristen i boten må tåle det).
        self.abort_ignored = False
        self.aborted = False  # abortConnection har slått inn: leser ikke mer
        self.lose_called = 0
        self.abort_called = 0
        self.lost_reason: Exception | None = None
        self._inbuf = b""

    # ── det protokollen bruker av ITransport ──
    def write(self, data: bytes) -> None:
        if self.dead or self.peer_silent:
            return
        self._inbuf += data
        while len(self._inbuf) >= 4:
            (length,) = struct.unpack("!I", self._inbuf[:4])
            if len(self._inbuf) < 4 + length:
                break
            frame, self._inbuf = self._inbuf[4 : 4 + length], self._inbuf[4 + length :]
            msg = ProtoMessage()
            msg.ParseFromString(frame)
            self.endpoint.broker.on_message(self, msg)

    def writeSequence(self, seq: Any) -> None:
        self.write(b"".join(seq))

    def getPeer(self) -> None:
        return None

    def getHost(self) -> None:
        return None

    def loseConnection(self) -> None:
        """Høflig lukking, som TLS: venter på motpartens svar."""
        self.lose_called += 1
        if self.peer_silent:
            if self.kernel_gives_up_after is not None:
                self.clock.callLater(self.kernel_gives_up_after, self.lost, ConnectionLost())
            return
        self.clock.callLater(0.03, self.lost, ConnectionDone())

    def abortConnection(self) -> None:
        """Lokal avbrytelse: forbindelsen er borte i neste reactor-runde.

        Årsaken applikasjonen får er `ConnectionLost`, ikke
        `ConnectionAborted`: Twisteds TLS-lag rydder TLS-tilstanden og ser at
        motparten aldri avsluttet (målt mot ekte `TLSMemoryBIOProtocol`)."""
        self.abort_called += 1
        if self.abort_ignored:
            return
        self.aborted = True
        self.clock.callLater(0, self.lost, ConnectionLost())

    # ── styres av testene / megleren ──
    def lost(self, exc: Exception) -> None:
        if self.dead:
            return
        self.dead = True
        self.lost_reason = exc
        self.proxy.connectionLost(Failure(exc))

    def deliver(self, payload: Any, client_msg_id: str | None = None) -> None:
        """Megler → bot: én melding, rammet som på linja. En avbrutt
        forbindelse leser ikke mer (ekte TCP slutter å lese ved abort)."""
        if self.dead or self.peer_silent or self.aborted:
            return
        msg = ProtoMessage(
            payloadType=payload.payloadType,
            payload=payload.SerializeToString(),
            clientMsgId=client_msg_id,
        )
        data = msg.SerializeToString()
        self.proxy.dataReceived(struct.pack("!I", len(data)) + data)

    def deliver_many(self, items: list[tuple[Any, str | None]]) -> None:
        """Flere meldinger i ETT TCP-segment (samme dataReceived-kall). Alle
        leveres selv om boten avbryter forbindelsen underveis — bufferet er
        allerede lest, akkurat som i Twisteds IntNStringReceiver."""
        if self.dead or self.peer_silent or self.aborted:
            return
        chunk = b""
        for payload, client_msg_id in items:
            msg = ProtoMessage(
                payloadType=payload.payloadType,
                payload=payload.SerializeToString(),
                clientMsgId=client_msg_id,
            )
            data = msg.SerializeToString()
            chunk += struct.pack("!I", len(data)) + data
        self.proxy.dataReceived(chunk)


class FakeEndpoint:
    """Stream-endepunkt uten nett. `mode` styrer hva et tilkoblingsforsøk gir."""

    def __init__(self, clock: FakeReactor, broker: FakeBroker) -> None:
        self.clock = clock
        self.broker = broker
        # "accept" = forbindelse; "refuse" = forsøket feiler (nett nede);
        # "hang" = forsøket blir aldri ferdig.
        self.mode = "accept"
        self.connect_delay = 0.05
        self.refuse_delay = 0.0
        # Megler lukker selv etter så mange sekunder (helge-oppførselen).
        self.server_closes_after: float | None = None
        self.attempts: list[float] = []
        self.transports: list[FakeTransport] = []

    def connect(self, factory: Any) -> defer.Deferred[Any]:
        self.attempts.append(self.clock.seconds())
        d: defer.Deferred[Any] = defer.Deferred()
        if self.mode == "refuse":
            self.clock.callLater(
                self.refuse_delay, d.errback, Failure(ConnectError("nett nede (test)"))
            )
        elif self.mode == "accept":
            self.clock.callLater(self.connect_delay, self._establish, factory, d)
        return d

    def _establish(self, factory: Any, d: defer.Deferred[Any]) -> None:
        proxy = factory.buildProtocol(None)
        inner = proxy._protocol
        inner._send_task = task.LoopingCall(inner._sendStrings)
        inner._send_task.clock = self.clock
        tr = FakeTransport(self, proxy, number=len(self.transports) + 1)
        self.transports.append(tr)
        # Som twisted.internet.endpoints._WrappingProtocol: connectionMade
        # først, deretter fyrer endepunktets Deferred.
        proxy.makeConnection(tr)
        d.callback(proxy)
        if self.server_closes_after is not None:
            self.clock.callLater(self.server_closes_after, tr.lost, ConnectionDone())


# Forespørsler som krever innlogget konto, og hva megler svarer med.
_ACCOUNT_REQUESTS: tuple[type, ...] = (
    ProtoOATraderReq,
    ProtoOASymbolsListReq,
    ProtoOASubscribeSpotsReq,
    ProtoOASubscribeLiveTrendbarReq,
    ProtoOASymbolByIdReq,
    ProtoOAGetTrendbarsReq,
    ProtoOAReconcileReq,
    ProtoOAAmendPositionSLTPReq,
    ProtoOAClosePositionReq,
    ProtoOANewOrderReq,
    ProtoOACancelOrderReq,
    ProtoOADealListByPositionIdReq,
)

# Ordre-forespørsler: megler svarer med en ProtoOAExecutionEvent.
_ORDER_REQUESTS: tuple[type, ...] = (
    ProtoOAAmendPositionSLTPReq,
    ProtoOAClosePositionReq,
    ProtoOANewOrderReq,
    ProtoOACancelOrderReq,
)


# ── hendelser megler sender om ordrer og saldo ──


def execution(kind: str) -> Any:
    event = ProtoOAExecutionEvent()
    event.ctidTraderAccountId = ACCOUNT_ID
    event.executionType = ProtoOAExecutionType.Value(kind)
    return event


def opened() -> Any:
    event = execution("ORDER_FILLED")
    deal = event.deal
    deal.dealId = deal.orderId = deal.positionId = deal.symbolId = 1
    deal.volume = deal.filledVolume = 1000
    deal.createTimestamp = deal.executionTimestamp = 0
    deal.tradeSide, deal.dealStatus = 1, 2
    return event


def closed() -> Any:
    event = opened()
    detail = event.deal.closePositionDetail
    detail.entryPrice = 1.08
    detail.grossProfit = detail.swap = detail.commission = detail.balance = 0
    return event


def half_sold() -> Any:
    """Som ved T1: en del er solgt, og posisjonen er fortsatt åpen."""
    event = closed()
    position = event.position
    position.positionId = position.positionStatus = 1
    position.swap = 0
    position.tradeData.symbolId = position.tradeData.volume = position.tradeData.tradeSide = 1
    return event


def withdrawn() -> Any:
    event = execution("DEPOSIT_WITHDRAW")
    operation = event.depositWithdraw
    operation.operationType = operation.balanceHistoryId = 1
    operation.balance = operation.delta = operation.changeBalanceTimestamp = 0
    return event


@dataclass
class Received:
    conn: int
    payload: Any
    client_msg_id: str
    at: float

    @property
    def kind(self) -> str:
        return type(self.payload).__name__


class FakeBroker:
    """cTrader-serveren, så langt testene trenger den."""

    def __init__(self, clock: FakeReactor) -> None:
        self.clock = clock
        self.latency = 0.05
        self.valid_tokens: set[str] = {"OLD-A"}
        self.token_error_code = "CH_ACCESS_TOKEN_INVALID"
        self.answer_app_auth = True
        self.answer_account_auth = True
        # Feilkode megler svarer med på konto-innlogging (f.eks. vedlikehold).
        self.account_auth_error: str | None = None
        # Forespørselstyper megler aldri svarer på.
        self.silent: set[type] = set()
        # Forespørselstype → (errorCode, description), brukes én gang.
        self.reject_once: dict[type, tuple[str, str]] = {}
        # Forespørselstype → hendelsen som kommer etter svaret, med samme
        # meldings-id (en ordre er først mottatt og så fylt). Om den ekte
        # megleren gjør det slik, er ikke kjent.
        self.follow_up: dict[type, Any] = {}
        # Hva megler sender når den oppdager utløpt token på en innlogget
        # sesjon: "event+error" = 2164 og feilsvar i samme segment (som
        # 12. des 2026 00:53:13), "error" = bare feilsvaret, "event" = bare 2164.
        self.expiry_style = "event+error"
        # Ekstra forsinkelse på «ikke innlogget»-svar (svar ute av rekkefølge).
        self.not_authorized_delay = 0.0
        self.spot_interval: float | None = 10.0
        # Siste kurs per symbol (bid, ask). Megler sender dem hvert
        # `spot_interval` sekund, og én gang for hvert abonnement, også når
        # markedet er stengt (`spot_interval` None).
        self.quotes = {1: (108_500, 108_510)}
        self.balance = 425_830.26
        self.received: list[Received] = []
        self._spot_loops: dict[int, task.LoopingCall] = {}

    # ── oppslag for testene ──
    def of_kind(self, kind: type, conn: int | None = None) -> list[Received]:
        return [
            r
            for r in self.received
            if isinstance(r.payload, kind) and (conn is None or r.conn == conn)
        ]

    def account_auth_tokens(self) -> list[tuple[int, str]]:
        """(forbindelse nr, accessToken) for hver konto-innlogging boten sendte."""
        return [(r.conn, r.payload.accessToken) for r in self.of_kind(ProtoOAAccountAuthReq)]

    def sent_before_login(self, tr: FakeTransport) -> list[str]:
        """Meldingstyper boten sendte på forbindelsen FØR megler hadde
        godkjent kontoen der, utenom innlogging og hjerteslag. Skal være tom:
        megler avviser alt annet, og hva den ellers gjør med en klient som
        sender forespørsler uten å være innlogget, er ikke kjent."""
        allowed = (ProtoHeartbeatEvent, ProtoOAApplicationAuthReq, ProtoOAAccountAuthReq)
        approved = tr.session.authed_at
        return [
            r.kind
            for r in self.received
            if r.conn == tr.number
            and not isinstance(r.payload, allowed)
            and (approved is None or r.at <= approved)
        ]

    # ── meldinger fra boten ──
    def on_message(self, tr: FakeTransport, msg: Any) -> None:
        payload = Protobuf.extract(msg)
        mid = msg.clientMsgId or ""
        self.received.append(Received(tr.number, payload, mid, self.clock.seconds()))
        if isinstance(payload, ProtoHeartbeatEvent):
            return
        self.clock.callLater(self.latency, self._answer, tr, payload, mid or None)

    def _error(self, code: str, description: str) -> Any:
        err = ProtoOAErrorRes()
        err.ctidTraderAccountId = ACCOUNT_ID
        err.errorCode = code
        err.description = description
        return err

    def _answer(self, tr: FakeTransport, payload: Any, mid: str | None) -> None:
        s = tr.session
        if isinstance(payload, ProtoOAApplicationAuthReq):
            if s.app_authed:
                tr.deliver(
                    self._error(
                        "CH_CLIENT_ALREADY_AUTHENTICATED", "Client is already authenticated"
                    ),
                    mid,
                )
                return
            s.app_authed = True
            if self.answer_app_auth:
                tr.deliver(ProtoOAApplicationAuthRes(), mid)
            return
        if isinstance(payload, ProtoOAAccountAuthReq):
            if not s.app_authed:
                tr.deliver(
                    self._error("CH_CLIENT_NOT_AUTHENTICATED", "Client is not authenticated"), mid
                )
            elif not self.answer_account_auth:
                return
            elif self.account_auth_error is not None:
                tr.deliver(self._error(self.account_auth_error, "Konto-innlogging avvist"), mid)
            elif payload.accessToken in self.valid_tokens:
                s.account_authed = True
                s.token = payload.accessToken
                s.authed_at = self.clock.seconds()
                res = ProtoOAAccountAuthRes()
                res.ctidTraderAccountId = ACCOUNT_ID
                tr.deliver(res, mid)
                self._start_spots(tr)
            else:
                tr.deliver(self._error(self.token_error_code, "Invalid access token"), mid)
            return
        if not isinstance(payload, _ACCOUNT_REQUESTS):
            return
        if not s.app_authed:
            self.clock.callLater(
                self.not_authorized_delay,
                tr.deliver,
                self._error("CH_CLIENT_NOT_AUTHENTICATED", "Client is not authenticated"),
                mid,
            )
            return
        if not s.account_authed:
            self.clock.callLater(
                self.not_authorized_delay,
                tr.deliver,
                self._error("ACCOUNT_NOT_AUTHORIZED", "Trading account is not authorized"),
                mid,
            )
            return
        if s.token not in self.valid_tokens:
            # Som 12. des 2026 00:53: tokenet er løpt ut, megler oppdager det
            # på neste forespørsel, dropper konto-sesjonen (2164) og avviser.
            s.account_authed = False
            ev = ProtoOAAccountDisconnectEvent()
            ev.ctidTraderAccountId = ACCOUNT_ID
            err = self._error("OA_AUTH_TOKEN_EXPIRED", "Access token expired")
            items: list[tuple[Any, str | None]] = []
            if "event" in self.expiry_style:
                items.append((ev, None))
            if "error" in self.expiry_style:
                items.append((err, mid))
            tr.deliver_many(items)
            return
        kind = type(payload)
        if kind in self.reject_once:
            code, description = self.reject_once.pop(kind)
            tr.deliver(self._error(code, description), mid)
            return
        if kind in self.silent:
            return
        tr.deliver(self._normal_response(payload), mid)
        if kind in self.follow_up:
            self.clock.callLater(self.latency, tr.deliver, self.follow_up[kind], mid)
        if kind in (ProtoOASubscribeSpotsReq, ProtoOASubscribeLiveTrendbarReq):
            wanted = payload.symbolId if kind is ProtoOASubscribeSpotsReq else [payload.symbolId]
            for symbol_id in self.quotes.keys() & set(wanted):
                self.send_quote(tr, symbol_id)

    def _normal_response(self, payload: Any) -> Any:
        if isinstance(payload, ProtoOATraderReq):
            res = ProtoOATraderRes()
            res.ctidTraderAccountId = ACCOUNT_ID
            res.trader.ctidTraderAccountId = ACCOUNT_ID
            res.trader.balance = round(self.balance * 100)
            res.trader.depositAssetId = 1
            return res
        if isinstance(payload, ProtoOASymbolsListReq):
            res = ProtoOASymbolsListRes()
            res.ctidTraderAccountId = ACCOUNT_ID
            tickers = [c[0] for c in INSTRUMENT_MAP.values()] + [
                c[0] for c in PRICE_FEED_MAP.values()
            ]
            for i, ticker in enumerate(tickers, start=1):
                sym = res.symbol.add()
                sym.symbolId = i
                sym.symbolName = ticker
            return res
        if isinstance(payload, ProtoOAGetTrendbarsReq):
            res = ProtoOAGetTrendbarsRes()
            res.ctidTraderAccountId = ACCOUNT_ID
            res.period = payload.period
            res.timestamp = payload.toTimestamp
            res.symbolId = payload.symbolId
            return res
        if isinstance(payload, _ORDER_REQUESTS):
            return execution("ORDER_ACCEPTED")
        simple: dict[type, type] = {
            ProtoOASubscribeSpotsReq: ProtoOASubscribeSpotsRes,
            ProtoOASubscribeLiveTrendbarReq: ProtoOASubscribeLiveTrendbarRes,
            ProtoOASymbolByIdReq: ProtoOASymbolByIdRes,
            ProtoOAReconcileReq: ProtoOAReconcileRes,
            ProtoOADealListByPositionIdReq: ProtoOADealListByPositionIdRes,
        }
        res = simple[type(payload)]()
        res.ctidTraderAccountId = ACCOUNT_ID
        return res

    # ── spot-strøm ──
    def send_quote(self, tr: FakeTransport, symbol_id: int = 1) -> None:
        ev = ProtoOASpotEvent()
        ev.ctidTraderAccountId = ACCOUNT_ID
        ev.symbolId = symbol_id
        ev.bid, ev.ask = self.quotes[symbol_id]
        tr.deliver(ev)

    def _start_spots(self, tr: FakeTransport) -> None:
        if self.spot_interval is None or tr.number in self._spot_loops:
            return

        def _tick() -> None:
            if tr.dead:
                loop.stop()
                return
            # Spot-strømmen fortsetter selv om konto-sesjonen droppes
            # (observert 12. des 2026: spot kom i to timer etter 2164).
            for symbol_id in self.quotes:
                self.send_quote(tr, symbol_id)

        loop = task.LoopingCall(_tick)
        loop.clock = self.clock
        self._spot_loops[tr.number] = loop
        loop.start(self.spot_interval, now=False)

    # ── hendelser megler sender uoppfordret ──
    def push_account_disconnect(self, tr: FakeTransport, account_id: int = ACCOUNT_ID) -> None:
        """2164: megler har lukket konto-sesjonen."""
        if account_id == ACCOUNT_ID:
            tr.session.account_authed = False
        ev = ProtoOAAccountDisconnectEvent()
        ev.ctidTraderAccountId = account_id
        tr.deliver(ev)

    def push_token_invalidated(self, tr: FakeTransport, reason: str = "Token refreshed") -> None:
        """2147: tokenet er ugyldiggjort (f.eks. fornyet av en annen prosess)."""
        tr.session.account_authed = False
        ev = ProtoOAAccountsTokenInvalidatedEvent()
        ev.ctidTraderAccountIds.append(ACCOUNT_ID)
        ev.reason = reason
        tr.deliver(ev)

    def push_common_error(self, tr: FakeTransport, code: str, description: str) -> None:
        """ProtoErrorRes (payloadType 50) — feil fra proxy-laget."""
        err = ProtoErrorRes()
        err.errorCode = code
        err.description = description
        tr.deliver(err)


@dataclass
class Rig:
    """Alt en test trenger: ekte bot + ekte bibliotek mot falsk megler."""

    bot: cc.CtraderClient
    lib: Any
    clock: FakeReactor
    endpoint: FakeEndpoint
    broker: FakeBroker
    fatal: list[int] = field(default_factory=list)
    # refresh-tokenet hvert (falske) OAuth-kall ble gjort med
    refresh_calls: list[str | None] = field(default_factory=list)
    # det falske OAuth-svaret gir: liste av (access, refresh) som brukes i tur,
    # eller en Exception som kastes
    refresh_results: list[Any] = field(default_factory=list)
    secret_writes: list[tuple[str, str]] = field(default_factory=list)
    disk_reads: list[str] = field(default_factory=list)
    disk: dict[str, str] = field(default_factory=dict)

    # ── klokke ──
    def run(self, seconds: float, step: float = 0.25) -> None:
        end = self.clock.seconds() + seconds
        while self.clock.seconds() < end - 1e-9:
            self.clock.advance(min(step, end - self.clock.seconds()))

    def run_until(self, predicate: Callable[[], bool], timeout: float, step: float = 0.25) -> float:
        """Kjør til `predicate()` er sann. Returnerer sekunder brukt; feiler ved timeout."""
        start = self.clock.seconds()
        while not predicate():
            if self.clock.seconds() - start >= timeout:
                raise AssertionError(f"ikke oppfylt innen {timeout:.0f} s (falsk klokke)")
            self.clock.advance(step)
        return self.clock.seconds() - start

    def sleep(self, seconds: float) -> None:
        """Dvale: prosessen er frosset, veggklokka hopper, og forbindelsen
        som sto åpen er død når maskinen våkner."""
        for tr in self.endpoint.transports:
            if not tr.dead:
                tr.peer_silent = True
        self.clock.advance(seconds)

    # ── tilstand ──
    @property
    def transport(self) -> FakeTransport:
        return self.endpoint.transports[-1]

    def logged_in(self, conn: int | None = None) -> bool:
        """Boten har fått konto-innloggingen godkjent på forbindelse `conn`
        (siste hvis None) — den sender ProtoOATraderReq som neste steg."""
        if not self.endpoint.transports:
            return False
        number = conn if conn is not None else self.transport.number
        return bool(self.broker.of_kind(ProtoOATraderReq, conn=number))

    def ready(self, conn: int | None = None) -> bool:
        """Boten har bedt om og fått symbol-lista på forbindelsen ([KLAR])."""
        if not self.endpoint.transports:
            return False
        number = conn if conn is not None else self.transport.number
        return bool(self.broker.of_kind(ProtoOASubscribeSpotsReq, conn=number))

    def login(self, settle: bool = True) -> None:
        """Kjør fra oppstart til boten er [KLAR] på første forbindelse.

        Med `settle` også til oppstarts-forespørslene (abonnement +
        historikk) er ute, ca. 115 s etter [KLAR]. Faller forbindelsen før
        det, fyrer de planlagte forespørslene fra forrige innlogging fortsatt
        etter planen — det er et eget scenario, ikke normalfallet."""
        self.run_until(lambda: self.ready(1), timeout=30)
        if settle:
            self.run(STARTUP_SEC)


def _looping_call_factory(clock: FakeReactor) -> Callable[[Callable[[], Any]], task.LoopingCall]:
    def _make(fn: Callable[[], Any]) -> task.LoopingCall:
        loop = task.LoopingCall(fn)
        loop.clock = clock
        return loop

    return _make


def build_rig(
    monkeypatch: pytest.MonkeyPatch,
    *,
    startup: StartupOnlyConfig | None = None,
    access_token: str = "OLD-A",
    refresh_token: str | None = "OLD-R",
    callbacks: cc.CtraderCallbacks | None = None,
    endpoint_mode: str = "accept",
    watchdog_from_start: bool = False,
) -> Rig:
    """Bygg bot + bibliotek-klient slik `CtraderClient.start()` gjør, men mot
    falsk megler og falsk klokke, og start tilkoblingen.

    `endpoint_mode` styrer hva det FØRSTE tilkoblingsforsøket gir (se
    `FakeEndpoint`). `watchdog_from_start` starter watchdog-runden før første
    tilkobling, slik `start()` gjør; uten den starter den ved første
    tilkobling (som i koden før 2026-12-23)."""
    clock = FakeReactor()
    broker = FakeBroker(clock)
    endpoint = FakeEndpoint(clock, broker)
    endpoint.mode = endpoint_mode

    # Bot-koden bruker modul-globale `reactor`, `time` og `task`.
    monkeypatch.setattr(cc, "reactor", clock)
    monkeypatch.setattr(cc, "time", SimpleNamespace(time=clock.seconds))
    monkeypatch.setattr(cc, "task", SimpleNamespace(LoopingCall=_looping_call_factory(clock)))
    # Sende-køen i biblioteket er en KLASSE-attributt (deles av alle
    # forbindelser, og dermed av alle tester) — gi hver test sin egen.
    monkeypatch.setattr(TcpProtocol, "_send_queue", deque())

    creds = cc.CtraderCredentials(
        client_id="cid",
        client_secret="csecret",
        access_token=access_token,
        account_id=ACCOUNT_ID,
        refresh_token=refresh_token,
    )
    bot = cc.CtraderClient(
        credentials=creds,
        demo=True,
        startup_config=startup or StartupOnlyConfig(),
        callbacks=callbacks,
    )

    lib = Client.__new__(Client)
    lib._runningReactor = clock
    lib.numberOfMessagesToSendPerSecond = 5
    factory = Factory.forProtocol(TcpProtocol, client=lib)
    ClientService.__init__(
        lib,
        endpoint,
        factory,
        retryPolicy=getattr(bot, "_retry_policy", None),
        clock=clock,
    )
    lib._events = {}
    lib._responseDeferreds = {}
    lib.isConnected = False

    rig = Rig(bot=bot, lib=lib, clock=clock, endpoint=endpoint, broker=broker)

    # ── sikring: ingen ekte secrets, ingen ekte OAuth, ingen ekte exit ──
    def _fake_load_secrets(path: Any) -> dict[str, str]:
        rig.disk_reads.append(str(path))
        return dict(rig.disk)

    def _fake_update(key: str, value: str, path: Any) -> None:
        rig.secret_writes.append((key, value))
        rig.disk[key] = value

    def _fake_refresh(creds: cc.CtraderCredentials, **_kw: Any) -> dict[str, Any]:
        rig.refresh_calls.append(creds.refresh_token)
        if not rig.refresh_results:
            raise AssertionError("OAuth-refresh var ikke forventet i denne testen")
        result = rig.refresh_results.pop(0)
        if isinstance(result, Exception):
            raise result
        access, refresh = result
        return {"access_token": access, "refresh_token": refresh, "expires_in": 2_628_000}

    def _no_http(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("testen forsøkte et ekte HTTP-kall")

    def _fake_fatal(code: int = 78) -> None:
        rig.fatal.append(code)
        bot.fatal_exit_code = code

    monkeypatch.setattr(cc, "load_secrets", _fake_load_secrets)
    monkeypatch.setattr(cc, "update_secrets_env_var", _fake_update)
    monkeypatch.setattr(cc, "refresh_ctrader_access_token", _fake_refresh)
    monkeypatch.setattr(cc.requests, "post", _no_http)
    monkeypatch.setattr(bot, "_fatal_exit", _fake_fatal)

    # ── samme oppkobling som CtraderClient.start(), uten reactor.run() ──
    bot.client = lib
    lib.setConnectedCallback(bot._on_connected)
    lib.setDisconnectedCallback(bot._on_disconnected)
    lib.setMessageReceivedCallback(bot._on_message)
    bot._heartbeat_loop = cc.task.LoopingCall(bot._send_heartbeat)
    lib.startService()
    if watchdog_from_start:
        bot._start_watchdog()
    return rig


def log_lines(
    caplog: pytest.LogCaptureFixture, needle: str = "", *, level: int | None = None
) -> list[str]:
    """Bot-transportens logglinjer som inneholder `needle` (og har `level`)."""
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == BOT_LOGGER
        and needle in rec.getMessage()
        and (level is None or rec.levelno == level)
    ]


def capture_bot_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=BOT_LOGGER)
