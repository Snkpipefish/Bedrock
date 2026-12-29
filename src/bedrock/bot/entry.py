"""Entry-lag: candle-handling, indikatorer, filters, confirmation, execute.

Portert fra `~/scalp_edge/trading_bot.py` session 43-44 per migrasjons-
plan (`docs/migration/bot_refactor.md § 3.2 + 8 punkt 4-5`).

**KRITISK BUG-FIX (SESSION 43):** `_recalibrate_agri_levels` er SLETTET
og kall-stedet i `_on_candle_closed` er fjernet. Agri-signaler passerer
nå uendret gjennom bot-pipelinen — setup-generator-ens reelt-nivå-baserte
SL/T1/T2/entry_zone respekteres. Se `docs/migration/bot_refactor.md § 4`
for full forklaring av bugen.

Ansvaret:
- Eie candle-buffere (15m, 5m, 1h) og indikator-state (EMA9/ATR14)
- Populere buffere fra historical-bars ved oppstart
- Route spot-events → candle-handler
- Ved lukket 15m-candle: evaluere watchlist-signaler → filters →
  confirmation → execute (gates + sizing + ordre-send)
- Evaluere `active_states`-liste (exit-logikken fyres via callback)

Scope NOT i denne session:
- `_manage_open_positions` (P0-P5 exit) — session 45
- Execution-event-handlere (`_on_execution`, `_on_reconcile`,
  `_on_order_error`) — session 45 wirer disse til ExitEngine

Wire-up i `bot/__main__.py` (session 46):
    entry = EntryEngine(client=..., safety=..., config=..., ...)
    exit_engine = ExitEngine(...)  # session 45
    client.callbacks.on_spot = entry.on_spot, og så exit_engine.check_stops
    client.callbacks.on_historical_bars = entry.on_historical_bars
    client.callbacks.on_symbols_ready = entry.on_symbols_ready
    client.callbacks.on_execution = exit_engine.on_execution
    client.callbacks.on_reconcile = exit_engine.on_reconcile
    client.callbacks.on_order_error = exit_engine.on_order_error
    comms.on_signals = entry.on_signals
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Literal
from zoneinfo import ZoneInfo

from bedrock.bot.candles import (
    PERIOD_MINUTES,
    CandleLog,
    Closed,
    Confirmation,
    LiveCandles,
    atr14,
    bar_prices,
    bar_start,
    confirm,
    sent_at,
)
from bedrock.bot.config import CandlesConfig, ReloadableConfig
from bedrock.bot.ctrader_client import H1_PERIOD, M5_PERIOD, M15_PERIOD, CtraderClient
from bedrock.bot.instruments import (
    AGRI_INSTRUMENTS,
    AGRI_SUBGROUPS,
    FX_USD_DIRECTION,
    INSTRUMENT_GROUP,
    looks_like_fx_pair,
    net_usd_direction,
    signal_trail_mult,
)
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.sizing import (
    compute_risk_lots,
    get_risk_pct,
    volume_to_lots,
)
from bedrock.bot.state import Candle, CandleBuffer, TradePhase, TradeState

CET = ZoneInfo("Europe/Oslo")

# Quote-valuta per instrument for sizing. Alt annet er USD-quoted.
_QUOTE_CURRENCY: dict[str, str] = {
    "USDJPY": "JPY",
    "USDCHF": "CHF",
    "USDCAD": "CAD",
    "USDNOK": "NOK",
}

# Så langt tilbake 15-minutterscandlene går når low er close (som før). Megleren
# tok også med candlen som pågikk da vinduet begynte.
_LOW_MODE_M15_HISTORY = timedelta(minutes=(50 + 1) * 15)

log = logging.getLogger("bedrock.bot.entry")


DEFAULT_CONFIRMATION_STATS_PATH = (
    Path.home() / "bedrock" / "data" / "bot" / "confirmation_stats.json"
)

DEFAULT_TRADE_LOG_PATH = Path.home() / "bedrock" / "data" / "bot" / "signal_log.json"

DEFAULT_CANDLE_LOG_DIR = Path.home() / "bedrock" / "data" / "bot" / "candles"

# ─────────────────────────────────────────────────────────────
# Permanent-disabled-guard (session 2026-05-26)
# ─────────────────────────────────────────────────────────────
# Bot-side last-line-of-defense. Selv om signal-server/whitelist/YAML-
# config skulle slippe disse instrumentene gjennom, blokkeres de her
# før entry-evaluering. For å reaktivere må navn fjernes både her OG
# fra PERMANENTLY_DISABLED i src/bedrock/cli/signals_all.py (synlig
# PR-endring i begge steder).
#
# Bot-navn (uppercase, etter INSTRUMENT_MAP-translasjon).
_PERMANENTLY_DISABLED_BOT_INSTRUMENTS: frozenset[str] = frozenset(
    {
        "PLATINUM",  # negativ swap begge veier + tap-historikk
        "BTC",  # 35% av margin, lav PnL-bidrag
        "ETH",  # 1.5% spread + lav PnL-bidrag
    }
)


def _noop(*_args: Any, **_kwargs: Any) -> None:  # pragma: no cover
    pass


@dataclass
class LostLevel:
    """Ett registrert tap på en signal_id: når, og på hvilket entry-nivå.

    `entry_price=None` = ukjent nivå (eldre logg-entries) → blokkerer
    uansett hvor signalets entry ligger nå (konservativt).
    """

    lost_at: datetime
    entry_price: float | None = None


def _initial_confirmation_stats() -> dict[str, Any]:
    return {
        "total": 0,
        "by_score": {0: 0, 1: 0, 2: 0, 3: 0},
        "passed": 0,
        "failed": 0,
        "strict_required": 0,
    }


def _holds_slot(state: TradeState) -> bool:
    """True når staten opptar en plass i vaktene som teller posisjoner.

    Det gjør den når posisjonen er åpen (IN_TRADE) eller ordren er sendt
    og venter på fill/aksept (`order_sent`). En MARKET-ordre blir
    IN_TRADE først når fill-meldingen kommer ca. ett sekund senere, så
    en vakt som bare teller IN_TRADE ser ikke ordre sendt på samme
    candle (14 dobbeltposisjoner 5. sep–9. des 2026).
    """
    return state.phase == TradePhase.IN_TRADE or state.order_sent


# Type-alias for callbacks som bor utenfor entry-modulen
ExecuteTradeCallback = Callable[[dict[str, Any], TradeState, Candle], None]
ManagePositionsCallback = Callable[[int, Candle], None]


class EntryEngine:
    """Signal-evaluering og confirmation-scoring for trading-bot.

    Én instans per bot-prosess. Ikke thread-safe for samtidige writes
    (Twisted reactor-tråden eier state-mutasjoner).
    """

    def __init__(
        self,
        *,
        client: CtraderClient,
        safety: SafetyMonitor,
        config: ReloadableConfig,
        active_states: list[TradeState],
        execute_trade: ExecuteTradeCallback | None = None,
        manage_open_positions: ManagePositionsCallback = _noop,
        stats_path: Path | None = None,
        trade_log_path: Path | None = None,
        candles: CandlesConfig | None = None,
        candle_log: CandleLog | None = None,
    ) -> None:
        self._client = client
        self._safety = safety
        self._config = config
        self._active_states = active_states
        # Default: bruk intern _execute_trade_impl. Callback-slot beholdes
        # slik at tester kan stubbe ordre-flyten uten å patch-e metoden.
        self._execute_trade: ExecuteTradeCallback = (
            execute_trade if execute_trade is not None else self._execute_trade_impl
        )
        self._manage_open_positions = manage_open_positions
        self._stats_path = stats_path or DEFAULT_CONFIRMATION_STATS_PATH
        self._trade_log_path = trade_log_path or DEFAULT_TRADE_LOG_PATH

        # Candle-buffere (ikke ctrader_client.symbol-state — de bor der)
        self.candle_buffers: dict[int, CandleBuffer] = {}
        self.m5_candle_buffers: dict[int, CandleBuffer] = {}
        self.h1_candle_buffers: dict[int, CandleBuffer] = {}

        # Indikatorer (rullerende lister hvor -1 = siste lukkede bar)
        self.ema9: dict[int, list[float]] = {}
        self.atr14: dict[int, list[float]] = {}
        self.atr14_5m: dict[int, float] = {}
        self.ema9_h1: dict[int, list[float]] = {}
        self.atr14_h1: dict[int, list[float]] = {}

        # Candlene med riktig sluttkurs. Med `candles.close: bid` er det de som
        # havner i bufferne over. Ellers følger de bare med i skygge.
        self.live_candles = LiveCandles()
        self._candle_rules = candles or CandlesConfig()
        self._right_close = self._candle_rules.close == "bid"
        self._candle_log = candle_log
        self._recorded: dict[tuple[int, int], datetime] = {}  # siste fra megleren
        self._shadow_failed = False

        # Siste signal-data (satt av on_signals-callback fra comms)
        self.signal_data: dict[str, Any] | None = None

        # Stats for empirisk min_score-kalibrering
        self._confirmation_stats: dict[str, Any] = _initial_confirmation_stats()

        # Spam-vern-set (nullstilles ved restart — bevisst)
        self._usd_dir_missing_logged: set[str] = set()
        self._spread_cold_logged: set[int] = set()
        self._last_expiry_log: datetime | None = None
        self._daily_loss_logged: bool = False
        self._permanently_disabled_logged: set[str] = set()

        # Loss-cooldown: signal_id → liste av tap (tidspunkt + entry-nivå).
        # signal_id er slot-hash (instrument, retning, horisont) og endres
        # aldri når nivået flytter seg — derfor nøkles blokken på NIVÅ:
        # re-entry blokkeres bare når signalets nåværende entry ligger
        # innenfor `cooldown.level_atr_mult × ATR(D1)` av et tapt entry.
        # (2026-09-05: id-basert permanent blokk hadde låst 45 av 57
        # slotter.) Lastes fra signal_log ved oppstart, oppdateres av
        # ExitEngine via `record_lost_signal()` ved hver loss-close.
        self._lost_signal_ids: dict[str, list[LostLevel]] = {}
        self._cooldown_logged: set[str] = set()
        # Re-entry-pause: (INSTRUMENT, retning) → tidspunkt for siste exit.
        # Tidsbasert og uavhengig av resultat/horisont — se
        # `CooldownConfig.reentry_pause_hours`. Lastes fra signal_log ved
        # oppstart, oppdateres av ExitEngine via `record_exit()`.
        self._last_exit_at: dict[tuple[str, str], datetime] = {}
        self._reentry_pause_logged: set[str] = set()
        self._ttl_batch_logged: set[tuple[str, str]] = set()
        self._ttl_fallback_warned: bool = False
        self._event_blackout_logged: set[tuple[str, str]] = set()
        self._same_dir_logged: set[str] = set()
        self._load_lost_signal_ids_from_log()
        self._load_recent_exits_from_log()

        self._lock = Lock()

    # ─────────────────────────────────────────────────────────
    # Callback-hooks fra CtraderClient og SignalComms
    # ─────────────────────────────────────────────────────────

    def on_symbols_ready(self, _client: CtraderClient) -> None:
        """Kalles av CtraderClient etter symbols-list er prosessert.
        Initialiserer candle-buffere og indikator-arrays for hvert sid."""
        for sid in self._client.symbol_map.values():
            self.candle_buffers[sid] = CandleBuffer()
            self.m5_candle_buffers[sid] = CandleBuffer()
            self.h1_candle_buffers[sid] = CandleBuffer()
            self.ema9[sid] = []
            self.atr14[sid] = []
            self.ema9_h1[sid] = []
            self.atr14_h1[sid] = []
        self.live_candles.on_login()

    def on_signals(self, data: dict[str, Any]) -> None:
        """Kalles av SignalComms når /signals har gitt fersk respons."""
        self.signal_data = data
        # Rydd AWAITING-states hvis signal er borte fra fersk batch:
        # LIMIT-ordrer kanselleres på server; states uten ordre (MARKET-
        # flyt før bekreftelse) fjernes så de ikke blokkerer motsatt
        # retning via KONFLIKT til neste restart.
        self._sweep_stale_limit_orders(data.get("signals", []))
        # Reset daily-loss-log-flag når ny dag begynner (via safety-hook,
        # men også her som belte-og-seler)
        # (selve reset-handling er i SafetyMonitor.reset_daily_loss_if_new_day)

    def _sweep_stale_limit_orders(self, fresh_signals: list[dict[str, Any]]) -> None:
        """Cancel og fjern AWAITING_CONFIRMATION-states hvor signal_id
        ikke lenger finnes i ferske signaler.

        Et signal "forsvinner" når orchestrator's setup_id endres (level
        flyttet > hysterese-toleranse, eller score falt under publish-
        floor). Uten cleanup blir gamle LIMIT-ordrer liggende på cTrader-
        server inntil expiry (3t SWING / 24t MAKRO) — og dedup-blokken
        i `_process_watchlist_signal` ville hindre nytt signal på samme
        (instrument, direction, horizon) fra å opprette ny state.

        To tilfeller per AWAITING-state med signal_id utenfor batchen:

        - Ingen ordre sendt (`order_sent=False`): staten er bare et
          bekreftelsesvindu. Fjernes stille — uten dette lå den til
          restart og blokkerte motsatt retning via KONFLIKT (2026-09-05).
        - LIMIT med real orderId (`order_id > 0`): kanselleres på server
          og fjernes. Placeholder -1 (sendt, ikke akseptert ennå) og
          MARKET-in-flight (`order_sent=True`, order_id None) røres ikke
          — de får fill/reject-event som rydder. Kommer det aldri noe svar
          (forbindelsen falt), rydder neste reconcile
          (`ExitEngine._release_unanswered_orders`).
        """
        if not fresh_signals:
            return
        fresh_ids = {s.get("id") for s in fresh_signals if isinstance(s, dict)}
        with self._lock:
            for state in list(self._active_states):
                if state.phase != TradePhase.AWAITING_CONFIRMATION:
                    continue
                if state.signal_id in fresh_ids:
                    continue
                if not state.order_sent and state.order_id is None:
                    log.info(
                        "[CLEANUP] %s — signal forsvunnet fra fresh batch før "
                        "bekreftelse; fjerner ventende state (%s %s).",
                        state.signal_id,
                        state.direction.upper(),
                        state.horizon,
                    )
                    self._active_states.remove(state)
                    continue
                if state.order_id is None or state.order_id <= 0:
                    continue
                # Signal forsvunnet — cancel LIMIT og fjern state
                log.info(
                    "[CLEANUP] %s — signal forsvunnet fra fresh batch, "
                    "kanselerer LIMIT order_id=%d (%s %s).",
                    state.signal_id,
                    state.order_id,
                    state.direction.upper(),
                    state.horizon,
                )
                try:
                    self._client.cancel_order(order_id=state.order_id)
                except Exception as exc:
                    log.warning(
                        "[CLEANUP] cancel_order feilet for %s (orderId=%d): %s. "
                        "Fjerner state likevel — server-side LIMIT utløper på expiry.",
                        state.signal_id,
                        state.order_id,
                        exc,
                    )
                self._active_states.remove(state)

    def on_historical_bars(self, res: Any) -> None:
        """Bootstrap candle_buffers fra historical /15m eller /1H bars."""
        sid = res.symbolId
        digits = self._client.symbol_digits.get(sid, 5)
        period = res.period if res.HasField("period") else M15_PERIOD

        buf = (
            self.h1_candle_buffers.get(sid) if period == H1_PERIOD else self.candle_buffers.get(sid)
        )
        if not buf:
            return
        self._follow_candles(lambda: self._follow_history(sid, period, res.trendbar, digits))
        if self._right_close:
            buf.candles.clear()
            buf.candles.extend(self.live_candles.closed(sid, period))
        else:
            self._load_history_on_low(buf, period, res.trendbar, digits)

        name = next((k for k, v in self._client.symbol_map.items() if v == sid), str(sid))
        if period == H1_PERIOD:
            self._update_indicators_h1(sid)
            ema_str = f"{self.ema9_h1[sid][-1]:.5f}" if self.ema9_h1.get(sid) else "N/A"
            log.info(
                "[INIT-1H] %s: %d 1H-candles lastet, EMA9=%s",
                name,
                len(buf.candles),
                ema_str,
            )
        else:
            self._update_indicators(sid)
            ema_str = f"{self.ema9[sid][-1]:.5f}" if self.ema9[sid] else "N/A"
            log.info(
                "[INIT] %s: %d historiske candles lastet, EMA9=%s",
                name,
                len(buf.candles),
                ema_str,
            )

    def _load_history_on_low(self, buf: CandleBuffer, period: int, bars: Any, digits: int) -> None:
        div = 10**digits
        oldest = datetime.now(timezone.utc) - _LOW_MODE_M15_HISTORY
        for bar in bars:
            if period != H1_PERIOD and bar_start(bar.utcTimestampInMinutes) <= oldest:
                continue
            low_i = bar.low if bar.HasField("low") else 0
            close_i = low_i + bar.deltaClose if bar.HasField("deltaClose") else low_i
            open_i = low_i + bar.deltaOpen if bar.HasField("deltaOpen") else close_i
            high_i = low_i + bar.deltaHigh if bar.HasField("deltaHigh") else close_i
            low = low_i / div
            close = close_i / div
            open_ = open_i / div
            high = high_i / div
            ts = datetime.fromtimestamp(bar.utcTimestampInMinutes * 60, tz=timezone.utc)
            buf.candles.append(
                Candle(
                    open=open_,
                    high=high,
                    low=low,
                    close=close,
                    volume=bar.volume,
                    timestamp=ts,
                )
            )

    def on_spot(self, event: Any) -> None:
        """Route spot-events — plukker trendbar-data embedded i SpotEvent."""
        sid = event.symbolId
        # Pris-feed-symboler har ingen candles — hopp over trendbar-håndtering
        if sid not in self.candle_buffers:
            return
        closed = self._follow_candles(lambda: self._follow_spot(event))
        if self._right_close:
            self._take_closed(sid, closed)
            return
        for bar in event.trendbar:
            if bar.period == M15_PERIOD:
                self._handle_trendbar(sid, bar, self.candle_buffers, fire_on_close=True)
            elif bar.period == M5_PERIOD:
                self._handle_trendbar(sid, bar, self.m5_candle_buffers, fire_on_close=False)
            elif bar.period == H1_PERIOD:
                self._handle_trendbar_h1(sid, bar)

    # ─────────────────────────────────────────────────────────
    # Candlene med riktig sluttkurs (`bedrock.bot.candles`)
    # ─────────────────────────────────────────────────────────

    def _follow_candles(self, step: Callable[[], list[Closed] | None]) -> list[Closed]:
        """Kjør ett steg for `live_candles`.

        Så lenge de bare går i skygge, skal en feil der ikke stoppe handelen:
        den logges én gang, og skyggen er av til boten starter på nytt.
        """
        if self._right_close:
            return step() or []
        if not self._candle_rules.shadow or self._shadow_failed:
            return []
        try:
            return step() or []
        except Exception:
            self._shadow_failed = True
            log.exception(
                "[CANDLE-SKYGGE] feilet og er av til neste oppstart. Handelen går som før."
            )
            return []

    def _follow_spot(self, event: Any) -> list[Closed]:
        """Ta inn prismeldingen, og skriv candlene som lukket, til fil."""
        sid = event.symbolId
        bid = self._client.last_bid.get(sid)
        if not bid:
            return []
        digits = self._client.symbol_digits.get(sid, 5)
        closed = self.live_candles.on_spot(event, digits, bid, sent_at(event))
        for done in closed:
            # bid og ask er den første kursen etterpå, altså den boten ville
            # handlet på.
            self._record_candles(
                "bot",
                sid,
                [(done.period, done.candle)],
                before=done.before,
                seen=done.seen,
                bid=bid,
                ask=self._client.last_ask.get(sid),
                sent=event.timestamp if event.HasField("timestamp") else None,
            )
        return closed

    def _take_closed(self, sid: int, closed: list[Closed]) -> None:
        """Ta i bruk candlene som lukket. Indikatorene har dem med før
        15-minutterscandlen dømmes. De på 5 minutter brukes bare av
        bekreftelsen, som leser dem selv."""
        buffers = {M15_PERIOD: self.candle_buffers, H1_PERIOD: self.h1_candle_buffers}
        for done in closed:
            if done.period in buffers:
                buffers[done.period][sid].candles.append(done.candle)
        if closed:
            self._update_indicators(sid)
            self._update_indicators_h1(sid)
        for done in closed:
            if done.period == M15_PERIOD:
                self._on_candle_closed(sid, done.candle)

    def _follow_history(self, sid: int, period: int, bars: Any, digits: int) -> None:
        """Ta inn meglerens egne candler ved innlogging.

        De ferdige som ikke er skrevet før, går til fil. De er fasiten for
        candlene boten bygger, og går over tiden boten var borte.
        """
        candles = []
        finished = datetime.now(timezone.utc) - timedelta(minutes=PERIOD_MINUTES[period])
        for bar in bars:
            start = bar_start(bar.utcTimestampInMinutes)
            if start > finished:  # pågår, og bygges av prismeldingene
                continue
            open_, high, low, close = bar_prices(bar, digits)
            candles.append(Candle(open_, high, low, low if close is None else close, 0, start))
        self.live_candles.load_history(sid, period, candles)

        last = self._recorded.get((sid, period))
        new = [c for c in candles if not last or c.timestamp > last]
        if new:
            self._recorded[sid, period] = max(c.timestamp for c in new)
            self._record_candles("megler", sid, [(period, c) for c in new])

    def _record_candles(
        self,
        source: Literal["bot", "megler"],
        sid: int,
        candles: list[tuple[int, Candle]],
        **extra: Any,
    ) -> None:
        """Skriv candlene til fil. Går det ikke, handler boten videre uten."""
        if self._candle_log is None or not self._candle_rules.shadow:
            return
        name = next((k for k, v in self._client.symbol_map.items() if v == sid), str(sid))
        try:
            self._candle_log.write(source, name, candles, **extra)
        except OSError:
            self._candle_log = None
            log.exception("[CANDLE-LOGG] kunne ikke skrives og er av til neste oppstart.")

    # ─────────────────────────────────────────────────────────
    # Trendbar-handling
    # ─────────────────────────────────────────────────────────

    def _handle_trendbar(
        self, sid: int, bar: Any, buffers: dict[int, CandleBuffer], *, fire_on_close: bool
    ) -> None:
        """Prosesserer én trendbar fra SpotEvent.
        fire_on_close=True for 15m (bekreftelse + management)."""
        digits = self._client.symbol_digits.get(sid, 5)
        div = 10**digits

        low_i = bar.low if bar.HasField("low") else 0
        close_i = low_i + bar.deltaClose if bar.HasField("deltaClose") else low_i
        open_i = low_i + bar.deltaOpen if bar.HasField("deltaOpen") else close_i
        high_i = low_i + bar.deltaHigh if bar.HasField("deltaHigh") else close_i

        low = low_i / div
        close = close_i / div
        open_ = open_i / div
        high = high_i / div

        buf = buffers.get(sid)
        if not buf:
            return

        if buf.current_ts is None or bar.utcTimestampInMinutes != buf.current_ts:
            # Lukk forrige candle
            if buf.current_ts is not None:
                prev_ts = datetime.fromtimestamp(buf.current_ts * 60, tz=timezone.utc)
                closed_candle = Candle(
                    open=buf.current_open or 0.0,
                    high=buf.current_high or 0.0,
                    low=buf.current_low or 0.0,
                    close=buf.current_close or 0.0,
                    volume=0,
                    timestamp=prev_ts,
                )
                buf.candles.append(closed_candle)
                if not fire_on_close:
                    self._update_indicators(sid)  # 15m-path oppdaterer EMA9/ATR
                if fire_on_close:
                    self._on_candle_closed(sid, closed_candle)

            buf.current_ts = bar.utcTimestampInMinutes
            buf.current_open = open_
            buf.current_high = high
            buf.current_low = low
            buf.current_close = close
        else:
            buf.current_high = max(buf.current_high or high, high)
            buf.current_low = min(buf.current_low or low, low)
            buf.current_close = close

    def _handle_trendbar_h1(self, sid: int, bar: Any) -> None:
        digits = self._client.symbol_digits.get(sid, 5)
        div = 10**digits
        low_i = bar.low if bar.HasField("low") else 0
        close_i = low_i + bar.deltaClose if bar.HasField("deltaClose") else low_i
        open_i = low_i + bar.deltaOpen if bar.HasField("deltaOpen") else close_i
        high_i = low_i + bar.deltaHigh if bar.HasField("deltaHigh") else close_i
        low, close, open_, high = low_i / div, close_i / div, open_i / div, high_i / div

        buf = self.h1_candle_buffers.get(sid)
        if not buf:
            return
        if buf.current_ts is None or bar.utcTimestampInMinutes != buf.current_ts:
            if buf.current_ts is not None:
                prev_ts = datetime.fromtimestamp(buf.current_ts * 60, tz=timezone.utc)
                buf.candles.append(
                    Candle(
                        open=buf.current_open or 0.0,
                        high=buf.current_high or 0.0,
                        low=buf.current_low or 0.0,
                        close=buf.current_close or 0.0,
                        volume=0,
                        timestamp=prev_ts,
                    )
                )
                self._update_indicators_h1(sid)
            buf.current_ts = bar.utcTimestampInMinutes
            buf.current_open = open_
            buf.current_high = high
            buf.current_low = low
            buf.current_close = close
        else:
            buf.current_high = max(buf.current_high or high, high)
            buf.current_low = min(buf.current_low or low, low)
            buf.current_close = close

    # ─────────────────────────────────────────────────────────
    # Indikatorer
    # ─────────────────────────────────────────────────────────

    def _update_indicators(self, symbol_id: int) -> None:
        """EMA9 + ATR14 (Wilder) fra 15m-candle-buffer."""
        buf = self.candle_buffers.get(symbol_id)
        if buf is None:
            return
        candles = list(buf.candles)
        if len(candles) < 2:
            return

        closes = [c.close for c in candles]
        highs = [c.high for c in candles]
        lows = [c.low for c in candles]

        k = 2 / (9 + 1)
        ema = closes[0]
        emas = [ema]
        for price in closes[1:]:
            ema = price * k + ema * (1 - k)
            emas.append(ema)
        self.ema9[symbol_id] = emas

        trs = [
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
            for i in range(1, len(candles))
        ]
        if len(trs) >= 14:
            atr = sum(trs[:14]) / 14
            atrs = [atr]
            for tr in trs[14:]:
                atr = (atr * 13 + tr) / 14
                atrs.append(atr)
            self.atr14[symbol_id] = atrs

    def _update_indicators_h1(self, symbol_id: int) -> None:
        buf = self.h1_candle_buffers.get(symbol_id)
        if buf is None:
            return
        candles = list(buf.candles)
        if len(candles) < 14:
            return
        closes = [c.close for c in candles]
        highs = [c.high for c in candles]
        lows = [c.low for c in candles]

        k = 2 / (9 + 1)
        ema = closes[0]
        emas = [ema]
        for price in closes[1:]:
            ema = price * k + ema * (1 - k)
            emas.append(ema)
        self.ema9_h1[symbol_id] = emas

        trs = [
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
            for i in range(1, len(candles))
        ]
        if len(trs) >= 14:
            atr = sum(trs[:14]) / 14
            atrs = [atr]
            for tr in trs[14:]:
                atr = (atr * 13 + tr) / 14
                atrs.append(atr)
            self.atr14_h1[symbol_id] = atrs

    def _update_atr14_5m(self, symbol_id: int) -> None:
        buf = self.m5_candle_buffers.get(symbol_id)
        if buf is None:
            return
        candles = list(buf.candles)
        if len(candles) < 15:
            return
        trs = [
            max(
                candles[i].high - candles[i].low,
                abs(candles[i].high - candles[i - 1].close),
                abs(candles[i].low - candles[i - 1].close),
            )
            for i in range(1, len(candles))
        ]
        atr = sum(trs[:14]) / 14
        for tr in trs[14:]:
            atr = (atr * 13 + tr) / 14
        self.atr14_5m[symbol_id] = atr

    def get_ema9(self, symbol_id: int, offset: int = 0) -> float | None:
        """offset=0 = siste lukkede bar, offset=1 = nest siste."""
        emas = self.ema9.get(symbol_id, [])
        idx = -(offset + 1)
        return emas[idx] if len(emas) >= abs(idx) else None

    def get_atr14(self, symbol_id: int) -> float | None:
        atrs = self.atr14.get(symbol_id, [])
        return atrs[-1] if atrs else None

    def get_atr14_h1(self, symbol_id: int) -> float | None:
        atrs = self.atr14_h1.get(symbol_id, [])
        return atrs[-1] if atrs else None

    def get_ema9_h1(self, symbol_id: int, offset: int = 0) -> float | None:
        """1H EMA9 — brukes av ExitEngine for SWING/MAKRO P4 (EMA9-kryss)."""
        emas = self.ema9_h1.get(symbol_id, [])
        idx = -(offset + 1)
        return emas[idx] if len(emas) >= abs(idx) else None

    def set_manage_open_positions(self, callback: ManagePositionsCallback) -> None:
        """Sett (eller bytt ut) manage_open_positions-callbacken etter
        konstruksjon. Brukes i `bot/__main__.py` for å koble ExitEngine
        inn etter at begge er instansiert (sirkulær dep: ExitEngine
        trenger EntryEngine-ref, EntryEngine trenger manage-callback)."""
        self._manage_open_positions = callback

    def get_normal_spread(self, symbol_id: int) -> float:
        hist = self._client.spread_history.get(symbol_id, deque())
        return sum(hist) / len(hist) if hist else 0.0

    # ─────────────────────────────────────────────────────────
    # Candle-close — hoved-sløyfe
    # ─────────────────────────────────────────────────────────

    def _on_candle_closed(self, symbol_id: int, candle: Candle) -> None:
        """Ved lukket 15m-candle: evaluere watchlist + manage åpne posisjoner."""
        self._update_atr14_5m(symbol_id)

        # Daily-loss-reset (safety-hook trigger batch-commit ved rollover)
        if self._safety.reset_daily_loss_if_new_day():
            self._daily_loss_logged = False  # ny dag = nytt log-vindu

        # Bot-lås
        if self._safety.bot_locked:
            if (
                self._safety.bot_locked_until is None
                or datetime.now(timezone.utc) < self._safety.bot_locked_until
            ):
                self._manage_open_positions(symbol_id, candle)
                return
            else:
                self._safety.bot_locked = False
                log.info("[LOCK] Bot-lås opphevet.")

        # Server frossen
        if self._safety.server_frozen:
            self._manage_open_positions(symbol_id, candle)
            return

        if not self.signal_data:
            self._manage_open_positions(symbol_id, candle)
            return

        # Signal-fil utløpt
        valid_until = self.signal_data.get("valid_until")
        if valid_until:
            try:
                exp = datetime.fromisoformat(valid_until.replace("Z", "+00:00"))
                if datetime.now(timezone.utc) > exp:
                    now_min = datetime.now(timezone.utc).replace(second=0, microsecond=0)
                    if self._last_expiry_log != now_min:
                        log.info("[UTLØPT] Signalfilen er utgått — venter på nye signaler.")
                        self._last_expiry_log = now_min
                    self._manage_open_positions(symbol_id, candle)
                    return
            except (ValueError, TypeError):
                pass  # graceful — neste iterasjon prøver igjen

        # Prosesser watchlist-signaler
        # BUG-FIX Fase 8: IKKE kall _recalibrate_agri_levels på agri-signaler.
        # Setup-generator-ens reelle nivå-baserte SL/T1/T2/entry_zone
        # respekteres nå — gammel bot overstyrte dem med 1.5/2.5/3.5×ATR.
        # Rekkefølgen følger `entry_guard.same_direction_priority`: når
        # flere horisonter på samme instrument og retning bekreftes på
        # denne candlen, får den første ordren og resten stoppes av
        # samme-retning-sjekken i `_execute_trade_impl`.
        for sig in self._by_horizon_priority(self.signal_data.get("signals", [])):
            if sig.get("status") != "watchlist":
                continue
            sid_for_sig = self._client.symbol_map.get(sig.get("instrument", ""))
            if sid_for_sig != symbol_id:
                continue
            # Agri-signaler passerer NÅ uendret gjennom bot-pipelinen.
            self._process_watchlist_signal(sig, symbol_id, candle)

        self._manage_open_positions(symbol_id, candle)

    # ─────────────────────────────────────────────────────────
    # Signal-evaluering
    # ─────────────────────────────────────────────────────────

    def _process_watchlist_signal(
        self, sig: dict[str, Any], symbol_id: int, candle: Candle
    ) -> None:
        instrument = sig.get("instrument", "")

        # ── Hard-disabled-guard (session 2026-05-26) ─────────────
        # Selv om signal-server eller bot_whitelist skulle slippe
        # disse igjennom, blokkeres de her som siste line-of-defense.
        # Tilsvarende guard i src/bedrock/cli/signals_all.py:
        # PERMANENTLY_DISABLED. For å reaktivere må navn fjernes
        # FRA BÅDE STEDENE (synlig PR-endring).
        if instrument.upper() in _PERMANENTLY_DISABLED_BOT_INSTRUMENTS:
            if instrument not in self._permanently_disabled_logged:
                log.warning(
                    "[PERM-DISABLED] %s — ignoreres (se entry.py "
                    "_PERMANENTLY_DISABLED_BOT_INSTRUMENTS for hvorfor).",
                    instrument,
                )
                self._permanently_disabled_logged.add(instrument)
            return

        # Varsel hvis FX-par mangler USD-retningsmapping
        if looks_like_fx_pair(instrument) and instrument not in FX_USD_DIRECTION:
            if instrument not in self._usd_dir_missing_logged:
                log.warning(
                    "[USD-DIR] %s mangler i FX_USD_DIRECTION — USD-konflikt-sjekk "
                    "vil ikke fungere for dette paret. Legg til i bot/instruments.py.",
                    instrument,
                )
                self._usd_dir_missing_logged.add(instrument)

        # Tidlig daily-loss-gate
        if self._client.account_balance > 0 and self._safety.daily_loss_exceeded(
            self._client.account_balance, self._config.daily_loss
        ):
            if not self._daily_loss_logged:
                limit = self._safety.daily_loss_limit(
                    self._client.account_balance, self._config.daily_loss
                )
                log.warning(
                    "[DAGLIG TAP] Grense passert (%.0f ≥ %.0f) — "
                    "avviser alle nye signaler resten av dagen.",
                    self._safety.daily_loss,
                    limit,
                )
                self._daily_loss_logged = True
            return

        # Per-horisont TTL mot batch-ferskhet (ikke per-signal created_at —
        # se HorizonTTLConfig). Stale batch = pipelinen har ikke regnet
        # setupet på nytt på TTL sekunder.
        horizon = sig.get("horizon", "SWING")
        if self._batch_is_stale(horizon):
            return

        with self._lock:
            state = next(
                (s for s in self._active_states if s.signal_id == sig.get("id")),
                None,
            )

            bid = self._client.last_bid.get(symbol_id, candle.close)
            ask = self._client.last_ask.get(symbol_id, candle.close)
            price = bid if sig.get("direction") == "sell" else ask

            entry_zone = sig.get("entry_zone") or [0, 0]
            in_zone = entry_zone[0] <= price <= entry_zone[1]

            # Aktiver bekreftelsesvindu
            if in_zone and state is None:
                dirn = sig.get("direction", "")
                sig_id = sig.get("id", "")
                # Loss-cooldown: hvis denne signal_id stengte i tap
                # innenfor TTL-vinduet, ikke ta på nytt. Orchestrator
                # persisterer setup_id via hysterese — i sideways-marked
                # får vi samme signal_id om og om igjen, og uten cooldown
                # ender vi i en loss → re-entry → loss-loop. TTL slipper
                # fri etter `config.cooldown.loss_ttl_hours` slik at
                # cooldown ikke blir evig blacklist når orchestrator
                # gjenfinner samme nivå over uker.
                alert_level = float(sig.get("alert_level") or 0.0)
                sig_atr = float(sig.get("atr") or 0.0)
                blocking_loss = (
                    self._is_in_loss_cooldown(sig_id, alert_level, sig_atr) if sig_id else None
                )
                if blocking_loss is not None:
                    if sig_id not in self._cooldown_logged:
                        ttl_h = self._config.cooldown.loss_ttl_hours
                        lvl = (
                            f"@ {blocking_loss.entry_price:.5f}"
                            if blocking_loss.entry_price
                            else "@ ukjent nivå"
                        )
                        log.info(
                            "[COOLDOWN] %s [%s] — tap %s %s (entry nå %.5f, toleranse "
                            "%.2f×ATR=%.5f); blokkerer re-entry %s.",
                            sig_id,
                            horizon,
                            blocking_loss.lost_at.strftime("%Y-%m-%d %H:%M UTC"),
                            lvl,
                            alert_level,
                            self._config.cooldown.level_atr_mult,
                            self._config.cooldown.level_atr_mult * sig_atr,
                            "til nivået flytter seg"
                            if self._config.cooldown.permanent_after_loss
                            else f"i {ttl_h}t (TTL)",
                        )
                        self._cooldown_logged.add(sig_id)
                    return
                # Re-entry-pause: ingen ny entry i samme instrument+retning
                # (alle horisonter) før `reentry_pause_hours` er gått siden
                # forrige exit — også etter vinn (trail-exit → rett inn igjen).
                last_exit = self._reentry_pause_blocking(instrument, dirn)
                if last_exit is not None:
                    if sig_id not in self._reentry_pause_logged:
                        pause_h = self._config.cooldown.reentry_pause_hours
                        log.info(
                            "[RE-ENTRY-PAUSE] %s [%s] %s %s blokkert — forrige exit "
                            "%s, pause %.0ft (til %s).",
                            sig_id,
                            horizon,
                            instrument,
                            dirn,
                            last_exit.strftime("%Y-%m-%d %H:%M UTC"),
                            pause_h,
                            (last_exit + timedelta(hours=pause_h)).strftime("%Y-%m-%d %H:%M UTC"),
                        )
                        self._reentry_pause_logged.add(sig_id)
                    return
                self._reentry_pause_logged.discard(sig_id)
                # Konflikt-blokk: blokker ny entry hvis det er en MOTSATT
                # direction-state allerede aktiv for samme instrument — på
                # tvers av alle horisonter. Orchestrator's
                # `_resolve_direction_conflicts` filtrerer per signal-batch,
                # men på tvers av tidsepoker kan bot ha BUY åpen fra dag X
                # og SELL signal fra dag Y. Asymmetri-prinsipp: ett
                # instrument = én retning av gangen, uansett horisont.
                # La eksisterende posisjon håndteres av sin manage-logikk;
                # ny signal må vente til motsatt side er stengt.
                opposite_open = next(
                    (
                        s
                        for s in self._active_states
                        if getattr(s, "instrument", "") == instrument
                        and s.direction != dirn
                        and s.phase in (TradePhase.AWAITING_CONFIRMATION, TradePhase.IN_TRADE)
                    ),
                    None,
                )
                if opposite_open:
                    log.info(
                        "[KONFLIKT] %s [%s] %s blokkert — motsatt %s allerede åpen "
                        "(state %s). Venter på at motsatt side stenger.",
                        sig_id,
                        horizon,
                        dirn,
                        opposite_open.direction,
                        opposite_open.signal_id,
                    )
                    return
                # Duplikat-blokk: blokker kun samme (instrument, direction, horizon).
                # SCALP/SWING/MAKRO er uavhengige slots — en åpen scalp-buy
                # skal ikke hindre en swing-buy eller makro-buy på samme
                # instrument (egne stops/TP'er, egne tese-tidsskalaer).
                already = any(
                    s
                    for s in self._active_states
                    if getattr(s, "instrument", "") == instrument
                    and s.direction == dirn
                    and getattr(s, "horizon", "SWING") == horizon
                    and s.phase in (TradePhase.AWAITING_CONFIRMATION, TradePhase.IN_TRADE)
                )
                if already:
                    return
                # Samme retning på annen horisont = samme tese med dobbel
                # risiko (SILVER SWING+MAKRO 2026-09-04, begge stoppet
                # 14:30:01). Teller IN_TRADE + ordre-in-flight. States som
                # bare venter på bekreftelse teller IKKE her (de kan stå
                # ubekreftet i 6–24 candles); taket håndheves på nytt når
                # ordren sendes (`_blocked_at_order_send`).
                max_same = self._config.entry_guard.max_same_direction_per_instrument
                same_dir_open = self._same_direction_holders(instrument, dirn)
                if max_same > 0 and len(same_dir_open) >= max_same:
                    if sig_id not in self._same_dir_logged:
                        log.info(
                            "[SAMME-RETNING] %s [%s] %s blokkert — %d/%d %s-posisjon(er) "
                            "allerede åpen på %s (%s).",
                            sig_id,
                            horizon,
                            dirn,
                            len(same_dir_open),
                            max_same,
                            dirn,
                            instrument,
                            ", ".join(f"{s.signal_id}/{s.horizon}" for s in same_dir_open),
                        )
                        self._same_dir_logged.add(sig_id)
                    return
                self._same_dir_logged.discard(sig_id)

                hcfg_init = sig.get("horizon_config", {})
                if "exit_timeout_partial_candles" in hcfg_init:
                    exp_candles = hcfg_init["exit_timeout_partial_candles"]
                elif "exit_timeout_full_hours" in hcfg_init:
                    exp_candles = int(hcfg_init["exit_timeout_full_hours"] / 0.25)
                else:
                    group = self._config.group_params.get(_group_key(instrument, self._config))
                    default_expiry = group.expiry if group else 32
                    exp_candles = sig.get("expiry_candles", default_expiry)

                log.info(
                    "[ALERT] %s [%s] — pris %.5f i entry_zone %s",
                    sig.get("id"),
                    horizon,
                    price,
                    entry_zone,
                )
                # MAKRO: ingen fast TP, trailing aktiveres fra entry —
                # ingen tids-baserte exits, og T1-hit/giveback/EMA9-grener
                # i ExitEngine slås av via horizon-sjekk.
                is_makro = (horizon or "").upper() == "MAKRO"
                state = TradeState(
                    signal_id=sig.get("id", ""),
                    direction=dirn,
                    instrument=instrument,
                    symbol_id=symbol_id,
                    expiry_candles=exp_candles,
                    t1_price=sig.get("t1", 0.0),
                    stop_price=sig.get("stop", 0.0),
                    horizon=horizon,
                    horizon_config=hcfg_init,
                    correlation_group=sig.get("correlation_group"),
                    trail_active=is_makro,
                    atr_d1=sig_atr,
                )
                self._active_states.append(state)

            if state is None or state.phase != TradePhase.AWAITING_CONFIRMATION:
                return

            # Filtre
            if not self._passes_filters(sig, symbol_id):
                return

            # Bekreftelse
            state.confirmation_candles += 1
            hcfg = sig.get("horizon_config", {})
            min_score = hcfg.get(
                "confirmation_min_score", self._config.confirmation.min_score_default
            )
            strict_score = hcfg.get("confirmation_strict_score", 3)

            if self._check_confirmation(
                sig, symbol_id, candle, min_score=min_score, strict_score=strict_score
            ):
                self._execute_trade(sig, state, candle)
            else:
                confirm_limit = sig.get("confirmation_candle_limit") or hcfg.get(
                    "confirmation_max_candles",
                    self._config.confirmation.max_candles_default,
                )
                if state.confirmation_candles >= confirm_limit:
                    log.info(
                        "[UTLØPT] %s [%s] — %d candles uten bekreftelse.",
                        sig.get("id"),
                        horizon,
                        state.confirmation_candles,
                    )
                    self._active_states.remove(state)

    # ─────────────────────────────────────────────────────────
    # Filters
    # ─────────────────────────────────────────────────────────

    def _passes_filters(self, sig: dict[str, Any], symbol_id: int) -> bool:
        gs = (self.signal_data or {}).get("global_state", {})
        rules = (self.signal_data or {}).get("rules", {})

        is_agri = sig.get("instrument", "") in AGRI_INSTRUMENTS

        # USDA blackout — blokker agri-entry under rapporter
        if is_agri:
            usda_bo = gs.get("usda_blackout") or {}
            instr_bo = usda_bo.get(sig.get("instrument", ""))
            if instr_bo:
                log.info(
                    "[FILTER] %s — USDA blackout: %s om %st",
                    sig.get("id"),
                    instr_bo.get("report"),
                    instr_bo.get("hours_away"),
                )
                return False

        # Event-blackout (server bygger fra calendar_ff: high-impact-events
        # for instrumentets valutaer innenfor [−after, +before]). SILVER
        # SWING+MAKRO 2026-09-04 ble åpnet 10:00 på NFP-dag og stoppet med
        # slippage 14:30:01 — nøyaktig ved publisering.
        event_bo = gs.get("event_blackout") or {}
        instr_bo = event_bo.get(sig.get("instrument", "")) if isinstance(event_bo, dict) else None
        if isinstance(instr_bo, dict):
            key = (str(sig.get("id")), str(instr_bo.get("event")))
            if key not in self._event_blackout_logged:
                log.info(
                    "[FILTER] %s — event-blackout: %s (%s) om %s min",
                    sig.get("id"),
                    instr_bo.get("event"),
                    instr_bo.get("country"),
                    instr_bo.get("minutes_away"),
                )
                self._event_blackout_logged.add(key)
            return False

        # Spread cold-start-vern
        spread_samples = len(self._client.spread_history.get(symbol_id, ()))
        min_samples = self._config.spread.min_samples
        if spread_samples < min_samples:
            if symbol_id not in self._spread_cold_logged:
                log.info(
                    "[FILTER] %s — utilstrekkelig spread-historikk (%d/%d samples). "
                    "Venter på flere spot-events.",
                    sig.get("id"),
                    spread_samples,
                    min_samples,
                )
                self._spread_cold_logged.add(symbol_id)
            return False

        # Spread-grense
        normal_spread = self.get_normal_spread(symbol_id)
        current_spread = self._client.last_ask.get(symbol_id, 0) - self._client.last_bid.get(
            symbol_id, 0
        )
        if is_agri:
            spread_mult = self._config.spread.agri_multiplier
        else:
            # non_agri_multiplier_of_stop brukes som × stop_multiplier
            # (matcher gammel bot: stop_multiplier × 2)
            spread_mult = (
                rules.get("stop_multiplier", 3.0) * self._config.spread.non_agri_multiplier_of_stop
            )
        max_spread = spread_mult * normal_spread
        if normal_spread > 0 and current_spread > max_spread:
            log.info(
                "[FILTER] %s — spread %.5f > maks %.5f (%s).",
                sig.get("id"),
                current_spread,
                max_spread,
                "agri" if is_agri else "normal",
            )
            return False

        # R:R — horizon-differensiert. Trailing-only (t1 <= 0, MAKRO) har
        # ingen R:R å måle; tidligere ga t1=0 et absurd høyt tall som
        # «passerte» ved et uhell.
        geo = gs.get("geo_active", False)
        horizon = sig.get("horizon", "SWING")
        t1 = float(sig.get("t1") or 0.0)
        if t1 <= 0:
            return True
        min_rr = self._horizon_min_rr(horizon)
        if geo:
            min_rr = max(min_rr, rules.get("min_rr_geo", 2.0))
        risk = abs(sig.get("alert_level", 0) - sig.get("stop", 0))
        reward = abs(sig.get("alert_level", 0) - t1)
        rr = reward / risk if risk > 0 else 0
        if rr < min_rr:
            log.info(
                "[FILTER] %s [%s] — R:R %.2f < min %.2f.",
                sig.get("id"),
                horizon,
                rr,
                min_rr,
            )
            return False

        return True

    # ─────────────────────────────────────────────────────────
    # Confirmation (3-punkt)
    # ─────────────────────────────────────────────────────────

    def _check_confirmation(
        self,
        sig: dict[str, Any],
        symbol_id: int,
        candle: Candle,
        *,
        min_score: int = 2,
        strict_score: int = 3,
    ) -> bool:
        """3-punkt scoring: body ≥ cfg.body_threshold_atr_pct × 5m-ATR,
        wick-rejection, EMA9-gradient peker riktig vei."""
        points = (
            self._confirm_on_bid(sig, symbol_id)
            if self._right_close
            else self._confirm_on_low(sig, symbol_id, candle)
        )
        if points is None:
            log.debug("[BEKREFT] %s — EMA9 ikke klar ennå.", sig.get("id"))
            return False
        score = points.score
        log.info("[BEKREFT] %s %s", sig.get("id"), points)
        if not self._right_close:
            self._log_shadow_confirmation(sig, symbol_id, candle)

        # Krev strict_score hvis motstridende FX USD-retning med åpne trades
        required = min_score
        new_usd = net_usd_direction(sig.get("instrument", ""), sig.get("direction", ""))
        if new_usd:
            for s in self._active_states:
                if s.phase == TradePhase.IN_TRADE:
                    existing_usd = net_usd_direction(getattr(s, "instrument", ""), s.direction)
                    if existing_usd and existing_usd != new_usd:
                        required = strict_score
                        log.info(
                            "[MOTSTRIDENDE] %s (%s) vs %s (%s) — krever %d/3.",
                            sig.get("id"),
                            new_usd,
                            s.instrument,
                            existing_usd,
                            strict_score,
                        )
                        break

        # Akkumuler statistikk
        passed = score >= required
        self._confirmation_stats["total"] += 1
        bs = self._confirmation_stats["by_score"]
        bs[score] = bs.get(score, 0) + 1
        if passed:
            self._confirmation_stats["passed"] += 1
        else:
            self._confirmation_stats["failed"] += 1
        if required == strict_score:
            self._confirmation_stats["strict_required"] += 1

        # Persist hver 20. evaluering
        if self._confirmation_stats["total"] % 20 == 0:
            self._save_confirmation_stats()

        if passed:
            log.info("[BEKREFTET] %s ✅ (%d/%d)", sig.get("id"), score, required)
            return True
        return False

    def _confirm_on_low(
        self, sig: dict[str, Any], symbol_id: int, candle: Candle
    ) -> Confirmation | None:
        """Poengene slik de alltid er regnet: close er low, og indikatorene
        mangler candlen som nettopp lukket."""
        ema_curr = self.get_ema9(symbol_id, offset=0)
        ema_prev = self.get_ema9(symbol_id, offset=1)
        if ema_curr is None or ema_prev is None:
            return None

        close = candle.close
        open_ = candle.open
        high = candle.high
        low = candle.low
        is_buy = sig.get("direction") == "buy"
        entry_zone = sig.get("entry_zone") or [0, 0]
        zone_lo, zone_hi = entry_zone[0], entry_zone[1]

        # Poeng 1: candle-body ≥ body_threshold × 5m-ATR
        atr_5m = self.atr14_5m.get(symbol_id)
        body = abs(close - open_)
        if atr_5m and atr_5m > 0:
            body_ok = body >= self._config.confirmation.body_threshold_atr_pct * atr_5m
        else:
            body_ok = close != open_  # fallback: ikke doji

        # Poeng 2: wick-rejection
        if is_buy:
            wick_ok = low <= zone_hi and close > (high + low) / 2
        else:
            wick_ok = high >= zone_lo and close < (high + low) / 2

        # Poeng 3: EMA9 gradient
        atr_15m = self.get_atr14(symbol_id) or 1
        gradient = (ema_curr - ema_prev) / atr_15m
        if is_buy:
            ema_ok = gradient >= self._config.confirmation.ema_gradient_buy_min
        else:
            ema_ok = gradient <= self._config.confirmation.ema_gradient_sell_max
        return Confirmation(body=body_ok, wick=wick_ok, ema=ema_ok, gradient=gradient)

    def _confirm_on_bid(self, sig: dict[str, Any], symbol_id: int) -> Confirmation | None:
        """Poengene med riktig sluttkurs. Indikatorene har med candlen som nettopp
        lukket."""
        return confirm(
            self.live_candles.closed(symbol_id, M15_PERIOD),
            self.live_candles.closed(symbol_id, M5_PERIOD),
            is_buy=sig.get("direction") == "buy",
            zone=sig.get("entry_zone") or [0, 0],
            rules=self._config.confirmation,
        )

    def _log_shadow_confirmation(self, sig: dict[str, Any], symbol_id: int, candle: Candle) -> None:
        """Hva ville bekreftelsen sagt med riktig close? Bare til loggen."""

        def step() -> None:
            m15 = self.live_candles.closed(symbol_id, M15_PERIOD)
            if not m15 or m15[-1].timestamp != candle.timestamp:
                log.info("[BEKREFT-SKYGGE] %s mangler candlen", sig.get("id"))
                return
            log.info(
                "[BEKREFT-SKYGGE] %s %s close=%.5f ATR=%.5f (nå %.5f)",
                sig.get("id"),
                self._confirm_on_bid(sig, symbol_id),
                m15[-1].close,
                atr14(m15) or 0,
                self.get_atr14(symbol_id) or 0,
            )

        self._follow_candles(step)

    def _save_confirmation_stats(self) -> None:
        """Atomic write av confirmation-stats."""
        try:
            stats = dict(self._confirmation_stats)
            stats["last_updated"] = datetime.now(timezone.utc).isoformat()
            if stats["total"] > 0:
                stats["pass_rate"] = round(stats["passed"] / stats["total"], 3)
            self._stats_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix="confirm_", suffix=".json", dir=self._stats_path.parent
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(stats, f, indent=2, default=str)
                os.replace(tmp, self._stats_path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as e:
            log.warning("[M7] Kunne ikke skrive confirmation_stats: %s", e)

    # ─────────────────────────────────────────────────────────
    # Helpers
    # ─────────────────────────────────────────────────────────

    @staticmethod
    def _parse_log_timestamp(ts: str) -> datetime | None:
        """Parse `_log_trade_closed`-format: "YYYY-MM-DD HH:MM timezone.utc".

        Returnerer None hvis input er tom/uventet — kaller skal da
        behandle entry som "ukjent alder" og normalt skippe den.
        """
        if not isinstance(ts, str) or len(ts) < 16:
            return None
        try:
            return datetime.strptime(ts[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    def _batch_is_stale(self, horizon: str) -> bool:
        """True hvis signal-batchen er eldre enn horisontens TTL.

        Alder måles fra `signals_generated_at` (siste vellykkede
        signals-all-kjøring, skrevet av server fra sidecar-fila). Mangler
        feltet (eldre server) brukes `generated_at` (HTTP-tid) med én
        advarsel — det gir i praksis ingen TTL, som er fail-open.
        """
        data = self.signal_data or {}
        raw = data.get("signals_generated_at")
        if not raw:
            raw = data.get("generated_at")
            if raw and not self._ttl_fallback_warned:
                log.warning(
                    "[TTL] signals_generated_at mangler i payload — bruker generated_at "
                    "(HTTP-tid). Oppgrader signal-server for reell batch-TTL."
                )
                self._ttl_fallback_warned = True
        if not raw:
            return False
        try:
            gen_ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if gen_ts.tzinfo is None:
                gen_ts = gen_ts.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError) as e:
            log.warning("[TTL] Kunne ikke parse signals_generated_at=%r: %s", raw, e)
            return False
        age = (datetime.now(timezone.utc) - gen_ts).total_seconds()
        ttl = self._horizon_ttl_seconds(horizon)
        if age <= ttl:
            return False
        key = (str(horizon), str(raw))
        if key not in self._ttl_batch_logged:
            log.info(
                "[TTL] %s-signaler skippet — batch generert %s er %.0fs gammel > %ds",
                horizon,
                raw,
                age,
                ttl,
            )
            self._ttl_batch_logged.add(key)
        return True

    def _is_in_loss_cooldown(
        self, signal_id: str, alert_level: float = 0.0, atr: float = 0.0
    ) -> LostLevel | None:
        """Returner det tapet som blokkerer re-entry, eller None.

        Et tap blokkerer hvis (a) det ikke er utløpt (TTL når
        `permanent_after_loss=False`) OG (b) signalets nåværende
        `alert_level` ligger innenfor `level_atr_mult × atr` av tapets
        entry-pris. Tap uten kjent entry, eller kall uten alert/atr,
        blokkerer uansett nivå (konservativt). Utløpte tap ryddes som
        side-effekt så samme id kan logges på nytt ved nytt tap.
        """
        losses = self._lost_signal_ids.get(signal_id)
        if not losses:
            return None
        cfg = self._config.cooldown
        now = datetime.now(timezone.utc)
        kept: list[LostLevel] = []
        blocking: LostLevel | None = None
        for loss in losses:
            if not cfg.permanent_after_loss:
                age_h = (now - loss.lost_at).total_seconds() / 3600.0
                if age_h >= cfg.loss_ttl_hours:
                    continue  # utløpt
            kept.append(loss)
            if blocking is not None:
                continue
            if loss.entry_price is None or alert_level <= 0 or atr <= 0:
                blocking = loss
                continue
            if abs(alert_level - loss.entry_price) <= cfg.level_atr_mult * atr:
                blocking = loss
        if kept:
            self._lost_signal_ids[signal_id] = kept
        else:
            self._lost_signal_ids.pop(signal_id, None)
        if blocking is None:
            # Nivået har flyttet seg (eller TTL utløpt): ny info-log ved neste tap
            self._cooldown_logged.discard(signal_id)
        return blocking

    def _load_lost_signal_ids_from_log(self) -> None:
        """Last signal_ids med result='loss' fra signal_log.json ved oppstart.

        Sikrer at loss-cooldown overlever bot-restart. Bare entries
        innenfor `loss_ttl_hours` lastes — eldre tap droppes (uten dette
        akkumulerer cooldown evig blacklist; se commit 6acb609 / regress
        2026-05-26). Trygt no-op hvis loggen ikke finnes eller er korrupt.
        """
        path = self._trade_log_path
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("[COOLDOWN] kunne ikke lese %s: %s", path, exc)
            return
        entries = data.get("entries", []) if isinstance(data, dict) else []
        cfg = self._config.cooldown
        ttl_h = cfg.loss_ttl_hours
        max_age_h = (
            cfg.loss_level_max_age_days * 24.0
            if cfg.permanent_after_loss and cfg.loss_level_max_age_days > 0
            else (float("inf") if cfg.permanent_after_loss else float(ttl_h))
        )
        now = datetime.now(timezone.utc)
        loaded = 0
        skipped_old = 0
        skipped_unparsed = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("result") != "loss":
                continue
            sig = entry.get("signal") or {}
            sig_id = sig.get("id")
            if not isinstance(sig_id, str) or not sig_id:
                continue
            closed_at = self._parse_log_timestamp(entry.get("closed_at") or "")
            if closed_at is None:
                # Fallback: prøv timestamp (åpningstidspunkt). Bedre å
                # underestimere alder enn å la et ukjent tap låse i evig.
                closed_at = self._parse_log_timestamp(entry.get("timestamp") or "")
            if closed_at is None:
                skipped_unparsed += 1
                continue
            age_h = (now - closed_at).total_seconds() / 3600.0
            if age_h >= max_age_h:
                skipped_old += 1
                continue
            entry_price: float | None
            raw_entry = sig.get("entry")
            try:
                entry_price = float(raw_entry) if raw_entry else None
            except (TypeError, ValueError):
                entry_price = None
            if entry_price is not None and entry_price <= 0:
                entry_price = None
            bucket = self._lost_signal_ids.setdefault(sig_id, [])
            if not bucket:
                loaded += 1
            bucket.append(LostLevel(lost_at=closed_at, entry_price=entry_price))
        if loaded or skipped_old or skipped_unparsed:
            log.info(
                "[COOLDOWN] Lastet %d signal_ids med tap (%d nivåer, %s); "
                "droppet %d eldre, %d uten parsbar dato.",
                loaded,
                sum(len(v) for v in self._lost_signal_ids.values()),
                (
                    f"permanent, maks {cfg.loss_level_max_age_days}d"
                    if cfg.permanent_after_loss
                    else f"TTL={ttl_h}t"
                ),
                skipped_old,
                skipped_unparsed,
            )

    def record_lost_signal(self, signal_id: str, entry_price: float | None = None) -> None:
        """Registrer at et signal stengte i tap på `entry_price`. ExitEngine
        kaller denne fra `_log_trade_closed` slik at re-entry på samme
        nivå blokkeres umiddelbart — uten å vente på neste log-reload."""
        if not signal_id:
            return
        price = float(entry_price) if entry_price and entry_price > 0 else None
        self._lost_signal_ids.setdefault(signal_id, []).append(
            LostLevel(lost_at=datetime.now(timezone.utc), entry_price=price)
        )
        self._cooldown_logged.discard(signal_id)

    # ─────────────────────────────────────────────────────────
    # Re-entry-pause per (instrument, retning)
    # ─────────────────────────────────────────────────────────

    @staticmethod
    def _exit_key(instrument: str, direction: str) -> tuple[str, str]:
        return (instrument.strip().upper(), direction.strip().lower())

    def record_exit(
        self, instrument: str, direction: str, closed_at: datetime | None = None
    ) -> None:
        """Registrer at en posisjon i (instrument, retning) er lukket.

        ExitEngine kaller denne fra `_log_trade_closed` for enhver full
        lukking. Nyeste tidspunkt vinner, så en etterpatch med eldre
        ekte lukketid forkorter aldri en pause som allerede løper.
        """
        if not instrument or not direction:
            return
        when = closed_at or datetime.now(timezone.utc)
        key = self._exit_key(instrument, direction)
        prev = self._last_exit_at.get(key)
        if prev is None or when > prev:
            self._last_exit_at[key] = when

    def _reentry_pause_blocking(self, instrument: str, direction: str) -> datetime | None:
        """Tidspunktet for exit-en som fortsatt blokkerer, eller None."""
        pause_h = self._config.cooldown.reentry_pause_hours
        if pause_h <= 0:
            return None
        key = self._exit_key(instrument, direction)
        last = self._last_exit_at.get(key)
        if last is None:
            return None
        if datetime.now(timezone.utc) - last >= timedelta(hours=pause_h):
            self._last_exit_at.pop(key, None)  # utløpt
            return None
        return last

    def _load_recent_exits_from_log(self) -> None:
        """Last siste exit per (instrument, retning) fra signal_log.json.

        Sikrer at re-entry-pausen overlever bot-restart. Bare lukkinger
        innenfor `reentry_pause_hours` lastes. No-op hvis pausen er av
        eller loggen mangler/er korrupt.
        """
        pause_h = self._config.cooldown.reentry_pause_hours
        path = self._trade_log_path
        if pause_h <= 0 or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("[RE-ENTRY-PAUSE] kunne ikke lese %s: %s", path, exc)
            return
        entries = data.get("entries", []) if isinstance(data, dict) else []
        cutoff = datetime.now(timezone.utc) - timedelta(hours=pause_h)
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("result") is None:
                continue
            closed_at = self._parse_log_timestamp(entry.get("closed_at") or "")
            if closed_at is None or closed_at < cutoff:
                continue
            sig = entry.get("signal") or {}
            instrument = sig.get("instrument")
            direction = sig.get("direction")
            if isinstance(instrument, str) and isinstance(direction, str):
                self.record_exit(instrument, direction, closed_at)
        if self._last_exit_at:
            log.info(
                "[RE-ENTRY-PAUSE] Lastet %d ferske exits (pause %.0ft): %s",
                len(self._last_exit_at),
                pause_h,
                ", ".join(f"{i} {d}" for i, d in sorted(self._last_exit_at)),
            )

    # ─────────────────────────────────────────────────────────
    # Sizing-helpers: quote-valuta → kontovaluta
    # ─────────────────────────────────────────────────────────

    def _last_price_by_name(self, symbol_name: str) -> float:
        """Siste bid/ask for et handels- eller feed-symbol (0 hvis ukjent)."""
        sid = self._client.symbol_map.get(symbol_name) or self._client.price_feed_sids.get(
            symbol_name
        )
        if not sid:
            return 0.0
        return float(self._client.last_bid.get(sid, 0) or self._client.last_ask.get(sid, 0) or 0)

    def usd_to_account_rate(self) -> float | None:
        """USD → kontovaluta (USD<acct> fra pris-feed, f.eks. USDNOK).

        1.0 for USD-konto. None hvis kursen ikke er mottatt ennå. Brukes
        av ExitEngine for å føre estimert USD-PnL i kontovaluta (daglig
        tap og logg) så bot- og server-lukkinger regnes i samme enhet.
        """
        account = (self._config.sizing.account_currency or "USD").upper()
        if account == "USD":
            return 1.0
        px = self._last_price_by_name(f"USD{account}")
        return px if px > 0 else None

    def _quote_to_account_rate(self, instr_name: str) -> float | None:
        """Kurs for å konvertere 1 enhet quote-valuta til kontovaluta.

        Quote-valuta er USD for alle instrumenter unntatt USD-base-FX
        (USDJPY→JPY osv, se `_QUOTE_CURRENCY`). Konvertering går via
        USD: quote→USD (1/USDxxx) og USD→konto (USD<acct> fra pris-
        feed, f.eks. USDNOK). None hvis nødvendig kurs ikke er mottatt.
        """
        account = (self._config.sizing.account_currency or "USD").upper()
        quote = _QUOTE_CURRENCY.get(instr_name, "USD")
        if quote == account:
            return 1.0
        quote_to_usd = 1.0
        if quote != "USD":
            px = self._last_price_by_name(f"USD{quote}")
            if px <= 0:
                return None
            quote_to_usd = 1.0 / px
        usd_rate = self.usd_to_account_rate()
        if usd_rate is None:
            return None
        return quote_to_usd * usd_rate

    def _horizon_ttl_seconds(self, horizon: str) -> int:
        ttl_cfg = self._config.horizon_ttl
        return {
            "SCALP": ttl_cfg.scalp,
            "SWING": ttl_cfg.swing,
            "MAKRO": ttl_cfg.makro,
        }.get(horizon, ttl_cfg.swing)

    def _horizon_min_rr(self, horizon: str) -> float:
        rr_cfg = self._config.horizon_min_rr
        return {"SCALP": rr_cfg.scalp, "SWING": rr_cfg.swing, "MAKRO": rr_cfg.makro}.get(
            horizon, rr_cfg.makro
        )

    # ─────────────────────────────────────────────────────────
    # Monday-gap og agri-session (brukes av _execute_trade_impl)
    # ─────────────────────────────────────────────────────────

    def _is_monday_gap(self, symbol_id: int) -> bool:
        """Mandag-gap-gate: blokker entry hvis gap > N×ATR fra fredags close.

        Portert fra `trading_bot.py:_is_monday_gap` (1775-1793). Bruker
        `config.monday_gap.atr_multiplier` i stedet for hardkodet 2.0.
        Gjelder kun første time etter åpning (CET).
        """
        now = datetime.now(CET)
        if now.weekday() != 0 or now.hour >= 1:
            return False
        atr = self.get_atr14_h1(symbol_id) or self.get_atr14(symbol_id)
        if not atr:
            return False
        h1_buf = self.h1_candle_buffers.get(symbol_id)
        if not h1_buf or not h1_buf.candles:
            return False
        friday_close = h1_buf.candles[-1].close
        bid = self._client.last_bid.get(symbol_id, 0)
        if bid and friday_close:
            gap = abs(bid - friday_close)
            mult = self._config.monday_gap.atr_multiplier
            if gap > mult * atr:
                return True
        return False

    def _agri_session_ok(self, instrument: str) -> bool:
        """Sjekk om nåværende CET-tid er innenfor agri-sessionens åpningstider.

        Portert fra `trading_bot.py:_agri_session_ok` (308-321). Session-
        tider hentes fra `config.agri.session_times_cet` — lowercase-
        nøkler (corn/wheat/...) mot capitalized-instrument-navn.
        Ukjent instrument → True (ikke blokkér).
        """
        sessions = self._config.agri.session_times_cet
        session = sessions.get(instrument.lower())
        if session is None:
            return True
        try:
            h_o, m_o = [int(x) for x in session.start.split(":")]
            h_c, m_c = [int(x) for x in session.end.split(":")]
        except (ValueError, AttributeError):
            return True  # Graceful: malformert config → ikke blokkér
        now = datetime.now(CET)
        open_mins = h_o * 60 + m_o
        close_mins = h_c * 60 + m_c
        now_mins = now.hour * 60 + now.minute
        return open_mins <= now_mins <= close_mins

    # ─────────────────────────────────────────────────────────
    # Samme retning på tvers av horisonter: prioritet + sjekk ved ordre
    # ─────────────────────────────────────────────────────────

    def _by_horizon_priority(self, signals: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Signalene sortert etter `entry_guard.same_direction_priority`.

        Stabil sortering: horisonter som ikke står i lista havner sist og
        beholder feed-rekkefølgen seg imellom. Signal uten horisont regnes
        som SWING, som ellers i motoren. Feed-lista selv røres ikke.
        """
        priority = list(self._config.entry_guard.same_direction_priority or ())
        rank: dict[str, int] = {}
        for i, name in enumerate(priority):
            rank.setdefault(str(name).strip().upper(), i)
        last = len(priority)

        def _rank(sig: Any) -> int:
            horizon = sig.get("horizon") if isinstance(sig, dict) else None
            return rank.get(str(horizon or "SWING").strip().upper(), last)

        return sorted(signals, key=_rank)

    def _same_direction_holders(
        self, instrument: str, direction: str, *, exclude: TradeState | None = None
    ) -> list[TradeState]:
        """States som opptar plass i samme instrument og retning — alle
        horisonter. `exclude` er staten det spørres for (teller aldri selv)."""
        return [
            s
            for s in self._active_states
            if s is not exclude
            and getattr(s, "instrument", "") == instrument
            and s.direction == direction
            and _holds_slot(s)
        ]

    def _blocked_at_order_send(self, sig: dict[str, Any], state: TradeState) -> bool:
        """Gjenta re-entry-pausen og samme-retning-taket rett før ordren sendes.

        Begge sjekkes når bekreftelsesvinduet opprettes, men ordren sendes
        først når vinduet bekreftes — opptil 24 candles senere. I
        mellomtiden kan en annen horisont på samme instrument og retning
        ha fått ordre — også tidligere i SAMME candle-runde (14
        dobbeltposisjoner 5. sep–9. des 2026, sist SPX500 SELL SCALP+SWING
        9. des 16:00:00,450 og ,451) — eller en posisjon kan ha blitt
        lukket slik at pausen løper. Staten selv teller aldri med.
        Returnerer True (og logger) når ordren skal droppes; kaller
        fjerner staten.
        """
        sig_id = str(sig.get("id") or "")
        instrument = str(sig.get("instrument") or "")
        dirn = str(sig.get("direction") or "")
        horizon = str(sig.get("horizon") or "SWING")

        last_exit = self._reentry_pause_blocking(instrument, dirn)
        if last_exit is not None:
            pause_h = self._config.cooldown.reentry_pause_hours
            log.info(
                "[RE-ENTRY-PAUSE] %s [%s] %s %s blokkert ved ordresending — forrige exit "
                "%s, pause %.0ft (til %s). Fjerner ventende state.",
                sig_id,
                horizon,
                instrument,
                dirn,
                last_exit.strftime("%Y-%m-%d %H:%M UTC"),
                pause_h,
                (last_exit + timedelta(hours=pause_h)).strftime("%Y-%m-%d %H:%M UTC"),
            )
            # Neste candle stopper ALERT-sjekken signalet — uten ny logglinje.
            self._reentry_pause_logged.add(sig_id)
            return True

        max_same = self._config.entry_guard.max_same_direction_per_instrument
        holders = self._same_direction_holders(instrument, dirn, exclude=state)
        if max_same > 0 and len(holders) >= max_same:
            log.info(
                "[SAMME-RETNING] %s [%s] %s blokkert ved ordresending — %d/%d %s-posisjon(er) "
                "eller ordre allerede ute på %s (%s). Fjerner ventende state.",
                sig_id,
                horizon,
                dirn,
                len(holders),
                max_same,
                dirn,
                instrument,
                ", ".join(f"{s.signal_id}/{s.horizon}" for s in holders),
            )
            self._same_dir_logged.add(sig_id)
            return True
        return False

    # ─────────────────────────────────────────────────────────
    # _execute_trade — gates + sizing + ordre-sending
    # ─────────────────────────────────────────────────────────

    def _execute_trade_impl(self, sig: dict[str, Any], state: TradeState, candle: Candle) -> None:
        """Gater, sizer og sender ordre.

        Portert fra `trading_bot.py:_execute_trade` (1491-1732) per
        migrasjons-plan § 3.4. Ingen logikk-endring utover:
        - daily-loss leses fra `SafetyMonitor` + `DailyLossConfig` (ikke
          rules-dict)
        - oil-gate leses fra `config.oil` (ikke rules-dict hardkodet)
        - agri-grenser leses fra `config.agri` (ikke modul-konstanter)
        - sizing delegert til `bedrock.bot.sizing`
        - korrelasjonsgrenser leses fra `global_state.correlation_config`
          (uendret)
        - ordre-send delegert til `CtraderClient.send_new_order`
        - `_log_trade_opened` skriver til `~/bedrock/data/bot/signal_log.json`
          UTEN git-push (gammel bot pushet logg til cot-explorer; Bedrock
          skal ikke gjøre git i hot-path)
        """
        # Idempotency: hvis state allerede har en ordre in-flight eller
        # akseptert (order_sent / order_id), ikke send en ny. Forhindrer
        # at re-publiserte signaler eller gjentatte confirmation-events
        # lager duplikat-ordrer på cTrader. `order_sent` brukes (ikke
        # order_id=-1 for alle) slik at MARKET-states beholder
        # order_id=None og fill-håndteringen kan skille LIMIT fra MARKET.
        if state.order_sent or (state.order_id is not None and state.order_id != 0):
            log.debug(
                "[DUP-GUARD] %s — ordre allerede sendt (order_id=%s, phase=%s); "
                "hopper over ny send.",
                sig.get("id"),
                state.order_id,
                state.phase.name,
            )
            return
        if state.phase != TradePhase.AWAITING_CONFIRMATION:
            log.debug(
                "[DUP-GUARD] %s — state phase=%s, ikke AWAITING_CONFIRMATION; "
                "hopper over ordre-send.",
                sig.get("id"),
                state.phase.name,
            )
            return
        # ALERT-vaktene som kan ha fått nytt svar siden vinduet ble åpnet:
        # re-entry-pause og samme retning på annen horisont.
        if self._blocked_at_order_send(sig, state):
            self._remove_state(state)
            return
        # Reservér slot tidlig så samtidige confirmation-events ikke
        # begge kan komme forbi guarden over. Nullstilles av
        # `_remove_state` hvis en gate under avviser traden. Fra nå
        # teller staten i samme-retning-sjekken og tellevaktene, så
        # ENHVER vei ut uten sendt ordre må frigjøre plassen.
        state.order_sent = True
        state.order_sent_at = datetime.now(timezone.utc)
        try:
            self._gate_size_and_send(sig, state, candle)
        except Exception:
            # Uventet feil (misdannet signal, feil i ordre-byggingen) ville
            # ellers latt staten stå med `order_sent=True` uten ordre: den
            # sperret da neste ben og talte i gruppe- og totaltakene.
            # Ingen ordre er sendt: `send_new_order` er siste linje i
            # `_gate_size_and_send`, og `CtraderClient.send` fanger selv
            # feil fra selve sendingen — et unntak her kommer fra før noe
            # gikk til megler. Fanges og logges så resten av candle-runden
            # (andre signaler, posisjonsstyring) kjører.
            log.exception(
                "[FEIL] %s — uventet feil før ordren ble sendt; fjerner state og frigjør plassen.",
                sig.get("id"),
            )
            self._remove_state(state)

    def _gate_size_and_send(self, sig: dict[str, Any], state: TradeState, candle: Candle) -> None:
        """Resten av `_execute_trade_impl`: vakter, sizing og ordre.

        Kalles bare derfra, etter at staten har reservert plassen
        (`order_sent=True`). Hver vei ut som avviser handelen kaller
        `_remove_state(state)`.
        """
        gs = (self.signal_data or {}).get("global_state", {})
        rules = (self.signal_data or {}).get("rules", {})

        # Entry-pris basert på side
        entry_price = (
            self._client.last_ask.get(state.symbol_id, candle.close)
            if sig["direction"] == "buy"
            else self._client.last_bid.get(state.symbol_id, candle.close)
        )

        # ── Monday gap-gate ───────────────────────────────────
        if self._is_monday_gap(state.symbol_id):
            log.info(
                "[MONDAY GAP] %s — gap > %.1f×ATR, venter på 1H close.",
                sig["id"],
                self._config.monday_gap.atr_multiplier,
            )
            self._remove_state(state)
            return

        risk_per_unit = abs(entry_price - sig["stop"])
        if risk_per_unit <= 0:
            log.error("[FEIL] %s — risk_per_unit=0. Avbryter.", sig["id"])
            self._remove_state(state)
            return

        # Per-horisont LIMIT-flagg overstyrer global rules (brukes både av
        # fill-vakten under og ordre-byggingen lenger ned).
        hcfg = sig.get("horizon_config", {})
        use_limit = hcfg.get("use_limit_orders", rules.get("use_limit_orders", False))

        # ── Fill-tids-vakt: geometri på faktisk pris ─────────────
        # Generator-SL/TP er relative til alert_level; MARKET-fill skjer
        # i sonen ± confirmation-drift. LIMIT fylles på alert_level og
        # beholder planlagt geometri — vakten hoppes over. Se
        # EntryGuardConfig.
        if not use_limit and not self._passes_fill_guard(sig, entry_price, risk_per_unit):
            self._remove_state(state)
            return

        # ── Oil geo-spread-sjekk ──────────────────────────────
        instr_name = sig.get("instrument", "")
        is_oil = instr_name in ("OIL BRENT", "OIL WTI")
        if is_oil and gs.get("oil_geo_warning", False):
            oil_cfg = self._config.oil
            min_sl_pips = rules.get("oil_min_sl_pips", oil_cfg.min_sl_pips)
            max_spread_m = rules.get("oil_max_spread_mult", oil_cfg.max_spread_mult)
            spread = self._client.last_ask.get(state.symbol_id, 0) - self._client.last_bid.get(
                state.symbol_id, 0
            )
            if risk_per_unit < min_sl_pips * 0.01:
                log.warning(
                    "[GEO-OLJE BLOKKERT] %s — SL for smal (%.3f < %d pips) under geo-advarsel.",
                    sig["id"],
                    risk_per_unit,
                    min_sl_pips,
                )
                self._remove_state(state)
                return
            if spread > 0 and risk_per_unit < max_spread_m * spread:
                log.warning(
                    "[GEO-OLJE BLOKKERT] %s — SL (%.3f) < %.1f× spread (%.3f) under geo-advarsel.",
                    sig["id"],
                    risk_per_unit,
                    max_spread_m,
                    spread,
                )
                self._remove_state(state)
                return

        # ── SL-vs-spread guard (universell) ───────────────────
        # Hindrer at SL ligger så tett på entry at normal bid-ask-
        # spread alene utløser stop (NATGAS-bug 2026-05-14). Oil under
        # geo håndteres av strengere blokk over (skip-condition speiler
        # den så vi ikke dobbel-blokkerer).
        if not (is_oil and gs.get("oil_geo_warning", False)):
            spread_now = self._client.last_ask.get(state.symbol_id, 0) - self._client.last_bid.get(
                state.symbol_id, 0
            )
            horizon = (sig.get("horizon") or "SWING").upper()
            sl_spread_mult = self._config.spread.sl_min_spread_mult_for_horizon(horizon)
            rule_override = rules.get("sl_min_spread_mult")
            if rule_override is not None:
                sl_spread_mult = float(rule_override)
            if spread_now > 0 and risk_per_unit < sl_spread_mult * spread_now:
                log.warning(
                    "[SL-SPREAD BLOKKERT] %s [%s] — risk %.5f < %.2f× spread %.5f "
                    "(eff. SL-avstand etter spread = %.5f).",
                    sig["id"],
                    horizon,
                    risk_per_unit,
                    sl_spread_mult,
                    spread_now,
                    risk_per_unit - spread_now,
                )
                self._remove_state(state)
                return

        # ── Daglig tapsgrense ─────────────────────────────────
        balance = self._client.account_balance
        if balance > 0 and self._safety.daily_loss_exceeded(balance, self._config.daily_loss):
            limit = self._safety.daily_loss_limit(balance, self._config.daily_loss)
            log.warning(
                "[DAGLIG TAP] Grense nådd (%.0f ≥ %.0f). Ingen nye trades i dag.",
                self._safety.daily_loss,
                limit,
            )
            self._remove_state(state)
            return

        # ── Agri-spesifikke sjekker ───────────────────────────
        # Kjøres FØR sizing: session/spread/konkurranse-gatene er billige
        # og avviser de fleste agri-kandidater (Cotton om natten ga én
        # [VOLUM]-linje per kvarter før blokkering, 116 volum-linjer → 17
        # ordrer i uke 38/2026).
        if instr_name in AGRI_INSTRUMENTS:
            agri_cfg = self._config.agri
            # 1) Maks samtidige agri-posisjoner. Teller åpne posisjoner
            # og ordre som er sendt (`_holds_slot`), aldri staten selv.
            agri_active = sum(
                1
                for s in self._active_states
                if s is not state
                and _holds_slot(s)
                and getattr(s, "instrument", "") in AGRI_INSTRUMENTS
            )
            if agri_active >= agri_cfg.max_concurrent:
                log.info(
                    "[AGRI] %s blokkert — %d/%d agri-posisjoner aktive.",
                    sig["id"],
                    agri_active,
                    agri_cfg.max_concurrent,
                )
                self._remove_state(state)
                return

            # 1b) Sub-gruppe korrelasjon
            this_subgroup = AGRI_SUBGROUPS.get(instr_name, "")
            if this_subgroup:
                subgroup_active = sum(
                    1
                    for s in self._active_states
                    if s is not state
                    and _holds_slot(s)
                    and AGRI_SUBGROUPS.get(getattr(s, "instrument", ""), "") == this_subgroup
                )
                if subgroup_active >= agri_cfg.max_per_subgroup:
                    log.info(
                        "[AGRI] %s blokkert — subgroup '%s' full (%d/%d).",
                        sig["id"],
                        this_subgroup,
                        subgroup_active,
                        agri_cfg.max_per_subgroup,
                    )
                    self._remove_state(state)
                    return

            # 2) Session-filter
            if not self._agri_session_ok(instr_name):
                sess = agri_cfg.session_times_cet.get(instr_name.lower())
                sess_str = f"{sess.start}–{sess.end}" if sess else "?"
                log.info(
                    "[AGRI] %s blokkert — utenfor session (%s CET).",
                    sig["id"],
                    sess_str,
                )
                self._remove_state(state)
                return

            # 3) Spreadfilter — spread > max_ratio × ATR14. Uten ATR eller kurs
            # vet ikke boten om spreaden er for vid, og da sendes ingen ordre.
            # ATR mangler de første timene etter en innlogging hvis markedet
            # har vært stengt. Alle fire råvareordrene fra 9. nov til 28. des
            # 2026 gikk ut slik, med spread på rundt 1–2 × ATR.
            atr = self.get_atr14(state.symbol_id)
            bid = self._client.last_bid.get(state.symbol_id)
            ask = self._client.last_ask.get(state.symbol_id)
            if not (atr and bid and ask):
                log.info(
                    "[AGRI] %s blokkert — spreaden kan ikke vurderes (ATR=%s bid=%s ask=%s).",
                    sig["id"],
                    atr,
                    bid,
                    ask,
                )
                self._remove_state(state)
                return
            spread = ask - bid
            if spread > agri_cfg.max_spread_atr_ratio * atr:
                log.info(
                    "[AGRI] %s blokkert — spread for vid: %.5f > %.0f%%×ATR (%.5f).",
                    sig["id"],
                    spread,
                    agri_cfg.max_spread_atr_ratio * 100,
                    atr,
                )
                self._remove_state(state)
                return

        # ── Sizing (risikobasert) ─────────────────────────────
        # lots = risk_amount / (SL-avstand × enheter/lot × quote→konto).
        # Tap ved SL ≈ risk_amount uansett instrument → R-normalisert
        # eksponering. Blokkerer heller enn å gjette hvis balanse, kurs
        # eller symbol-info mangler.
        risk_pct = get_risk_pct(sig, gs, rules, self._config.risk_pct)
        if balance <= 0:
            log.warning(
                "[SIZING] %s — kontobalanse ukjent (%.2f); kan ikke risikodimensjonere. Blokkerer.",
                sig["id"],
                balance,
            )
            self._remove_state(state)
            return
        risk_amount = balance * (risk_pct / 100.0)
        if instr_name in AGRI_INSTRUMENTS:
            risk_amount *= self._config.sizing.agri_risk_factor
        quote_rate = self._quote_to_account_rate(instr_name)
        if quote_rate is None:
            log.warning(
                "[SIZING] %s — mangler valutakurs quote→%s for %s. Blokkerer.",
                sig["id"],
                self._config.sizing.account_currency,
                instr_name,
            )
            self._remove_state(state)
            return
        symbol_info = self._client.symbol_info.get(state.symbol_id)
        sl_distance = abs(entry_price - float(sig["stop"]))
        volume_units, desired_lots, size_block = compute_risk_lots(
            risk_amount=risk_amount,
            sl_distance=sl_distance,
            symbol_info=symbol_info,
            quote_to_account=quote_rate,
            min_lot_max_overshoot=self._config.sizing.min_lot_max_overshoot,
        )
        if size_block or volume_units <= 0:
            log.warning(
                "[SIZING] %s [%s] blokkert — %s (risk %.0f %s, SL-avstand %.5f).",
                sig["id"],
                instr_name,
                size_block or "volum=0",
                risk_amount,
                self._config.sizing.account_currency,
                sl_distance,
            )
            self._remove_state(state)
            return
        log.info(
            "[VOLUM] %s: risk %.0f %s / (SL %.5f × %s enh/lot × kurs %.4f) = %s lot → %d enheter",
            instr_name,
            risk_amount,
            self._config.sizing.account_currency,
            sl_distance,
            (symbol_info or {}).get("lot_size", 0) / 100.0,
            quote_rate,
            desired_lots,
            volume_units,
        )

        # ── Korrelasjonsgating ────────────────────────────────
        # Makro/swing/scalp behandles uavhengig i samme instrument: kun
        # posisjoner med SAMME horisont teller mot per-gruppe-taket.
        # Både gruppe- og totaltaket teller åpne posisjoner og ordre som
        # er sendt (`_holds_slot`) — ellers ser ikke to ordre i samme
        # candle-runde hverandre. Staten selv telles aldri.
        this_horizon = (sig.get("horizon") or "SWING").upper()
        this_group = sig.get("correlation_group") or INSTRUMENT_GROUP.get(instr_name, "")
        corr_cfg = gs.get("correlation_config", {})
        if this_group:
            group_count = 0
            for s in self._active_states:
                s_group = getattr(s, "correlation_group", None) or INSTRUMENT_GROUP.get(
                    getattr(s, "instrument", ""), ""
                )
                s_horizon = str(getattr(s, "horizon", "") or "").upper()
                if (
                    s_group == this_group
                    and s_horizon == this_horizon
                    and _holds_slot(s)
                    and s.signal_id != state.signal_id
                ):
                    group_count += 1
            max_per_grp_cfg = corr_cfg.get("max_per_group", {})
            default_per_group = {
                "precious_metals": 2,
                "us_indices": 1,
                "energy": 1,
                "usd_pairs": 2,
            }.get(this_group, 1)
            if isinstance(max_per_grp_cfg, dict):
                max_in_group = max_per_grp_cfg.get(this_group, default_per_group)
            else:
                max_in_group = int(max_per_grp_cfg)
            if group_count >= max_in_group:
                log.info(
                    "[KORRELASJON] %s blokkert — %d/%d i %s/%s allerede aktiv (regime=%s).",
                    sig["id"],
                    group_count,
                    max_in_group,
                    this_group,
                    this_horizon,
                    gs.get("correlation_regime", "normal"),
                )
                self._remove_state(state)
                return

        # Total posisjonsgrense
        max_total = corr_cfg.get("max_total", 6)
        total_active = sum(1 for s in self._active_states if s is not state and _holds_slot(s))
        if total_active >= max_total:
            log.info(
                "[KORRELASJON] %s blokkert — %d/%d total posisjoner aktive (regime=%s).",
                sig["id"],
                total_active,
                max_total,
                gs.get("correlation_regime", "normal"),
            )
            self._remove_state(state)
            return

        # ── SL sanity-guard ───────────────────────────────────
        # Bot må aldri åpne en posisjon uten gyldig SL. MARKET-flowen
        # sender amend_sl_tp etter fill (exit.py:on_execution); hvis
        # stop_loss=0 fester cTrader ingen SL og posisjonen står ubeskyttet.
        # Adapteren (bot_adapter._adapt_one) dropper allerede sl=None,
        # men dette er defense-in-depth for direkte signal-injection
        # eller fremtidige adapter-endringer.
        sig_stop = sig.get("stop")
        if sig_stop is None or float(sig_stop) <= 0:
            log.warning(
                "[ENTRY-GUARD] %s — stop=%r mangler/<=0; nekter å åpne "
                "ubeskyttet posisjon. Fix generator/adapter-pipeline.",
                sig.get("id", "?"),
                sig_stop,
            )
            self._remove_state(state)
            return

        # ── Ordre-sending ─────────────────────────────────────
        trade_side = "SELL" if sig["direction"] == "sell" else "BUY"
        # `use_limit`/`hcfg` er bestemt over (før fill-vakten). SCALP→MARKET
        # (fart > entry-kvalitet); LIMIT fester SL synkront på serveren.
        price_digits = self._client.symbol_price_digits.get(state.symbol_id, 5)

        order_kwargs: dict[str, Any] = {
            "symbol_id": state.symbol_id,
            "trade_side": trade_side,
            "volume": volume_units,
            "label": f"SE-{sig['id']}",
            "comment": sig["id"],
        }
        if use_limit:
            tf_map = {"5min": 5, "15min": 15, "1H": 60, "D1": 1440}
            tf_min = tf_map.get(hcfg.get("confirmation_tf", "5min"), 5)
            max_c = hcfg.get("confirmation_max_candles", 6)
            import time as _time

            expiration_ms = int(_time.time() * 1000) + (max_c * tf_min * 60 * 1000)
            limit_price = round(sig["alert_level"], price_digits)
            order_kwargs.update(
                {
                    "order_type": "LIMIT",
                    "limit_price": limit_price,
                    "stop_loss": round(sig["stop"], price_digits),
                    "expiration_ms": expiration_ms,
                }
            )
            if sig.get("t1") and sig["t1"] > 0:
                order_kwargs["take_profit"] = round(sig["t1"], price_digits)
            log.info(
                "[LIMIT] %s — limit order @ %s SL=%s expiry=%d×%dmin",
                sig["id"],
                limit_price,
                order_kwargs["stop_loss"],
                max_c,
                tf_min,
            )
        else:
            order_kwargs["order_type"] = "MARKET"
            # SL/TP festes atomisk på ordre-requesten slik at posisjonen
            # er beskyttet fra fill-tidspunkt selv om boten kobles fra.
            # cTrader avviser absolutt SL/TP på MARKET (INVALID_REQUEST);
            # vi sender relative offset som heltall i 1/100000 av price
            # unit (cTrader-konstant uansett price_digits) i stedet.
            # Server beregner absolutt SL/TP fra faktisk fill og fester
            # atomisk. Etterfølgende `amend_sl_tp` i exit.on_execution
            # er idempotent backup som holder trail/BE/giveback-flyt
            # uendret.
            #
            # SL/T1 fra signalet kan ha mer presisjon enn symbolets
            # tick (eks. USDJPY SL=157.29406 mens tick=0.001). Avrund
            # først til price_digits så distansen blir tick-multiplum
            # — ellers avviser cTrader med "Relative stop loss has
            # invalid precision".
            sl_rounded = round(float(sig["stop"]), price_digits)
            entry_rounded = round(entry_price, price_digits)
            sl_dist = abs(sl_rounded - entry_rounded)
            order_kwargs["relative_stop_loss"] = max(1, round(sl_dist * 100000))
            if sig.get("t1") and sig["t1"] > 0:
                t1_rounded = round(float(sig["t1"]), price_digits)
                tp_dist = abs(t1_rounded - entry_rounded)
                order_kwargs["relative_take_profit"] = max(1, round(tp_dist * 100000))
            # MAKRO har trail-active fra entry (ingen T1-pause). Aktiver
            # server-side trailing direkte — cTrader ratchet'er SL videre
            # på server selv om bot/PC slås av. SCALP/SWING er pre-T1
            # statisk; server-trail engasjeres via amend i ExitEngine når
            # bot setter `trail_active=True` etter T1-hit.
            if sig.get("horizon", "SWING").upper() == "MAKRO":
                order_kwargs["trailing_stop_loss"] = True

        state.entry_price = entry_price
        # Ferske nivåer fra signalet (staten tok dem ved ALERT; uten
        # hysterese kan generator ha flyttet dem siden).
        state.stop_price = float(sig["stop"])
        state.t1_price = float(sig.get("t1") or 0.0)
        state.atr_d1 = float(sig.get("atr") or state.atr_d1 or 0.0)
        state.full_volume = volume_units
        state.instrument = instr_name or sig.get("id", "")
        state.lots_used = desired_lots
        state.risk_pct_used = risk_pct
        state.horizon = sig.get("horizon", "SWING")
        # Signal-server schema 2.x bruker feltet "grade" (A+/A/B/C).
        # Historisk navn fra scalp_edge-bot var "character"; det er aldri
        # sendt fra bedrock signal_server. Default "B" beholdes som
        # konservativ fallback hvis et eldre format en gang skulle dukke
        # opp (lavere risk-tier enn "A" via sizing.get_risk_pct).
        state.grade = sig.get("grade", "B")
        state.score = sig.get("score")
        state.max_score = sig.get("max_score")
        state.horizon_config = sig.get("horizon_config", {})
        state.correlation_group = sig.get("correlation_group")
        if use_limit:
            state.order_id = -1  # placeholder — settes fra execution event
        # Phase settes til IN_TRADE kun etter bekreftelse i on_execution

        log.info(
            "[ORDRE] %s | %s %d enheter @ %.5f | SL=%.5f | T1=%.5f | Risk=%.2f (%s%%)",
            sig["id"],
            sig["direction"].upper(),
            volume_units,
            entry_price,
            sig["stop"],
            sig.get("t1") or 0.0,
            risk_amount,
            risk_pct,
        )

        if self._client.send_new_order(**order_kwargs) is None:
            # Klienten gir None når kontoen ikke er innlogget. Ingen ordre
            # er ute, så plassen skal ikke stå reservert; ligger kursen
            # fortsatt i sonen, åpner neste candle et nytt vindu.
            log.warning(
                "[ORDRE] %s — ble IKKE sendt til megler. Fjerner state og frigjør plassen.",
                sig["id"],
            )
            self._remove_state(state)

    # ─────────────────────────────────────────────────────────
    # Helpers: remove_state + trade-logging
    # ─────────────────────────────────────────────────────────

    def _remove_state(self, state: TradeState) -> None:
        """Fjern state fra active_states hvis den finnes. Trygt å kalle flere ganger."""
        state.order_sent = False
        state.order_sent_at = None
        try:
            self._active_states.remove(state)
        except ValueError:
            pass

    def _passes_fill_guard(
        self, sig: dict[str, Any], entry_price: float, risk_per_unit: float
    ) -> bool:
        """Geometri-vakt på faktisk fill-pris (se EntryGuardConfig).

        - SL-avstand innenfor [min_frac, max_frac] × planlagt avstand
          (|alert_level − stop|).
        - R:R fra fill ≥ horisontens gulv når t1 > 0.
        Returnerer False (og logger) hvis traden skal avvises.
        """
        cfg = self._config.entry_guard
        horizon = (sig.get("horizon") or "SWING").upper()
        alert = float(sig.get("alert_level") or 0.0)
        stop = float(sig.get("stop") or 0.0)
        planned = abs(alert - stop) if alert > 0 and stop > 0 else 0.0
        if planned > 0:
            frac = risk_per_unit / planned
            if frac < cfg.min_sl_distance_frac:
                log.warning(
                    "[FILL-GUARD] %s [%s] blokkert — SL-avstand %.5f er %.0f%% av planlagt "
                    "%.5f (< %.0f%%). Fill %.5f for nær SL %.5f.",
                    sig.get("id"),
                    horizon,
                    risk_per_unit,
                    frac * 100,
                    planned,
                    cfg.min_sl_distance_frac * 100,
                    entry_price,
                    stop,
                )
                return False
            if frac > cfg.max_sl_distance_frac:
                log.warning(
                    "[FILL-GUARD] %s [%s] blokkert — SL-avstand %.5f er %.0f%% av planlagt "
                    "%.5f (> %.0f%%). Pris %.5f har løpt fra nivået %.5f.",
                    sig.get("id"),
                    horizon,
                    risk_per_unit,
                    frac * 100,
                    planned,
                    cfg.max_sl_distance_frac * 100,
                    entry_price,
                    alert,
                )
                return False
        t1 = float(sig.get("t1") or 0.0)
        if cfg.check_rr_at_fill and t1 > 0:
            reward = abs(t1 - entry_price)
            rr_fill = reward / risk_per_unit if risk_per_unit > 0 else 0.0
            min_rr = self._horizon_min_rr(horizon)
            if rr_fill < min_rr:
                log.warning(
                    "[FILL-GUARD] %s [%s] blokkert — R:R ved fill %.2f < %.2f "
                    "(fill %.5f, SL %.5f, T1 %.5f).",
                    sig.get("id"),
                    horizon,
                    rr_fill,
                    min_rr,
                    entry_price,
                    stop,
                    t1,
                )
                return False
        return True

    def _log_trade_opened(self, state: TradeState) -> None:
        """Skriv en åpnet trade til `~/bedrock/data/bot/signal_log.json`.

        Portert fra `trading_bot.py:_log_trade_opened` (1805-1835), men
        UTEN `_git_push_log`-kall — Bedrock gjør ikke git-operasjoner
        i hot-path. Atomisk via tempfile + os.replace.

        Kalles fra session 45 (ExitEngine.on_execution ved ORDER_FILLED).
        Inkludert her allerede for at modulen skal eie trade-log-IO.
        """
        try:
            if self._trade_log_path.exists():
                data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
            else:
                data = {"entries": []}
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M timezone.utc")
            entry = {
                "timestamp": now,
                "closed_at": None,
                "result": None,
                "exit_reason": None,
                "signal": {
                    "id": state.signal_id,
                    "instrument": getattr(state, "instrument", state.signal_id),
                    "direction": state.direction.upper(),
                    "entry": round(state.entry_price, 5),
                    "stop": round(state.stop_price, 5),
                    "t1": round(state.t1_price, 5) if state.t1_price else None,
                    "position_id": state.position_id,
                    "lots": volume_to_lots(
                        state.full_volume,
                        self._client.symbol_info.get(state.symbol_id),
                    ),
                    # Eksakt volum og trail-avstand: etter en omstart er dette
                    # det eneste som viser at noe er solgt, og hvor langt unna
                    # resten skal trailes (`ExitEngine.on_reconcile`).
                    "volume": state.full_volume,
                    "trail_atr_mult": signal_trail_mult(state.horizon_config, state.instrument),
                    "risk_pct": getattr(state, "risk_pct_used", None),
                    "horizon": getattr(state, "horizon", "SCALP"),
                    "grade": getattr(state, "grade", None),
                    "score": getattr(state, "score", None),
                    "max_score": getattr(state, "max_score", None),
                    # ATR(D1) fra setup — trengs ved reconcile (weekend-SL)
                    "atr": round(state.atr_d1, 6) if state.atr_d1 else None,
                },
            }
            data["entries"] = [entry, *data.get("entries", [])]
            # Samme pyright-smaltype-issue som i bot/exit.py.
            data["last_updated"] = now  # pyright: ignore[reportArgumentType]
            self._trade_log_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix="tradelog_", suffix=".json", dir=self._trade_log_path.parent
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self._trade_log_path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            log.info("[TRADE-LOG] %s åpnet", state.signal_id)
        except Exception as exc:
            log.warning("[TRADE-LOG] Åpning feilet: %s", exc)


def _group_key(instrument: str, _config: ReloadableConfig) -> str:
    """Oppslag via bot.instruments.get_group_name — her fordi vi vil
    unngå sirkulær import ved test av confirm-logikk isolert."""
    from bedrock.bot.instruments import get_group_name

    return get_group_name(instrument)
