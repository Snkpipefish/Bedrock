# pyright: reportAttributeAccessIssue=false, reportArgumentType=false
# ctrader-open-api 0.9.2 er installert med --no-deps (ADR-konflikt med
# protobuf-versjon, se STATE session 41) og leverer ingen type-stubs.
# Pyright kan ikke se proto-symbolene; runtime-import fungerer fint.

"""cTrader Open API transport-lag for Bedrock trading-bot.

Portert fra `~/scalp_edge/trading_bot.py` session 41 per migrasjons-
plan (`docs/migration/bot_refactor.md § 3.1 + 8 punkt 2`). Null
logikk-endring utover:

- Credentials injiseres via konstruktør (i stedet for modul-level env)
- AGRI-symbol-dump bruker Bedrock-sti (`~/bedrock/data/bot/...`) istedenfor
  gammel `~/cot-explorer/data/prices/`. Dette er ikke logikk — det er
  output-plassering, og flytting er nødvendig fordi cot-explorer ikke
  eksisterer som referanse-plass i Bedrock
- Reconnect-budsjett leses fra `StartupOnlyConfig.reconnect` i stedet
  for modul-konstanter
- Callbacks injiseres; transport-laget eier ikke trade-state

Ansvaret:
- Twisted reactor + cTrader Client-livsløp (connect, dispatch, reconnect)
- Protobuf-dispatching til per-payloadType handlers
- Auth-sekvens (app-auth → account-auth → trader-info → symbols-list)
- Symbol-tracking: symbol_map, digits, pip, lot-info, bid/ask, spread-historikk
- Watchdog + heartbeat
- Subscribe-spots + live-trendbar + historical-bars-throttling

Forbindelse og innlogging (rettet 2026-12-23 etter gjennomgangen 22. des):
- Målet er innlogget KONTO, ikke TCP. `_account_authed` er sann fra megler
  har godkjent konto-innloggingen til forbindelsen faller eller megler melder
  at sesjonen er lukket (melding 2164/2147). Så lenge den er usann, slipper
  `send()` bare innloggings-meldingene gjennom.
- Én vei til ny innlogging, `_relogin()`: forbindelsen AVBRYTES
  (`abortConnection`, venter ikke på motparten), biblioteket kobler til igjen
  etter 1,5–2,5 s og den vanlige rekka applikasjon → konto går med tokenene
  som gjelder da. Brukes ved spot-stillhet, etter token-bytte (refresh eller
  nyere tokens på disk), ved 2164/2147 og ved feilsvar som betyr «ikke
  innlogget».
- Watchdog-runden (hvert 30. s, fra oppstart) har tre tilstander: innlogget
  → spot-vakt; TCP oppe uten konto-innlogging → avbryt etter
  `reconnect.account_auth_timeout_sec`; ingen forbindelse og ingen livstegn
  fra gjenoppkoblingen på `reconnect.stall_exit_sec` → exit 79 (nødutgang).
  Feilede tilkoblingsforsøk er livstegn, så nett nede gir ingen restart.
- Hvert feilsvar fra megler logges på WARNING, og forespørsler som ikke får
  svar logges i stedet for å svelges.

Saldoen (rettet 2026-12-30):
- Boten spør megler om saldoen ved innlogging, etter hver lukking, innskudd
  og uttak, og etter hver avstemming. Før spurte den bare ved innlogging, og
  9 av de 34 ordrene i loggen fra 9. nov til 29. des 2026 fikk størrelsen
  regnet ut fra en gammel saldo.
- Megler har en egen melding om at kontoen er endret (2123), men den kom ikke
  én gang i den tiden. Lukkemeldingen har et saldofelt. Det brukes ikke, for
  det er aldri kontrollert mot kontoen.

Ikke-ansvar (kommer i senere sessions):
- Candle-buffere, EMA/ATR — session 43 (`bot/entry.py`)
- Signal-fetch, price-push — session 42 (`bot/comms.py`)
- Daily-loss, kill-switch — session 42 (`bot/safety.py`)
- Trade-execution, exit-logikk — session 43-44

Callbacks (alle valgfrie, default = no-op):
- `on_spot(event)` — etter at bid/ask/spread er oppdatert internt
- `on_historical_bars(res)` — 15m eller 1h candles fra bootstrap
- `on_execution(event)` — fill/partial/reject
- `on_order_error(event)` — ordrefeil
- `on_error_res(event)` — generell ProtoOAErrorRes
- `on_reconcile(res)` — åpne posisjoner ved oppstart
- `on_symbols_ready(client)` — kalt én gang etter symbols-list er
  prosessert og symbol_map er populert. Bot populerer candle-buffere
  her. Kalles FØR subscribe-spots har begynt å fyre events
- `on_trader_info(balance)` — konto-balanse i kontovaluta, hver gang megler
  har svart på hva den er
"""

from __future__ import annotations

import itertools
import logging
import math
import os
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

import requests
from ctrader_open_api import Client, EndPoints, Protobuf, TcpProtocol
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import (
    ProtoErrorRes,
    ProtoHeartbeatEvent,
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
    ProtoOAGetAccountListByAccessTokenRes,
    ProtoOAGetTrendbarsReq,
    ProtoOAGetTrendbarsRes,
    ProtoOANewOrderReq,
    ProtoOAOrderErrorEvent,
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
    ProtoOATrailingSLChangedEvent,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOAOrderType,
    ProtoOATradeSide,
    ProtoOATrendbarPeriod,
)
from twisted.application.internet import backoffPolicy
from twisted.internet import defer, reactor, task

from bedrock.bot.config import StartupOnlyConfig
from bedrock.bot.instruments import (
    AGRI_INSTRUMENTS,
    INSTRUMENT_MAP,
    PRICE_FEED_MAP,
)
from bedrock.config.secrets import DEFAULT_SECRETS_PATH, load_secrets, update_secrets_env_var

log = logging.getLogger("bedrock.bot.ctrader")

# ─────────────────────────────────────────────────────────────
# Konstanter — protobuf-enums, fatal-koder
# ─────────────────────────────────────────────────────────────

M15_PERIOD = ProtoOATrendbarPeriod.Value("M15")
M5_PERIOD = ProtoOATrendbarPeriod.Value("M5")
H1_PERIOD = ProtoOATrendbarPeriod.Value("H1")

# cTrader Open API-feilkoder som betyr at tokenet (eller app-nøklene) ikke
# godtas. Ved disse går boten token-stien: nyere tokens fra secrets.env →
# OAuth-refresh → full innlogging på nytt. Først når det ikke hjelper:
# FATAL 78 i stedet for evig reconnect-loop.
#
# Navnene er lest fra `ProtoOAErrorCode` i den installerte pakka, og en test
# (test_ctrader_token_relogin.py) feiler hvis et navn ikke finnes der. Fram
# til 2026-12-23 sto fire navn her som protokollen ikke har
# (ACCESS_TOKEN_EXPIRED, CH_ACCESS_TOKEN_EXPIRED, CH_ACCOUNT_NOT_AUTHORIZED,
# NOT_AUTHENTICATED) og som derfor aldri kunne treffe.
AUTH_FATAL_ERROR_CODES: frozenset[str] = frozenset(
    {
        "CH_CLIENT_AUTH_FAILURE",
        "CH_ACCESS_TOKEN_INVALID",
        "OA_AUTH_TOKEN_EXPIRED",
    }
)

# Feilkoder som betyr «ikke innlogget» uten at tokenet er underkjent. Kommer
# en av dem mens boten regner kontoen som innlogget, logger den inn på nytt
# med de samme tokenene — aldri rett til FATAL. (Underkjennes tokenet i den
# nye innloggingen, kommer en kode fra lista over, og token-stien tar over.)
AUTH_RELOGIN_ERROR_CODES: frozenset[str] = frozenset(
    {
        "ACCOUNT_NOT_AUTHORIZED",
        "CH_CLIENT_NOT_AUTHENTICATED",
    }
)

# Feilsvar kommer som ProtoOAErrorRes (2142) eller, fra proxy-laget, som
# ProtoErrorRes (50). Begge har errorCode + description.
_ERROR_RES_PAYLOAD_TYPES: frozenset[int] = frozenset(
    {ProtoOAErrorRes().payloadType, ProtoErrorRes().payloadType}
)

# Innloggings-meldingene — det eneste `send()` slipper gjennom før kontoen er
# innlogget.
_LOGIN_REQUESTS: tuple[type, ...] = (ProtoOAApplicationAuthReq, ProtoOAAccountAuthReq)

# Forespørsler som endrer ordre eller posisjoner. Kommer en slik ikke av
# gårde, skal det stå på WARNING; bakgrunns-forespørsler (avstemming,
# historikk, abonnement) holder seg på DEBUG.
_ORDER_REQUESTS: tuple[type, ...] = (
    ProtoOANewOrderReq,
    ProtoOAAmendPositionSLTPReq,
    ProtoOAClosePositionReq,
    ProtoOACancelOrderReq,
)

# Felter som tas med når en forespørsel beskrives i loggen. Bevisst en
# hviteliste: tokens og app-hemmelighet skal aldri kunne havne der.
_REQUEST_ID_FIELDS: tuple[str, ...] = ("positionId", "orderId", "symbolId")

# Maks antall tapte forespørsler som navngis i [FRAKOBLET]-linja.
_MAX_LOST_REQUESTS_LOGGED = 8

# Feilede tilkoblingsforsøk logges første gang og deretter hver N-te gang.
_CONNECT_FAILURE_LOG_EVERY = 10

# Pause før neste tilkoblingsforsøk hvis Twisteds egen pause-beregning skulle
# kaste (skal ikke skje; `_retry_policy` må uansett gi et tall).
_FALLBACK_RETRY_DELAY_SEC = 5.0

# AGRI-symbol-info dump-sti (flyttet fra ~/cot-explorer/data/prices/ til
# Bedrock-repoet så vi ikke skriver utenfor repo-tre).
AGRI_SYMBOL_INFO_PATH = Path.home() / "bedrock" / "data" / "bot" / "agri_symbol_info.json"

# Watchdog-terskler (sekunder)
_WATCHDOG_RECONNECT_SEC = 300  # 5 min uten spot → reconnect
_WATCHDOG_WARN_SEC = 180  # 3 min → varsle
_WATCHDOG_GLOBAL_FRESH_SEC = 120  # per-symbol silence kun hvis global fersk
_SYMBOL_SILENCE_THRESHOLD_SEC = 1800  # 30 min — ikke-agri
_SYMBOL_SILENCE_AGRI_THRESHOLD_SEC = 7200  # 2 t — agri har naturlig off-hours

# Heartbeat og watchdog-intervall (cTrader API-krav, ikke konfigurerbart)
_HEARTBEAT_INTERVAL_SEC = 25
_RECONCILE_INTERVAL_SEC = 900  # 15 min — fanger fantom-states mellom reconnects
_WATCHDOG_INTERVAL_SEC = 30

# Så langt tilbake hentes 1H-candles ved innlogging. ATR trenger 15. Med de 50
# timene som gjaldt før, var det for få nesten hver søndag og langt ut på
# mandagen, for markedet er stengt i to døgn (lenger i høytidene).
_H1_HISTORY_HOURS = 7 * 24
# 15-minutterscandlene hentes like langt tilbake, for korn og myke råvarer er
# stengt hver natt også. `candles.close: low` bruker bare de siste 12,5 timene
# av dem, som før (se `EntryEngine._load_history_on_low`).
_M15_HISTORY_BARS = 7 * 24 * 4


# ─────────────────────────────────────────────────────────────
# Logg-hjelpere — kaster aldri (de kjører i reactor-callbacks)
# ─────────────────────────────────────────────────────────────


def _describe_request(message: Any) -> str:
    """Meldingstype + id-felter, f.eks. «ProtoOAAmendPositionSLTPReq
    positionId=17804016». Bare til loggen; må aldri stoppe en sending."""
    name = type(message).__name__
    try:
        parts = [name]
        for field in _REQUEST_ID_FIELDS:
            value = getattr(message, field, None)
            if isinstance(value, int) and not isinstance(value, bool) and value:
                parts.append(f"{field}={value}")
        return " ".join(parts)
    except Exception:
        return name


def _reason_text(reason: Any) -> str:
    """Årsak på én linje. En Twisted-Failure blir «Type: melding» i stedet
    for den flerlinjede «[Failure instance: Traceback …]»."""
    try:
        value = getattr(reason, "value", None)
        if isinstance(value, BaseException):
            text = f"{type(value).__name__}: {value}"
        else:
            text = str(reason)
        return " ".join(text.split())
    except Exception:
        return "ukjent årsak"


def _maintenance_text(timestamp: Any) -> str:
    """« (vedlikehold til 2026-12-12 19:43 UTC)» når megler oppgir når
    vedlikeholdet slutter, ellers tom streng."""
    if not isinstance(timestamp, int) or isinstance(timestamp, bool) or timestamp <= 0:
        return ""
    # Sekunder ifølge protokollen; tåler millisekunder.
    seconds = timestamp / 1000 if timestamp > 100_000_000_000 else timestamp
    try:
        end = datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    return f" (vedlikehold til {end:%Y-%m-%d %H:%M} UTC)"


# ─────────────────────────────────────────────────────────────
# Saldo
# ─────────────────────────────────────────────────────────────


def _changes_balance(event: Any) -> bool:
    """Endret hendelsen saldoen? Det gjør en lukking, også av bare en del av
    posisjonen, og et innskudd eller uttak. En åpning gjør det ikke."""
    if event.HasField("depositWithdraw"):
        return True
    return event.HasField("deal") and event.deal.HasField("closePositionDetail")


# ─────────────────────────────────────────────────────────────
# Callbacks — injiseres fra orchestrator/bot-laget
# ─────────────────────────────────────────────────────────────


def _noop(*_args: Any, **_kwargs: Any) -> None:  # pragma: no cover
    pass


@dataclass
class CtraderCallbacks:
    """Alle callbacks som transport-laget kan utløse. Default = no-op
    slik at testing og trinnvis integrasjon blir enkelt.

    Callbacks kalles i Twisted reactor-tråden; de må være raske. Tyngre
    prosessering bør legges i task.deferLater eller lignende.
    """

    on_spot: Callable[[Any], None] = _noop
    on_historical_bars: Callable[[Any], None] = _noop
    on_execution: Callable[[Any], None] = _noop
    on_order_error: Callable[[Any], None] = _noop
    on_error_res: Callable[[Any], None] = _noop
    on_reconcile: Callable[[Any], None] = _noop
    # Kalt etter _on_symbols_list har populert symbol_map + lookup-dicts,
    # men FØR subscribe-spots begynner. Bot initialiserer candle-buffere her.
    on_symbols_ready: Callable[[CtraderClient], None] = _noop
    on_trader_info: Callable[[float], None] = _noop
    # cTrader flytter server-side trailing-SL (MAKRO) og sender
    # ProtoOATrailingSLChangedEvent (2107). Exit-laget synker state.stop_price.
    on_trailing_sl_changed: Callable[[Any], None] = _noop


# ─────────────────────────────────────────────────────────────
# Credentials + OAuth-refresh
# ─────────────────────────────────────────────────────────────

# cTrader OAuth-token-endpoint (samme på demo og live; per Spotware-dok)
CTRADER_TOKEN_ENDPOINT = "https://connect.spotware.com/apps/token"
_REFRESH_HTTP_TIMEOUT_SEC = 15


class RefreshTokenError(RuntimeError):
    """OAuth-refresh-call mot cTrader feilet (4xx/5xx eller nettverk).

    Fanges av `_try_refresh_and_reauth`, som avgjør om boten skal prøve
    videre (`_continue_after_failed_refresh`).
    """

    def __init__(self, status_code: int | None, body: str) -> None:
        self.status_code = status_code
        self.body = body
        super().__init__(f"refresh failed (status={status_code}): {body[:200]}")

    @property
    def server_unavailable(self) -> bool:
        """True når OAuth-serveren ikke tok stilling til tokenet: nettfeil
        eller tidsavbrudd (ingen statuskode), 429 eller 5xx."""
        return self.status_code is None or self.status_code == 429 or self.status_code >= 500


@dataclass
class CtraderCredentials:
    """cTrader OAuth-credentials. Lastes fra env i `bot/__main__.py`.

    `refresh_token` er valgfri (back-compat med pre-12.9-konfig). Hvis
    satt, brukes den ved auth-fatal-feil til å hente nye access+refresh
    tokens før bot faller tilbake til FATAL-exit. Sett `CTRADER_REFRESH_TOKEN`
    i `~/.bedrock/secrets.env` for å aktivere.
    """

    client_id: str
    client_secret: str
    access_token: str
    account_id: int
    refresh_token: str | None = None


def refresh_ctrader_access_token(
    creds: CtraderCredentials,
    *,
    timeout: float = _REFRESH_HTTP_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Bytt refresh_token mot et nytt access_token via Spotware-OAuth.

    POST `application/x-www-form-urlencoded` til `CTRADER_TOKEN_ENDPOINT`
    med `grant_type=refresh_token`, `refresh_token`, `client_id`,
    `client_secret`. Spotware roterer både access og refresh ved hvert
    call, så caller MÅ persistere begge.

    Returnerer parsed JSON `{access_token, refresh_token, expires_in, ...}`
    ved 200. Raise `RefreshTokenError` ved alt annet (4xx/5xx, parse-feil,
    nettverk).
    """
    if not creds.refresh_token:
        raise RefreshTokenError(None, "refresh_token mangler i credentials")

    payload = {
        "grant_type": "refresh_token",
        "refresh_token": creds.refresh_token,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
    }
    try:
        resp = requests.post(CTRADER_TOKEN_ENDPOINT, data=payload, timeout=timeout)
    except requests.RequestException as exc:
        raise RefreshTokenError(None, f"nettverksfeil: {exc}") from exc

    if resp.status_code != 200:
        raise RefreshTokenError(resp.status_code, resp.text)

    try:
        body = resp.json()
    except ValueError as exc:
        raise RefreshTokenError(resp.status_code, resp.text) from exc

    if not isinstance(body, dict) or "access_token" not in body:
        raise RefreshTokenError(resp.status_code, str(body))

    return body


# ─────────────────────────────────────────────────────────────
# CtraderClient
# ─────────────────────────────────────────────────────────────


class CtraderClient:
    """Transport-wrapper rundt cTrader Open API Client.

    Instansieres én gang per bot-prosess. Eier Twisted-client,
    symbol-lookup-state, bid/ask, spread-historikk, reconnect-budsjett,
    heartbeat og watchdog.

    Callbacks injiseres via `CtraderCallbacks` — bot-laget registrerer
    handlers som muterer handel-state (candle-buffere, trade-states, osv.).
    """

    def __init__(
        self,
        *,
        credentials: CtraderCredentials,
        demo: bool,
        startup_config: StartupOnlyConfig,
        callbacks: CtraderCallbacks | None = None,
    ) -> None:
        self._creds = credentials
        self._demo = demo
        self._startup = startup_config
        self._callbacks = callbacks or CtraderCallbacks()

        self.client: Client | None = None

        # Symbol-lookup og -info — eid av transport
        self.symbol_map: dict[str, int] = {}  # instrument-navn → symbol_id
        self.symbol_digits: dict[int, int] = {}  # symbol_id → 5 (fast)
        self.symbol_price_digits: dict[int, int] = {}  # symbol_id → SL/TP-desimaler
        self.symbol_pip: dict[int, float] = {}
        self.symbol_info: dict[int, dict[str, Any]] = {}
        self.price_feed_sids: dict[str, int] = {}  # prices-nøkkel → symbol_id

        # Live-priser og spread
        self.last_bid: dict[int, float] = {}
        self.last_ask: dict[int, float] = {}
        self.spread_history: dict[int, deque[float]] = {}

        # Konto-info
        self.account_balance: float = 0.0
        # Sann fra megler har godkjent kontoen til den har svart med saldoen.
        # Det svaret fører innloggingen videre til symbolene. Senere svar på
        # samme spørsmål (`request_balance`) gjelder bare saldoen.
        self._login_awaits_balance: bool = False

        # Reconnect-budsjett
        self._reconnect_times: list[float] = []
        # Sann fra boten selv har avbrutt forbindelsen til den faktisk er
        # borte. Det som måtte komme på den gamle forbindelsen i mellomtiden
        # er historie og skal ikke utløse noe nytt. Blir forbindelsen ikke
        # borte, går nødutgangen i `_supervise_login`.
        self._reconnecting: bool = False

        # Innlogging på kontonivå er målet — ikke TCP. Sann fra megler har
        # godkjent konto-innloggingen til forbindelsen faller eller megler
        # melder at sesjonen er lukket.
        self._account_authed: bool = False
        # Våkne watchdog-runder (à 30 s) siden siste livstegn mens kontoen
        # ikke er innlogget. Telles i runder, ikke veggklokke: dvale skal
        # ikke regnes som ventetid.
        self._wait_rounds: int = 0
        # Feilede tilkoblingsforsøk på rad (til loggen), og om neste kall på
        # `_retry_policy` følger en frakobling og ikke et feilet forsøk.
        self._connect_failures: int = 0
        self._retry_follows_disconnect: bool = False
        # Twisteds standard-pause mellom tilkoblingsforsøk (1,5^n s, maks
        # 60 s, + 0–1 s) — den samme ClientService brukte før.
        self._backoff: Callable[[int], float] = backoffPolicy()

        # Watchdog
        self._last_spot_time: float | None = None
        self._last_spot_per_sid: dict[int, float] = {}
        self._symbol_silent_logged: set[int] = set()
        # Siste bid og ask per symbol etter innlogging, og når en av dem sist
        # endret seg (`quote_age_sec`).
        self._quotes_since_login: dict[tuple[int, str], int] = {}
        self._quote_moved_at: dict[int, float] = {}
        # Avstemmingen `send_reconcile_in` har bestilt (IDelayedCall).
        self._ordered_reconcile: Any = None
        self._heartbeat_loop: task.LoopingCall | None = None
        self._reconcile_loop: task.LoopingCall | None = None
        self._watchdog_loop: task.LoopingCall | None = None

        # Forespørsler som venter på svar: meldings-id → beskrivelse. Brukes
        # til å si hvilken forespørsel et feilsvar eller tidsavbrudd gjaldt.
        self._pending_requests: dict[str, str] = {}
        # Id-en til neste melding (se `send`). Teller fra klokka, så den ikke blir
        # lik en fra før en omstart.
        self._message_ids = itertools.count(int(time.time() * 1000))
        self._lock = Lock()

        # Refresh-token-flow: maks ett forsøk mellom to vellykkede
        # konto-innlogginger. Hindrer evig retry hvis cTrader avviser også
        # det nye tokenet. Nullstilles i `_on_account_auth`.
        self._refresh_attempted: bool = False

        # Disk-reload av tokens: maks ett forsøk mellom to vellykkede
        # konto-innlogginger. Dekker tilfellet der tokens er rotert utenfor
        # prosessen (manuelt eller av annen prosess) slik at secrets.env har
        # gyldige tokens mens in-memory-kopien er død. (Bug 2026-11-11: bot
        # nede i 13 dager med gyldige tokens på disk.) Nullstilles i
        # `_on_account_auth`.
        self._disk_reload_attempted: bool = False

        # Tidligste tidspunkt (unix) for neste refresh-kall etter at
        # OAuth-serveren ikke svarte. Uten den ville en megler som lukker
        # forbindelsen etter avvist innlogging gitt ett kall hvert 5. sekund.
        self._refresh_not_before: float = 0.0

        # Sann når reactor er på vei ned, også etter en stopp noen har bedt
        # om (SIGTERM/SIGINT). Frakoblingen som følger er da ikke et brudd.
        self._stopping: bool = False

        # Exit-kode fra `_fatal_exit` — leses av `bot/__main__.py` etter at
        # reactor har stoppet, slik at prosessen faktisk avslutter med
        # 78/79/80 og ikke 0. (Bug 2026-09-05: reactor.stop() fikk main()
        # til å returnere 0 før callLater(2, sys.exit) rakk å fyre →
        # systemd så "exit 0" og restartet aldri; bot nede i 9 dager.)
        self.fatal_exit_code: int | None = None

    # ─────────────────────────────────────────────────────────
    #  Oppstart
    # ─────────────────────────────────────────────────────────

    def start(self) -> None:
        """Instansier cTrader-klient og start reactor.

        NB: `reactor.run()` blokkerer. Entry-point i `bot/__main__.py`
        er ansvarlig for å registrere signal-handlers (SIGHUP/SIGTERM)
        før denne kalles.
        """
        endpoint = EndPoints.PROTOBUF_DEMO_HOST if self._demo else EndPoints.PROTOBUF_LIVE_HOST
        log.info("═══════════════════════════════════════")
        log.info("  Bedrock trading bot (cTrader transport)")
        log.info("  Modus: %s", "DEMO" if self._demo else "⚠️ LIVE")
        log.info("  Server: %s:%s", endpoint, EndPoints.PROTOBUF_PORT)
        log.info("═══════════════════════════════════════")

        # Gjenoppkoblingen eies av bibliotekets ClientService. Den får
        # pausen mellom forsøkene fra `_retry_policy`, som også er
        # livstegnet nødutgangen ser etter.
        self.client = Client(
            endpoint,
            EndPoints.PROTOBUF_PORT,
            TcpProtocol,
            retryPolicy=self._retry_policy,
        )
        self.client.setConnectedCallback(self._on_connected)
        self.client.setDisconnectedCallback(self._on_disconnected)
        self.client.setMessageReceivedCallback(self._on_message)
        self.client.startService()

        self._heartbeat_loop = task.LoopingCall(self._send_heartbeat)
        # Vakta går fra oppstart, ikke først fra første tilkobling: også et
        # første tilkoblingsforsøk som verken lykkes eller feiler skal fanges
        # (ellers kan en fersk prosess etter nødutgangen bli hengende stum).
        self._start_watchdog()

        reactor.addSystemEventTrigger(  # type: ignore[attr-defined]
            "before", "shutdown", self._on_reactor_shutdown
        )
        reactor.run()  # type: ignore[attr-defined]

    def _on_reactor_shutdown(self) -> None:
        """Kalles rett før reactor river forbindelsene under avslutning.

        Uten dette ville en vanlig `systemctl stop` telt som et brudd: etter
        fem brudd på ti minutter ga den exit 79 og varsel om at boten feilet.
        """
        self._stopping = True

    def _start_watchdog(self) -> None:
        """Start watchdog-runden hvis den ikke alt går. Kaster aldri."""
        try:
            if self._watchdog_loop is None or not self._watchdog_loop.running:
                self._watchdog_loop = task.LoopingCall(self._watchdog_check)
                self._watchdog_loop.start(_WATCHDOG_INTERVAL_SEC, now=False)
        except Exception:
            log.exception("[WATCHDOG] Klarte ikke å starte vakta")

    # ─────────────────────────────────────────────────────────
    #  Tilkobling + reconnect
    # ─────────────────────────────────────────────────────────

    def _on_connected(self, client: Client) -> None:
        log.info("[TILKOBLET] Autentiserer applikasjon...")
        self._reconnecting = False
        # Ny forbindelse = ikke innlogget ennå. Fristen for konto-innlogging
        # (reconnect.account_auth_timeout_sec) telles i watchdog-runder herfra.
        self._account_authed = False
        self._wait_rounds = 0
        self._connect_failures = 0
        self._retry_follows_disconnect = False
        # Nullstill spot-klokka ved (re)tilkobling. Uten dette ser watchdogen
        # fortsatt siste spot fra FØR frakoblingen og fyrer en ny reconnect
        # 30 s etter at vi er oppe igjen (dobbel reconnect etter laptop-
        # resume, sep 2026). time.time() — ikke None — slik at en tilkobling
        # som aldri får spot fortsatt fanges etter _WATCHDOG_RECONNECT_SEC.
        self._last_spot_time = time.time()
        if self._heartbeat_loop is not None and not self._heartbeat_loop.running:
            self._heartbeat_loop.start(_HEARTBEAT_INTERVAL_SEC)
        self._start_watchdog()
        self._authenticate_application()

    def _authenticate_application(self) -> None:
        """Send `ProtoOAApplicationAuthReq` med gjeldende credentials.

        Kalles bare fra `_on_connected`, én gang per forbindelse. Svaret
        (`_on_app_auth`) sender konto-innloggingen. Etter token-bytte skal
        hele rekka gå på nytt via `_relogin()` — megler godkjenner ikke en
        applikasjon som alt er innlogget på forbindelsen, og da ble
        konto-innloggingen aldri sendt (12. des 2026: 10,5 t uten konto).
        """
        req = ProtoOAApplicationAuthReq()
        req.clientId = self._creds.client_id
        req.clientSecret = self._creds.client_secret
        self.send(req)

    def _on_disconnected(self, client: Client, reason: Any) -> None:
        aborted_by_bot = self._reconnecting
        shutting_down = self._stopping or self.fatal_exit_code is not None
        self._account_authed = False
        self._reconnecting = False
        # Livstegn for nødutgangen: forbindelsen er faktisk borte, og
        # biblioteket planlegger nytt forsøk (se `_retry_policy`).
        self._wait_rounds = 0
        self._retry_follows_disconnect = True
        # Forespørsler som ikke hadde fått svar går tapt med forbindelsen.
        # De nevnes her, og gir ikke hver sin tidsavbrudd-linje senere.
        lost = list(self._pending_requests.values())
        self._pending_requests.clear()
        lost_text = ""
        if lost:
            named = ", ".join(lost[:_MAX_LOST_REQUESTS_LOGGED])
            more = len(lost) - _MAX_LOST_REQUESTS_LOGGED
            lost_text = f" {len(lost)} forespørsel(er) uten svar gikk tapt: {named}" + (
                f" og {more} til." if more > 0 else "."
            )
        log.warning(
            "[FRAKOBLET] %s%s — %s.%s",
            "Avbrutt av boten: " if aborted_by_bot else "",
            _reason_text(reason),
            "boten avslutter"
            if shutting_down
            else "biblioteket kobler til på nytt selv (første forsøk om 1,5–2,5 s)",
            lost_text,
        )
        if shutting_down:
            # Reactor stopper og lukker forbindelsen. Skal ikke telle mot
            # budsjettet (og dermed ikke kunne bytte ut exit-koden).
            return
        rc = self._startup.reconnect
        now = time.time()
        # Rydd opp timestamps utenfor vinduet
        self._reconnect_times = [t for t in self._reconnect_times if now - t < rc.window_sec]
        self._reconnect_times.append(now)
        if len(self._reconnect_times) > rc.max_in_window:
            log.error(
                "[FATAL] %d reconnect-forsøk på %ds — indikerer vedvarende "
                "auth/network problem. Avslutter for å unngå evig loop med "
                "åpen posisjon.",
                len(self._reconnect_times),
                rc.window_sec,
            )
            self._fatal_exit(79)

    def _retry_policy(self, attempt: int) -> float:
        """Pause (sekunder) før neste tilkoblingsforsøk — gis til `Client`.

        ClientService kaller denne hver gang en forbindelse har falt eller
        et tilkoblingsforsøk har feilet, INNE i sin egen tilstandsovergang.
        Den må derfor aldri kaste og aldri kalle tilbake inn i klienten.
        Pausen er Twisteds standard, som før. Kallet er også livstegnet
        nødutgangen i `_supervise_login` ser etter: så lenge forsøk feiler
        (nettet er nede), går gjenoppkoblingen, og en restart hjelper ikke.
        """
        try:
            delay = float(self._backoff(attempt))
        except Exception:
            delay = _FALLBACK_RETRY_DELAY_SEC
        try:
            # Pausen biblioteket selv har varslet regnes ikke som stillstand.
            self._wait_rounds = -int(delay // _WATCHDOG_INTERVAL_SEC)
            if self._retry_follows_disconnect:
                self._retry_follows_disconnect = False
            else:
                self._connect_failures += 1
                if (
                    self._connect_failures == 1
                    or self._connect_failures % _CONNECT_FAILURE_LOG_EVERY == 0
                ):
                    log.warning(
                        "[TILKOBLING] Tilkoblingsforsøk feilet (%d på rad) — "
                        "biblioteket prøver igjen om %.0f s.",
                        self._connect_failures,
                        delay,
                    )
        except Exception:
            log.exception("[TILKOBLING] Bokføring av tilkoblingsforsøk feilet")
        return delay

    def _abort_connection(self) -> bool:
        """Riv gjeldende forbindelse uten å vente på motparten.

        `abortConnection` lukker lokalt med en gang, så ClientService kobler
        til på nytt etter 1,5–2,5 s. (Den gamle `stopService()` gjorde en
        høflig TLS-lukking som venter på svar fra en motpart som etter dvale
        ikke finnes: 17 min blind etter hver oppvåkning, og 14. des 2026 for
        godt.)

        Gjør INGENTING når biblioteket ikke er tilkoblet: `whenConnected()`
        gir da en Deferred som fyrer på NESTE forbindelse, og en avbryt-
        callback der ville tatt ned en frisk forbindelse. Returnerer True
        bare hvis en forbindelse faktisk ble avbrutt.
        """
        client = self.client
        if client is None or client.isConnected is not True:
            return False
        try:
            found: list[Any] = []
            waiting = client.whenConnected(failAfterFailures=1)
            waiting.addCallbacks(found.append, lambda _failure: None)
            if not found:
                # Ikke ferdig tilkoblet likevel. Lytteren skal ikke bli
                # hengende og fyre på en senere forbindelse.
                waiting.cancel()
                return False
            transport = found[0].transport
        except Exception:
            log.exception("[TILKOBLING] Fant ikke forbindelsen som skulle avbrytes")
            return False
        self._reconnecting = True
        self._account_authed = False
        self._wait_rounds = 0
        try:
            transport.abortConnection()
        except Exception:
            # Skal ikke skje. Blir forbindelsen stående, tar nødutgangen den.
            log.exception("[TILKOBLING] abortConnection feilet")
        return True

    def _relogin(self) -> None:
        """Start innloggingen forfra: applikasjon → konto med gjeldende tokens.

        Forbindelsen avbrytes, biblioteket kobler til igjen, og
        `_on_connected` kjører den vanlige rekka — den samme veien som hver
        vellykket innlogging i drift har gått. Å sende konto-innloggingen
        direkte på den åpne forbindelsen ville spart noen sekunder, men
        meglers oppførsel der er ikke kjent og kan ikke prøves uten å rotere
        ekte tokens. Er boten ikke tilkoblet, skjer det samme av seg selv
        ved neste tilkobling.
        """
        self._account_authed = False
        self._abort_connection()

    def _fatal_exit(self, code: int = 78) -> None:
        """Stopp reactor og avslutt prosessen med feilkode.

        Signalerer til systemd / operatør at botrestart med nye credentials
        kreves. Ikke bruk for forbigående feil.
        """
        if self.fatal_exit_code is not None:
            # Første fatale kode vinner — en 78 skal ikke bli til 79 av det
            # som skjer mens reactor stopper.
            return
        self.fatal_exit_code = code
        try:
            if reactor.running:  # type: ignore[attr-defined]
                reactor.callLater(0, reactor.stop)  # type: ignore[attr-defined]
        except Exception as e:
            log.warning("[FATAL] reactor.stop feilet: %s", e)

        def _hard_exit() -> None:
            sys.exit(code)

        reactor.callLater(2, _hard_exit)  # type: ignore[attr-defined]

    # ─────────────────────────────────────────────────────────
    #  Meldings-dispatcher
    # ─────────────────────────────────────────────────────────

    def _on_message(self, client: Client, message: Any) -> None:
        msg_type = message.payloadType
        handler = self._handlers().get(msg_type)
        if handler is None:
            log.info("[MELDING] Uhåndtert type: %s", msg_type)
        elif msg_type in _ERROR_RES_PAYLOAD_TYPES:
            # Et feilsvar bærer meldings-id-en til forespørselen det gjelder.
            # Biblioteket kaller oss FØR det fyrer forespørselens Deferred,
            # så forespørselen står fortsatt i `_pending_requests` her.
            self._on_error_res(
                Protobuf.extract(message), str(getattr(message, "clientMsgId", "") or "")
            )
        else:
            handler(Protobuf.extract(message))

    def _handlers(self) -> dict[int, Callable[[Any], None]]:
        """Bygg dispatcher-mapping. Instansierer engang per kall; billig
        nok, og unngår å holde instanser av prototype-meldinger i live
        når klassen instansieres (noen tester bygger CtraderClient uten
        ctrader-open-api-import å skape)."""
        return {
            ProtoOAApplicationAuthRes().payloadType: self._on_app_auth,
            ProtoOAAccountAuthRes().payloadType: self._on_account_auth,
            ProtoOATraderRes().payloadType: self._on_trader_info,
            ProtoOASymbolsListRes().payloadType: self._on_symbols_list,
            ProtoOASymbolByIdRes().payloadType: self._on_symbol_by_id,
            ProtoOASubscribeSpotsRes().payloadType: self._on_subscribe_spots,
            ProtoOASubscribeLiveTrendbarRes().payloadType: _noop,
            ProtoOASpotEvent().payloadType: self._on_spot,
            ProtoOAGetTrendbarsRes().payloadType: self._on_historical_bars,
            ProtoOAExecutionEvent().payloadType: self._on_execution,
            ProtoOATrailingSLChangedEvent().payloadType: self._on_trailing_sl_changed,
            ProtoOAOrderErrorEvent().payloadType: self._on_order_error,
            ProtoOAErrorRes().payloadType: self._on_error_res,
            # Feil fra proxy-laget (payloadType 50): samme felter, samme vei.
            ProtoErrorRes().payloadType: self._on_error_res,
            # Megler har lukket konto-sesjonen (2164) / ugyldiggjort tokenet
            # (2147). Ble før bare logget som «Uhåndtert type».
            ProtoOAAccountDisconnectEvent().payloadType: self._on_account_disconnect,
            ProtoOAAccountsTokenInvalidatedEvent().payloadType: self._on_token_invalidated,
            ProtoOAReconcileRes().payloadType: self._on_reconcile,
            ProtoOAGetAccountListByAccessTokenRes().payloadType: _noop,
            # Svaret håndteres via Deferred-en i `request_position_deals`.
            ProtoOADealListByPositionIdRes().payloadType: _noop,
            ProtoHeartbeatEvent().payloadType: _noop,
        }

    # ─────────────────────────────────────────────────────────
    #  Public send + spesialiserte sendere
    # ─────────────────────────────────────────────────────────

    def send(self, message: Any, timeout: int = 30) -> Any:
        """Wrapper rundt client.send med økt timeout. Kaster aldri.

        Returnerer Deferred, eller None når forespørselen ikke ble sendt.
        Caller kan addCallback hvis de trenger resultat; tidsavbrudd og
        andre feil kommer dit som None (som før), men logges nå her.

        Før kontoen er innlogget sendes bare innloggings-meldingene. Alt
        annet ville megler avvist, og biblioteket ville holdt det igjen og
        sendt det FØR innloggingen på neste forbindelse.

        Hver melding får en id som aldri brukes om igjen. Uten den bruker
        biblioteket minneadressen til svar-objektet, og den deles ut på nytt når
        objektet er borte. Da kunne en ny melding bli tatt for besvart og kastet
        uten spor, og en gammel bli sendt på neste forbindelse.
        """
        if self.client is None:
            log.debug("[SEND] client ikke initialisert — hopper over")
            return None
        desc = _describe_request(message)
        if not self._account_authed and not isinstance(message, _LOGIN_REQUESTS):
            log.log(
                logging.WARNING if isinstance(message, _ORDER_REQUESTS) else logging.DEBUG,
                "[SEND] %s ikke sendt — kontoen er ikke innlogget hos megler.",
                desc,
            )
            return None
        # Megler sender id-en tilbake i svaret, også i feilsvar.
        msg_id = str(next(self._message_ids))
        try:
            d = self.client.send(message, clientMsgId=msg_id, responseTimeoutInSeconds=timeout)
        except Exception as e:
            log.warning("[SEND] %s ikke sendt: %s", desc, e)
            return None
        try:
            self._pending_requests[msg_id] = desc
            d.addCallbacks(
                self._request_answered,
                self._request_failed,
                callbackArgs=(msg_id,),
                errbackArgs=(msg_id, desc, timeout),
            )
        except Exception:
            log.exception("[SEND] Klarte ikke å følge opp %s", desc)
        return d

    def _request_answered(self, message: Any, msg_id: str) -> Any:
        """Svar mottatt (også feilsvar — det er logget i `_on_error_res`)."""
        self._pending_requests.pop(msg_id, None)
        return message

    def _request_failed(self, failure: Any, msg_id: str, desc: str, timeout: int) -> None:
        """Forespørselen fikk ikke svar. Logg hvorfor, og gi None videre
        (callere regner None som «ikke noe svar», som før)."""
        try:
            still_waiting = self._pending_requests.pop(msg_id, None) is not None
            if failure.check(defer.TimeoutError):
                # Falt forbindelsen i mellomtiden, står forespørselen alt i
                # [FRAKOBLET]-linja og skal ikke meldes en gang til.
                if still_waiting:
                    log.warning(
                        "[TIDSAVBRUDD] %s fikk ikke svar fra megler på %s s.", desc, timeout
                    )
            else:
                log.warning("[SEND] %s kom ikke fram til megler: %s", desc, _reason_text(failure))
        except Exception:
            log.exception("[SEND] Klarte ikke å logge feilet forespørsel")
        return None

    def send_reconcile(self) -> None:
        req = ProtoOAReconcileReq()
        req.ctidTraderAccountId = self._creds.account_id
        self.send(req)

    def send_reconcile_in(self, delay_sec: float) -> None:
        """Be om en avstemming om `delay_sec` sekunder. Venter det alt en,
        skyves den i stedet: svaret gjelder alle posisjonene. Er kontoen ikke
        innlogget da, sendes den ikke; innloggingen avstemmer selv."""
        if self._ordered_reconcile is not None and self._ordered_reconcile.active():
            self._ordered_reconcile.reset(delay_sec)
            return
        self._ordered_reconcile = reactor.callLater(  # type: ignore[attr-defined]
            delay_sec, self.send_reconcile
        )

    def request_balance(self) -> None:
        """Spør megler om saldoen. Svaret kommer til `_on_trader_info`."""
        req = ProtoOATraderReq()
        req.ctidTraderAccountId = self._creds.account_id
        self.send(req)

    def quote_age_sec(self, symbol_id: int) -> float:
        """Sekunder siden kursen på symbolet sist rørte seg (uendelig når den
        ikke har rørt seg etter innlogging).

        Megleren sender siste kurs på nytt når boten logger inn, også når
        markedet er stengt. At det kommer en kurs, betyr derfor ikke at den er
        ny."""
        moved_at = self._quote_moved_at.get(symbol_id)
        return math.inf if moved_at is None else time.time() - moved_at

    def request_historical_bars(
        self, symbol_id: int, period: int = M15_PERIOD, bars_back: int = 50
    ) -> None:
        """Hent candlene fra de siste `bars_back` periodene for initialisering.

        Det er klokketid: har markedet vært stengt, kommer det færre. Default =
        50 × 15m. For 1H: kall med period=H1_PERIOD.
        """
        now_ms = int(time.time() * 1000)
        # Beregn minutter-per-bar fra period-enum
        period_minutes = {M15_PERIOD: 15, M5_PERIOD: 5, H1_PERIOD: 60}.get(period, 15)
        from_ms = now_ms - bars_back * period_minutes * 60 * 1000
        req = ProtoOAGetTrendbarsReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.symbolId = symbol_id
        req.period = period
        req.fromTimestamp = from_ms
        req.toTimestamp = now_ms
        self.send(req)

    def request_position_deals(
        self,
        position_id: int,
        from_ms: int,
        to_ms: int,
        on_result: Callable[[int, list[Any] | None], None],
    ) -> None:
        """Hent deals for én posisjon i [from_ms, to_ms] (maks én uke).

        `on_result(position_id, deals)` kalles når svaret kommer. `deals`
        er None ved sendefeil, timeout eller feilsvar — kaller må da
        beholde det den hadde. Brukes av exit-laget til å erstatte
        estimert PnL på lost-close med ekte deal-tall.
        """
        req = ProtoOADealListByPositionIdReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.positionId = position_id
        req.fromTimestamp = from_ms
        req.toTimestamp = to_ms
        d = self.send(req)
        if d is None:
            on_result(position_id, None)
            return
        expected = ProtoOADealListByPositionIdRes().payloadType

        def _done(message: Any) -> Any:
            # `send` har en stille errback → timeout/feil kommer hit som None.
            deals: list[Any] | None = None
            if message is not None and getattr(message, "payloadType", None) == expected:
                deals = list(getattr(Protobuf.extract(message), "deal", []))
            try:
                on_result(position_id, deals)
            except Exception:
                log.exception("[CALLBACK] on_result for deals pos #%s feilet", position_id)
            return message

        d.addCallback(_done)

    # ─────────────────────────────────────────────────────────
    #  Ordre-APIs (transport-only; state bor i entry/exit-laget)
    # ─────────────────────────────────────────────────────────

    def send_new_order(
        self,
        *,
        symbol_id: int,
        trade_side: str,
        volume: int,
        label: str = "",
        comment: str = "",
        order_type: str = "MARKET",
        limit_price: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        relative_stop_loss: int | None = None,
        relative_take_profit: int | None = None,
        expiration_ms: int | None = None,
        trailing_stop_loss: bool | None = None,
    ) -> Any:
        """Send ProtoOANewOrderReq. MARKET eller LIMIT.

        `trade_side` er "BUY" | "SELL"; `order_type` er "MARKET" | "LIMIT".

        SL/TP-konvensjon (cTrader Open API-spesifikk):
        - LIMIT/STOP/STOP_LIMIT: `stop_loss`/`take_profit` (absolutt pris)
        - MARKET: `relative_stop_loss`/`relative_take_profit` (heltall i
          1/10^price_digits av prisen — dvs. avstand fra fyllingsprisen).
          cTrader avviser absolutt SL/TP på MARKET med INVALID_REQUEST.
          Server beregner absolutt SL/TP fra faktisk fill og fester
          atomisk — ingen race mellom fill og separat amend.

        `trailing_stop_loss=True` aktiverer server-side trailing fra
        SL-distansen som er satt på ordren.

        `limit_price` er påkrevd for LIMIT; `expiration_ms` valgfri
        (unix ms). Caller er ansvarlig for å avrunde priser til riktig
        digits via `symbol_price_digits`.
        """
        if order_type == "LIMIT" and limit_price is None:
            raise ValueError("send_new_order: LIMIT-ordre krever limit_price")
        req = ProtoOANewOrderReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.symbolId = symbol_id
        req.tradeSide = ProtoOATradeSide.Value(trade_side)
        req.volume = volume
        if label:
            req.label = label
        if comment:
            req.comment = comment
        req.orderType = ProtoOAOrderType.Value(order_type)
        if order_type == "LIMIT":
            assert limit_price is not None  # håndheves over
            req.limitPrice = limit_price
            if expiration_ms is not None:
                req.expirationTimestamp = expiration_ms
            if stop_loss is not None:
                req.stopLoss = stop_loss
            if take_profit is not None:
                req.takeProfit = take_profit
        else:
            # MARKET (og STOP/STOP_LIMIT som ikke brukes i dag) — relative
            if relative_stop_loss is not None:
                req.relativeStopLoss = relative_stop_loss
            if relative_take_profit is not None:
                req.relativeTakeProfit = relative_take_profit
        if trailing_stop_loss is not None:
            req.trailingStopLoss = trailing_stop_loss
        return self.send(req)

    def amend_sl_tp(
        self,
        *,
        position_id: int,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trailing_stop_loss: bool | None = None,
    ) -> Any:
        """Endre SL og/eller TP på åpen posisjon.

        `trailing_stop_loss=True` aktiverer server-side trailing fra
        nåværende SL-distanse — cTrader ratchet'er SL videre selv om
        boten kobles fra. Settes til `False` for å deaktivere.
        """
        req = ProtoOAAmendPositionSLTPReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.positionId = position_id
        if stop_loss is not None:
            req.stopLoss = stop_loss
        if take_profit is not None:
            req.takeProfit = take_profit
        if trailing_stop_loss is not None:
            req.trailingStopLoss = trailing_stop_loss
        return self.send(req)

    def close_position(self, *, position_id: int, volume: int) -> Any:
        """Lukk posisjon helt eller delvis."""
        req = ProtoOAClosePositionReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.positionId = position_id
        req.volume = volume
        return self.send(req)

    def cancel_order(self, *, order_id: int) -> Any:
        """Kanseller pending (typisk LIMIT) ordre."""
        req = ProtoOACancelOrderReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.orderId = order_id
        return self.send(req)

    # ─────────────────────────────────────────────────────────
    #  Autentisering
    # ─────────────────────────────────────────────────────────

    def _on_app_auth(self, res: Any) -> None:
        log.info("[AUTH] Applikasjon autentisert. Logger inn konto...")
        req = ProtoOAAccountAuthReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.accessToken = self._creds.access_token
        self.send(req)

    def _on_account_auth(self, res: Any) -> None:
        if self._reconnecting:
            # Svar på en forbindelse boten alt har avbrutt — gjelder ikke.
            log.info("[AUTH] Konto-innlogging godkjent på en avbrutt forbindelse — ignorerer.")
            return
        log.info("[AUTH] Konto %s autentisert", self._creds.account_id)
        self._account_authed = True
        self._wait_rounds = 0
        # Innloggingen lyktes med tokenene vi har nå. Engangs-forsøkene
        # (disk-reload og refresh) står dermed til rådighet igjen ved neste
        # token-feil — ellers ville andre token-feil i samme prosess gitt
        # FATAL 78, som systemd aldri restarter. Vernet mot evig
        # refresh-løkke består: uten vellykket innlogging imellom nullstilles
        # ingenting, og andre token-feil gir fortsatt FATAL.
        self._refresh_attempted = False
        self._disk_reload_attempted = False
        self._login_awaits_balance = True
        self.request_balance()

    def _on_trader_info(self, res: Any) -> None:
        logging_in = self._login_awaits_balance
        self._login_awaits_balance = False
        # Balanse i cent → kontovaluta
        balance = res.trader.balance / 100.0
        if logging_in or balance != self.account_balance:
            log.info("[KONTO] Balanse: %.2f", balance)
        self.account_balance = balance
        self._callbacks.on_trader_info(balance)
        if not logging_in:
            return
        req = ProtoOASymbolsListReq()
        req.ctidTraderAccountId = self._creds.account_id
        req.includeArchivedSymbols = False
        self.send(req)

    # ─────────────────────────────────────────────────────────
    #  Symboler og abonnering
    # ─────────────────────────────────────────────────────────

    def _on_symbols_list(self, res: Any) -> None:
        log.info("[SYMBOLER] Mottok %d symboler", len(res.symbol))
        self._quotes_since_login.clear()
        self._quote_moved_at.clear()

        # Bygg oppslagstabell: ticker → instrument-navn
        ticker_to_instr: dict[str, str] = {}
        for instr_name, candidates in INSTRUMENT_MAP.items():
            for ticker in candidates:
                ticker_to_instr[ticker] = instr_name

        # Spor hvilke tickere per instrument som finnes hos megleren — bot
        # velger første kandidat i INSTRUMENT_MAP, men vi logger ALLE treff
        # slik at duplikat-risiko blir synlig
        found_tickers: dict[str, list[str]] = {}
        for sym in res.symbol:
            instr_name = ticker_to_instr.get(sym.symbolName)
            if not instr_name:
                continue
            found_tickers.setdefault(instr_name, []).append(sym.symbolName)
            if instr_name not in self.symbol_map:
                sid = sym.symbolId
                digits = 5  # cTrader bruker 10^5 skalering
                self.symbol_map[instr_name] = sid
                self.symbol_digits[sid] = digits
                self.symbol_pip[sid] = 10**-digits / 10
                self.spread_history[sid] = deque(maxlen=20)
                log.debug("[SYMBOL] %s → %s (sid=%s)", instr_name, sym.symbolName, sid)

        # Valider INSTRUMENT_MAP-dekning mot megleren
        missing_instruments = [name for name in INSTRUMENT_MAP if name not in self.symbol_map]
        for name in missing_instruments:
            log.warning(
                "[SYMBOL-MAP] %r har ingen match hos megler — signaler for "
                "dette instrumentet blir ignorert. Kandidater prøvd: %s",
                name,
                INSTRUMENT_MAP[name],
            )
        for name, tickers in found_tickers.items():
            if len(tickers) > 1:
                chosen = next((t for t in INSTRUMENT_MAP[name] if t in tickers), tickers[0])
                log.warning(
                    "[SYMBOL-MAP] %r har flere treff hos megler: %s — valgte %r. "
                    "Bekreft at dette er riktig kontraktspec (CFD/future/spot).",
                    name,
                    tickers,
                    chosen,
                )

        total_expected = len(INSTRUMENT_MAP)
        if total_expected > 0:
            missing_ratio = len(missing_instruments) / total_expected
            if missing_ratio > 0.5:
                log.error(
                    "[FATAL] %d/%d instrumenter mangler hos megler (%.0f%%). "
                    "Sannsynlig feilkonfigurert konto eller symbol-rename.",
                    len(missing_instruments),
                    total_expected,
                    missing_ratio * 100,
                )
                self._fatal_exit(80)
                return

        if not self.symbol_map:
            log.error("Ingen symboler funnet! Sjekk INSTRUMENT_MAP mot megler.")
            try:
                reactor.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
            return

        # Pris-feed-symboler (handles ikke, kun bid/ask-tracking)
        all_names = {sym.symbolName: sym.symbolId for sym in res.symbol}
        for price_key, candidates in PRICE_FEED_MAP.items():
            for ticker in candidates:
                if ticker in all_names:
                    sid = all_names[ticker]
                    self.price_feed_sids[price_key] = sid
                    self.symbol_digits[sid] = 5
                    log.info("[PRIS-FEED] %s → %s (sid=%s)", price_key, ticker, sid)
                    break

        # Kall on_symbols_ready FØR subscribe-throttling starter, slik at
        # bot/entry kan populere candle-buffere før første spot-event ankommer
        try:
            self._callbacks.on_symbols_ready(self)
        except Exception:
            log.exception("[CALLBACK] on_symbols_ready feilet — fortsetter")

        # ── Throttle oppstartsforespørsler (cTrader ~5 req/s) ────────────
        STEP = 0.25  # sekunder mellom hvert symbol
        sids = list(self.symbol_map.values())
        n = len(sids)
        account_id = self._creds.account_id

        def _subscribe_symbol(sid: int) -> None:
            req_spot = ProtoOASubscribeSpotsReq()
            req_spot.ctidTraderAccountId = account_id
            req_spot.symbolId.append(sid)
            req_spot.subscribeToSpotTimestamp = True
            self.send(req_spot)

            req_bar = ProtoOASubscribeLiveTrendbarReq()
            req_bar.ctidTraderAccountId = account_id
            req_bar.symbolId = sid
            req_bar.period = M15_PERIOD
            self.send(req_bar)

            req_bar5 = ProtoOASubscribeLiveTrendbarReq()
            req_bar5.ctidTraderAccountId = account_id
            req_bar5.symbolId = sid
            req_bar5.period = M5_PERIOD
            self.send(req_bar5)

        def _subscribe_h1(sid: int) -> None:
            req_bar_h1 = ProtoOASubscribeLiveTrendbarReq()
            req_bar_h1.ctidTraderAccountId = account_id
            req_bar_h1.symbolId = sid
            req_bar_h1.period = H1_PERIOD
            self.send(req_bar_h1)

        for i, sid in enumerate(sids):
            reactor.callLater(i * STEP, _subscribe_symbol, sid)  # type: ignore[attr-defined]

        h1_start = n * STEP + 0.5
        for i, sid in enumerate(sids):
            reactor.callLater(h1_start + i * 0.3, _subscribe_h1, sid)  # type: ignore[attr-defined]

        # Symbol-detaljer (én samlet forespørsel)
        detail_delay = h1_start + n * 0.3 + 0.5

        def _req_symbol_details() -> None:
            req_sym = ProtoOASymbolByIdReq()
            req_sym.ctidTraderAccountId = account_id
            for sid in self.symbol_map.values():
                req_sym.symbolId.append(sid)
            self.send(req_sym)

        reactor.callLater(detail_delay, _req_symbol_details)  # type: ignore[attr-defined]

        # Historiske 15m candles (2 s mellom hvert symbol)
        hist_start = detail_delay + 1.0
        for i, sid in enumerate(sids):
            reactor.callLater(  # type: ignore[attr-defined]
                hist_start + i * 2.0,
                self.request_historical_bars,
                sid,
                M15_PERIOD,
                _M15_HISTORY_BARS,
            )

        # Historiske 1H candles (2.5 s mellom hvert symbol)
        h1_hist_start = hist_start + n * 2.0 + 1.0
        for i, sid in enumerate(sids):
            reactor.callLater(  # type: ignore[attr-defined]
                h1_hist_start + i * 2.5,
                self.request_historical_bars,
                sid,
                H1_PERIOD,
                _H1_HISTORY_HOURS,
            )

        # Pris-feed spot-subscribe
        feed_start = n * STEP + 0.5
        feed_sids = list(self.price_feed_sids.items())

        def _sub_feed(sid: int) -> None:
            req_pf = ProtoOASubscribeSpotsReq()
            req_pf.ctidTraderAccountId = account_id
            req_pf.symbolId.append(sid)
            self.send(req_pf)

        for j, (_price_key, sid) in enumerate(feed_sids):
            reactor.callLater(feed_start + j * STEP, _sub_feed, sid)  # type: ignore[attr-defined]

        # Reconcile — etter symbol-detaljer, deretter periodisk slik at
        # ExitEngine kan prune fantom-states også uten reconnect.
        reactor.callLater(detail_delay + 0.5, self.send_reconcile)  # type: ignore[attr-defined]
        if self._reconcile_loop is None or not self._reconcile_loop.running:
            self._reconcile_loop = task.LoopingCall(self.send_reconcile)
            self._reconcile_loop.start(_RECONCILE_INTERVAL_SEC, now=False)

        log.info(
            "[KLAR] Transport initialisert — %d trading-symboler, %d feed-symboler",
            len(self.symbol_map),
            len(self.price_feed_sids),
        )

    def _on_subscribe_spots(self, res: Any) -> None:
        pass  # Stille OK

    def _on_symbol_by_id(self, res: Any) -> None:
        """Lagrer lotSize, minVolume, stepVolume, digits per symbol for
        korrekt volum- og SL/TP-avrunding."""
        for sym in res.symbol:
            sid = sym.symbolId
            if sid not in self.symbol_map.values():
                continue
            self.symbol_info[sid] = {
                "lot_size": sym.lotSize,
                "min_volume": sym.minVolume,
                "step_volume": sym.stepVolume,
                "max_volume": getattr(sym, "maxVolume", 0) or 0,
            }
            self.symbol_price_digits[sid] = sym.digits
            name = next((k for k, v in self.symbol_map.items() if v == sid), str(sid))
            log.info(
                "[SYMBOL INFO] %s: lotSize=%s minVol=%s stepVol=%s digits=%s",
                name,
                sym.lotSize,
                sym.minVolume,
                sym.stepVolume,
                sym.digits,
            )
            if name in AGRI_INSTRUMENTS:
                self._dump_agri_symbol_info(name, sym)

    def _dump_agri_symbol_info(self, name: str, sym: Any) -> None:
        """Lagrer agri symbol-specs til JSON for kalibrering av setup-generator.

        Sti i Bedrock: `~/bedrock/data/bot/agri_symbol_info.json`. Tidligere
        `~/cot-explorer/data/prices/` — endret fordi cot-explorer ikke
        eksisterer i Bedrock-parallell-drift.
        """
        import json as _json

        info_file = AGRI_SYMBOL_INFO_PATH
        existing: dict[str, Any] = {}
        if info_file.exists():
            try:
                existing = _json.loads(info_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        existing[name] = {
            "symbol_id": sym.symbolId,
            "lot_size": sym.lotSize,
            "min_volume": sym.minVolume,
            "step_volume": sym.stepVolume,
            "digits": sym.digits,
            "description": getattr(sym, "description", ""),
            "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M timezone.utc"),
        }
        info_file.parent.mkdir(parents=True, exist_ok=True)
        info_file.write_text(_json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("[AGRI SYMBOL] %s info lagret til %s", name, info_file)

    # ─────────────────────────────────────────────────────────
    #  Spot-events (bid/ask/spread — og route-til-callback)
    # ─────────────────────────────────────────────────────────

    def _on_spot(self, event: Any) -> None:
        sid = event.symbolId
        digits = self.symbol_digits.get(sid, 5)
        now = time.time()
        self._last_spot_time = now
        self._last_spot_per_sid[sid] = now
        # Hvis symbol har kommet tilbake etter silence, rydd flagget
        self._symbol_silent_logged.discard(sid)

        if event.HasField("bid"):
            self.last_bid[sid] = event.bid / (10**digits)
        if event.HasField("ask"):
            self.last_ask[sid] = event.ask / (10**digits)
        for side in ("bid", "ask"):
            if event.HasField(side):
                price = getattr(event, side)
                if self._quotes_since_login.get((sid, side), price) != price:
                    self._quote_moved_at[sid] = now
                self._quotes_since_login[(sid, side)] = price

        if sid in self.last_bid and sid in self.last_ask:
            spread = self.last_ask[sid] - self.last_bid[sid]
            if sid in self.spread_history:
                self.spread_history[sid].append(spread)

        # Route til bot-laget (candle-handling + evaluering)
        try:
            self._callbacks.on_spot(event)
        except Exception:
            log.exception("[CALLBACK] on_spot feilet")

    # ─────────────────────────────────────────────────────────
    #  Historical bars + execution + errors + reconcile → callbacks
    # ─────────────────────────────────────────────────────────

    def _on_historical_bars(self, res: Any) -> None:
        try:
            self._callbacks.on_historical_bars(res)
        except Exception:
            log.exception("[CALLBACK] on_historical_bars feilet")

    def _on_execution(self, event: Any) -> None:
        try:
            self._callbacks.on_execution(event)
        except Exception:
            log.exception("[CALLBACK] on_execution feilet")
        # Også når callbacken feiler: saldoen er endret uansett.
        if _changes_balance(event):
            self.request_balance()

    def _on_trailing_sl_changed(self, event: Any) -> None:
        try:
            self._callbacks.on_trailing_sl_changed(event)
        except Exception:
            log.exception("[CALLBACK] on_trailing_sl_changed feilet")

    def _on_order_error(self, event: Any) -> None:
        try:
            self._callbacks.on_order_error(event)
        except Exception:
            log.exception("[CALLBACK] on_order_error feilet")

    def _on_error_res(self, event: Any, client_msg_id: str = "") -> None:
        """Feilsvar fra megler (ProtoOAErrorRes / ProtoErrorRes).

        Alltid én WARNING-linje. Token-koder går token-stien, «ikke
        innlogget»-koder gir ny innlogging, alt annet går til callbacken.
        """
        raw_code = getattr(event, "errorCode", "")
        err_code = raw_code if isinstance(raw_code, str) else ""
        self._log_error_res(event, client_msg_id)
        if err_code in AUTH_FATAL_ERROR_CODES:
            if self._reconnecting:
                # Boten har alt avbrutt denne forbindelsen (f.eks. etter 2164
                # et øyeblikk før, eller etter forrige token-feil i samme
                # segment). Er tokenet virkelig ugyldig, avviser megler
                # konto-innloggingen på den nye forbindelsen, og da behandles
                # det der — én gang.
                log.info("[AUTH] %s kom på en forbindelse som alt er avbrutt.", err_code)
                return
            self._handle_token_error(err_code)
            return
        if err_code in AUTH_RELOGIN_ERROR_CODES and self._account_authed and not self._reconnecting:
            # Megler regner oss ikke som innlogget, men det gjorde vi selv.
            # (Mens en innlogging pågår gjør vi ingenting her — fristen i
            # watchdogen passer på den.)
            log.warning("[AUTH] %s — logger inn på nytt med gjeldende tokens.", err_code)
            self._relogin()
        try:
            self._callbacks.on_error_res(event)
        except Exception:
            log.exception("[CALLBACK] on_error_res feilet")

    def _log_error_res(self, event: Any, client_msg_id: str) -> None:
        """Én WARNING per feilsvar: kode, beskrivelse og hvilken forespørsel
        det gjaldt (når meldings-id-en peker på en vi venter svar på)."""
        try:
            code = self._mask(str(getattr(event, "errorCode", "") or "")) or "ukjent kode"
            description = (
                self._mask(str(getattr(event, "description", "") or "")) or "ingen beskrivelse"
            )
            request = self._pending_requests.get(client_msg_id) if client_msg_id else None
            log.warning(
                "[FEILSVAR] %s: %s — gjaldt %s%s",
                code,
                description,
                request or "ukjent forespørsel",
                _maintenance_text(getattr(event, "maintenanceEndTimestamp", 0)),
            )
        except Exception:
            log.exception("[FEILSVAR] Klarte ikke å logge feilsvar fra megler")

    def _mask(self, text: str) -> str:
        """Fjern tokens og app-hemmelighet fra tekst megler har sendt, før
        den logges. Megler skal ikke gjengi dem, men journalen er ikke
        stedet å oppdage det."""
        for secret in (
            self._creds.access_token,
            self._creds.refresh_token,
            self._creds.client_secret,
        ):
            if isinstance(secret, str) and secret and secret in text:
                text = text.replace(secret, "***")
        return text

    def _handle_token_error(self, err_code: str) -> None:
        """Megler godtar ikke tokenet: disk-reload → refresh → FATAL 78.

        Refresh brukes høyst én gang mellom to vellykkede konto-innlogginger
        (flaggene nullstilles i `_on_account_auth`) så lenge OAuth-serveren
        svarer. Avslår den, leses disk én gang til før det blir FATAL. Svarer
        den ikke, prøves det på nytt når innloggingsfristen går ut. Se
        `_continue_after_failed_refresh`.
        """
        if not self._disk_reload_attempted:
            self._disk_reload_attempted = True
            if self._try_reload_tokens_from_disk():
                log.warning(
                    "[AUTH] %s — secrets.env har nyere tokens enn prosessen; "
                    "logger inn på nytt med dem.",
                    err_code,
                )
                self._relogin()
                return
        if self._creds.refresh_token and not self._refresh_attempted:
            wait = self._refresh_not_before - time.time()
            if wait > 0:
                # OAuth-serveren svarte ikke sist. Les disk på nytt ved neste
                # token-feil, og la innloggingsfristen styre når den kommer.
                self._disk_reload_attempted = False
                self._account_authed = False
                log.info("[AUTH] %s — venter %.0f s med nytt token-kall.", err_code, wait)
                return
            self._refresh_attempted = True
            log.warning(
                "[AUTH] %s — forsøker token-refresh (engangs-retry).",
                err_code,
            )
            if self._try_refresh_and_reauth():
                return
        log.error(
            "[FATAL] cTrader auth-feil: %s — token må regenereres og bot restartes",
            err_code,
        )
        self._fatal_exit(78)

    def _on_account_disconnect(self, event: Any) -> None:
        """Melding 2164: megler har lukket konto-sesjonen (vedlikehold,
        utløpt token …). Ny innlogging med en gang — før ventet boten på
        fem minutters spot-stillhet, eller for alltid hvis spot fortsatte."""
        try:
            account = getattr(event, "ctidTraderAccountId", None)
            if account != self._creds.account_id:
                log.info("[AUTH] Melding 2164 gjelder konto %s, ikke vår — ignorerer.", account)
                return
            self._session_closed_by_broker("konto-sesjonen er lukket (melding 2164)")
        except Exception:
            log.exception("[AUTH] Håndtering av melding 2164 feilet")

    def _on_token_invalidated(self, event: Any) -> None:
        """Melding 2147: tokenet er ugyldiggjort (fornyet av en annen
        prosess, trukket tilbake …) og sesjonen mot kontoen er avsluttet."""
        try:
            accounts = list(getattr(event, "ctidTraderAccountIds", None) or [])
            if self._creds.account_id not in accounts:
                log.info("[AUTH] Melding 2147 gjelder konto %s, ikke vår — ignorerer.", accounts)
                return
            reason = self._mask(str(getattr(event, "reason", "") or ""))
            detail = f": {reason}" if reason else ""
            self._session_closed_by_broker(f"tokenet er ugyldiggjort (melding 2147{detail})")
        except Exception:
            log.exception("[AUTH] Håndtering av melding 2147 feilet")

    def _session_closed_by_broker(self, what: str) -> None:
        if not self._account_authed or self._reconnecting:
            log.info("[AUTH] Megler melder at %s — ny innlogging pågår allerede.", what)
            return
        log.warning("[AUTH] Megler melder at %s — logger inn på nytt nå.", what)
        self._relogin()

    def _try_reload_tokens_from_disk(self) -> bool:
        """Les tokens fra secrets.env og ta dem i bruk hvis de er endret.

        Leser fila direkte (ikke `os.environ` — env er et øyeblikksbilde
        fra prosess-start og er nettopp det som er utdatert). Returnerer
        True kun hvis access-tokenet på disk er forskjellig fra det i
        minnet; da er in-memory creds oppdatert og caller skal logge inn
        på nytt (`_relogin`). Refresh-token tas med i samme slengen siden
        Spotware roterer begge samtidig.
        """
        try:
            on_disk = load_secrets(DEFAULT_SECRETS_PATH)
        except Exception:
            log.exception("[AUTH] Klarte ikke å lese secrets.env for token-reload")
            return False

        disk_access = on_disk.get("CTRADER_ACCESS_TOKEN")
        if not disk_access or disk_access == self._creds.access_token:
            return False

        self._creds.access_token = disk_access
        disk_refresh = on_disk.get("CTRADER_REFRESH_TOKEN")
        if disk_refresh:
            self._creds.refresh_token = disk_refresh
        return True

    def _try_refresh_and_reauth(self) -> bool:
        """Refresh OAuth-tokens og start full innlogging på nytt.

        Returnerer True når ny innlogging (applikasjon → konto) er satt i
        gang eller kommer av seg selv — da skal caller IKKE kalle
        `_fatal_exit`. False = nye tokens kom, men kan ikke brukes eller
        lagres; fall through til FATAL.
        """
        try:
            payload = refresh_ctrader_access_token(self._creds)
        except RefreshTokenError as exc:
            log.error("[AUTH] Refresh-token-call feilet: %s", exc)
            self._continue_after_failed_refresh(exc)
            return True

        new_access = payload.get("access_token")
        new_refresh = payload.get("refresh_token") or self._creds.refresh_token
        if not new_access:
            log.error("[AUTH] Refresh-respons manglet access_token: %r", payload)
            return False

        # Persist før vi swapper in-memory state — hvis disk-skriv feiler
        # vil neste prosess-oppstart fortsatt ha gammel token, og vi
        # exiter via FATAL i stedet for å kjøre videre med en token vi
        # ikke kan gjenta etter restart.
        try:
            update_secrets_env_var("CTRADER_ACCESS_TOKEN", new_access, DEFAULT_SECRETS_PATH)
            if new_refresh:
                update_secrets_env_var("CTRADER_REFRESH_TOKEN", new_refresh, DEFAULT_SECRETS_PATH)
        except Exception:
            log.exception("[AUTH] Klarte ikke å persistere nye tokens til secrets.env")
            return False

        self._creds.access_token = new_access
        self._creds.refresh_token = new_refresh
        log.info(
            "[AUTH] Tokens refreshet OK — logger inn på nytt (applikasjon → konto) med nytt token."
        )
        self._relogin()
        return True

    def _continue_after_failed_refresh(self, exc: RefreshTokenError) -> None:
        """Ett mislykket fornyelseskall er ikke grunn til å gi opp for godt
        (FATAL 78 restartes aldri av systemd). To ting kan ligge bak:

        - OAuth avslo refresh-tokenet. Regnbue bruker samme app og samme
          secrets.env, og begge logger inn i de samme sekundene etter dvale.
          Har den fornyet et øyeblikk før, avslås vårt kall, og de nye
          tokenene kommer på disk rett etterpå. Logg inn på nytt nå; godtas
          tokenet fortsatt ikke, leses disk én gang til (ca. 4 s senere). Er
          disk uendret da, er tokenet virkelig dødt, og det blir FATAL 78
          fordi refresh-forsøket er brukt.
        - OAuth-serveren svarte ikke. Det sier ingenting om tokenet, så
          forsøket regnes ikke som brukt. Neste kommer når
          innloggingsfristen (`reconnect.account_auth_timeout_sec`) har
          avbrutt denne forbindelsen, og aldri tidligere enn fristen selv
          (`_refresh_not_before`) — også om megler lukker forbindelsen før.
        """
        self._disk_reload_attempted = False
        if exc.server_unavailable:
            pause = self._startup.reconnect.account_auth_timeout_sec
            self._refresh_attempted = False
            self._refresh_not_before = time.time() + pause
            # Kontoen er ute uansett. Fristen regnes herfra.
            self._account_authed = False
            self._wait_rounds = 0
            log.warning(
                "[AUTH] OAuth-serveren svarte ikke, så tokenet er ikke avvist. Nytt forsøk "
                "om ca. %d s.",
                pause,
            )
            return
        log.warning(
            "[AUTH] Fornyelsen ble avslått. Logger inn på nytt og leser secrets.env en gang "
            "til, i tilfelle en annen prosess nettopp har fornyet tokenet."
        )
        self._relogin()

    def _on_reconcile(self, res: Any) -> None:
        try:
            self._callbacks.on_reconcile(res)
        except Exception:
            log.exception("[CALLBACK] on_reconcile feilet")
        # Fanger det boten ikke fikk melding om (en tapt lukking, et uttak).
        # Til slutt, så en stopp callbacken sender på nytt, går ut først.
        self.request_balance()

    # ─────────────────────────────────────────────────────────
    #  Heartbeat + watchdog
    # ─────────────────────────────────────────────────────────

    def _send_heartbeat(self) -> None:
        # Bare når forbindelsen er oppe. Uten forbindelse holder biblioteket
        # hjerteslaget igjen; når det så har tidsavbrutt (10 s) og neste
        # tilkoblingsforsøk feiler, kaster biblioteket AlreadyCalledError —
        # en «Unhandled error in Deferred»-traceback i journalen per
        # hjerteslag så lenge nettet er nede.
        if self.client is None or self.client.isConnected is not True:
            return
        try:
            d = self.client.send(ProtoHeartbeatEvent(), responseTimeoutInSeconds=10)
            d.addErrback(lambda f: None)
        except Exception:
            pass

    def _watchdog_check(self) -> None:
        """Én watchdog-runde (hvert 30. s). Kaster aldri: en exception ut av
        en LoopingCall stopper den for godt, og da er både spot-vakta og
        nødutgangen borte uten at noe synes."""
        try:
            self._watchdog_round()
        except Exception:
            log.exception("[WATCHDOG] Runden feilet — fortsetter i neste")

    def _watchdog_round(self) -> None:
        if self.fatal_exit_code is not None:
            return  # boten er på vei ned
        if not self._account_authed or self._reconnecting:
            self._supervise_login()
            return
        # Innlogget: overvåk at spot-data strømmer inn.
        self._wait_rounds = 0
        if self._last_spot_time is None:
            return
        elapsed = time.time() - self._last_spot_time
        if elapsed > _WATCHDOG_RECONNECT_SEC:
            log.warning(
                "[WATCHDOG] Ingen spot-data på %ds — avbryter forbindelsen og kobler til på nytt.",
                int(elapsed),
            )
            self._relogin()
            return
        if elapsed > _WATCHDOG_WARN_SEC:
            log.warning(
                "[WATCHDOG] Ingen spot-data på %ds — stille marked eller tap av tilkobling.",
                int(elapsed),
            )

        if elapsed < _WATCHDOG_GLOBAL_FRESH_SEC:
            self._check_symbol_silence()

    def _supervise_login(self) -> None:
        """Watchdog-runde mens kontoen IKKE er innlogget.

        - TCP er oppe, men megler har ikke godkjent konto-innloggingen innen
          `reconnect.account_auth_timeout_sec`: avbryt og prøv på nytt i
          samme prosess. En restart hjelper ikke når megler er problemet
          (12. des 2026: fire timer der megler tok imot uten å logge inn
          kontoen), og med standardverdien 180 s fyller slike avbrudd ikke
          reconnect-budsjettet alene.
        - Ingen forbindelse (eller et avbrudd som ikke slår inn) og ingen
          livstegn fra gjenoppkoblingen på `reconnect.stall_exit_sec`:
          nødutgang, exit 79, som systemd restarter. Livstegn er ny
          tilkobling, frakobling og hvert feilede tilkoblingsforsøk
          (`_retry_policy`) — så nett nede gir ingen restart, og boten
          logger inn når nettet er tilbake. En restart nullstiller tilstand
          som bare ligger i minnet for åpne posisjoner; derfor siste utvei.

        Ventetiden telles i våkne watchdog-runder: runde nr. n kommer
        mellom (n−1)·30 og n·30 s etter livstegnet, og det er det minste som
        regnes. Fristene slår dermed inn 0–30 s etter at de er passert, og
        aldri fordi maskinen har sovet.
        """
        rc = self._startup.reconnect
        self._wait_rounds += 1
        waited = (self._wait_rounds - 1) * _WATCHDOG_INTERVAL_SEC
        connected = self.client is not None and self.client.isConnected is True
        if connected and not self._reconnecting:
            if waited < rc.account_auth_timeout_sec:
                return
            log.warning(
                "[AUTH] Ingen konto-innlogging minst %d s etter tilkobling — "
                "avbryter forbindelsen og prøver på nytt.",
                waited,
            )
            if self._abort_connection():
                return
            # Klarte ikke å avbryte: da er dette nødutgangens sak.
        if waited >= rc.stall_exit_sec:
            log.error(
                "[FATAL] Ingen innlogget konto og ingen livstegn fra "
                "gjenoppkoblingen på minst %d s. Avslutter (exit 79) så "
                "systemd starter boten på nytt.",
                waited,
            )
            self._fatal_exit(79)

    def _check_symbol_silence(self) -> None:
        """Varsle hvis enkelt-symbol har vært stille > 30 min (2 t for agri)
        mens andre symboler fortsatt strømmer. Indikerer rename/delist."""
        now = time.time()
        for instr_name, sid in self.symbol_map.items():
            last = self._last_spot_per_sid.get(sid)
            if last is None:
                continue
            silent_for = now - last
            threshold = (
                _SYMBOL_SILENCE_AGRI_THRESHOLD_SEC
                if instr_name in AGRI_INSTRUMENTS
                else _SYMBOL_SILENCE_THRESHOLD_SEC
            )
            if silent_for > threshold and sid not in self._symbol_silent_logged:
                log.warning(
                    "[SYMBOL-STILLHET] %s (sid=%s) ingen spot-data på %.0f min "
                    "mens global feed er fersk. Sjekk om megler har rename/"
                    "delistet symbolet.",
                    instr_name,
                    sid,
                    silent_for / 60,
                )
                self._symbol_silent_logged.add(sid)


# ─────────────────────────────────────────────────────────────
# Helper: les credentials fra env (brukes av bot/__main__.py i session 45)
# ─────────────────────────────────────────────────────────────


def load_credentials_from_env() -> CtraderCredentials:
    """Les cTrader-credentials fra miljøvariabler. Feiler hardt ved manglende.

    `CTRADER_REFRESH_TOKEN` er valgfri — fraværet logges, men er ikke en
    hard feil (back-compat med pre-12.9-konfig). Uten refresh-token vil
    `_on_error_res` fortsatt FATAL-exit ved auth-fail som før.
    """
    missing: list[str] = []
    client_id = os.environ.get("CTRADER_CLIENT_ID", "")
    client_secret = os.environ.get("CTRADER_CLIENT_SECRET", "")
    access_token = os.environ.get("CTRADER_ACCESS_TOKEN", "")
    refresh_token = os.environ.get("CTRADER_REFRESH_TOKEN", "")
    account_id_raw = os.environ.get("CTRADER_ACCOUNT_ID", "")

    if not client_id:
        missing.append("CTRADER_CLIENT_ID")
    if not client_secret:
        missing.append("CTRADER_CLIENT_SECRET")
    if not access_token:
        missing.append("CTRADER_ACCESS_TOKEN")
    if not account_id_raw:
        missing.append("CTRADER_ACCOUNT_ID")

    if missing:
        raise RuntimeError(f"Mangler miljøvariabler: {', '.join(missing)}")

    if not refresh_token:
        log.info(
            "[AUTH] CTRADER_REFRESH_TOKEN ikke satt — auto-refresh ved "
            "token-expiry er deaktivert. Bot vil FATAL-exite ved expiry "
            "som før."
        )

    try:
        account_id = int(account_id_raw)
    except ValueError as exc:
        raise RuntimeError(f"CTRADER_ACCOUNT_ID må være heltall, fikk {account_id_raw!r}") from exc

    return CtraderCredentials(
        client_id=client_id,
        client_secret=client_secret,
        access_token=access_token,
        account_id=account_id,
        refresh_token=refresh_token or None,
    )
