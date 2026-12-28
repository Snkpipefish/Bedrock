"""Exit-lag: P0-P5 posisjons-styring + cTrader execution/reconcile/order-error.

Portert fra `~/scalp_edge/trading_bot.py` session 45 per migrasjons-
plan (`docs/migration/bot_refactor.md § 3.4 + 8 punkt 5`).

Ansvaret:
- `manage_open_positions(symbol_id, candle)` — kalles fra EntryEngine
  ved hver lukket 15m-candle. Itererer IN_TRADE-states for symbolet og
  kjører P0-P5 exit-prioritet.
- cTrader-event-handlere som wires til `CtraderClient.callbacks`:
  - `on_execution(event)`: fill/partial-fill → flipp state til IN_TRADE
    + amend SL/TP for MARKET. Close-details → faktisk PnL fra cTrader.
  - `on_reconcile(res)`: ved oppstart tar over åpne SE-posisjoner og
    oppretter TradeState med `reconciled=True`.
  - `on_order_error(event)`: POSITION_NOT_FOUND → detekter TP vs SL;
    andre errors → rydd stuck states.
- Trade-close-logging til `~/bedrock/data/bot/signal_log.json`, og
  akkumulering av daily_loss i SafetyMonitor ved negative PnL.

Ikke-ansvar:
- Candle-handling / indikatorer — bor i EntryEngine. ExitEngine leser
  dem via `entry.get_*`-helpers.
- Signal-evaluering / confirmation — EntryEngine.

Wire-up (session 46 `bot/__main__.py`):
    exit_engine = ExitEngine(
        client=client, safety=safety, config=config,
        active_states=active_states, entry=entry,
    )
    entry.set_manage_open_positions(exit_engine.manage_open_positions)
    client.callbacks.on_spot = entry.on_spot, og så exit_engine.check_stops
    client.callbacks.on_execution = exit_engine.on_execution
    client.callbacks.on_reconcile = exit_engine.on_reconcile
    client.callbacks.on_order_error = exit_engine.on_order_error

Exit-prioritet (P0 → P5). Reglene dømmer etter candlens close. Med
`candles.close: low` gjelder kursen nå når candlen kan være eldre enn stoppen
(`_effective_close`):
  P0  Software-SL: close er forbi stop_price → STENG. Med `candles.close: bid`:
       en kurs i candlen har vært på stoppen (`check_stops`) → STENG
  P1  Geo-spike (kun uten SL): move_against > geo_mult × ATR → STENG
  P2  Kill-switch: state.kill_switch satt → STENG
  P2.5 Weekend: fredag ≥20 CET → SCALP-lukk + SWING SL-stram
       (MAKRO unntatt — skal tåle helge-volatilitet)
  P3  T1 nådd → partial-close (t1_close_pct) + break-even + trail-aktiv
       (kun SCALP/SWING — MAKRO har ingen fast T1). NB: MARKET-ordren
       bærer full TP=t1 server-side (entry.py relative_take_profit), så
       cTrader lukker normalt 100 % ved T1 før denne grenen ser candle-
       close ≥ T1. P3 er fallback (TP avvist/fjernet, reconcile uten TP).
  P3.5 Trailing-stop → close brøt trail_level → STENG
       (post-T1, kun SCALP/SWING — MAKRO trailes server-side av cTrader
        på original SL-distanse, satt ved entry; 1H-ATR-trail er for
        trang for 30-90-dagers hold)
  P3.6 Give-back (pre-T1): peak ≥ gb_peak og progress ≤ gb_exit → STENG
       (kun SCALP/SWING — krever fast T1-mål)
  P4  EMA9-kryss (post-T1): close brøt EMA9 → STENG (hvis gp.ema9_exit)
       (kun SCALP — SWING/MAKRO ignorerer 15m EMA-kryss)
  P5a Timeout (candles_since_entry ≥ expiry): progress-basert sortering
       (kun SCALP — SWING/MAKRO holdes uten tids-tak)
  P5b Hard close (candles_since_entry ≥ 2×expiry) → STENG
       (kun SCALP — SWING/MAKRO unntatt)
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, NamedTuple
from zoneinfo import ZoneInfo

from bedrock.bot.config import CandlesConfig, ReloadableConfig
from bedrock.bot.ctrader_client import CtraderClient
from bedrock.bot.instruments import get_group_name, signal_trail_mult
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.sizing import volume_to_lots
from bedrock.bot.state import Candle, TradePhase, TradeState

if TYPE_CHECKING:
    from bedrock.bot.entry import EntryEngine

log = logging.getLogger("bedrock.bot.exit")

CET = ZoneInfo("Europe/Oslo")

DEFAULT_TRADE_LOG_PATH = Path.home() / "bedrock" / "data" / "bot" / "signal_log.json"

# PnL-kategorisering — portert fra trading_bot.py:1887-1894
_USD_BASE: frozenset[str] = frozenset({"USDJPY", "USDCHF", "USDCAD", "USDNOK"})

# Pip-størrelse pr digit fra cTrader symbol-metadata
_PIP_MAP: dict[int, float] = {5: 0.0001, 3: 0.01, 2: 0.01, 1: 0.1, 0: 1}


_POSITION_STATUS_CLOSED = 2  # ProtoOAPositionStatus.POSITION_STATUS_CLOSED


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _as_float(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


# cTrader begrenser deal-oppslag til én uke per forespørsel; 6 dager gir
# margin (samme valg som scripts/backfill_lost_close_pnl.py).
_DEAL_LOOKUP_WINDOW = timedelta(days=6)
# Loggens åpningstid har minutt-oppløsning og skrives etter fill.
_DEAL_LOOKUP_OPEN_MARGIN = timedelta(hours=1)
_LOG_TS_FORMAT = "%Y-%m-%d %H:%M timezone.utc"


def _parse_log_ts(raw: Any) -> datetime | None:
    """Parse signal_log-tidsstempel ("YYYY-MM-DD HH:MM timezone.utc")."""
    if not isinstance(raw, str) or len(raw) < 16:
        return None
    try:
        return datetime.strptime(raw[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _close_deal_amounts(deal: Any) -> tuple[float, float, float]:
    """(gross, swap, commission) i kontovaluta fra en closing-deal."""
    cpd = deal.closePositionDetail
    digits = (
        _as_int(getattr(cpd, "moneyDigits", 0)) or _as_int(getattr(deal, "moneyDigits", 0)) or 2
    )
    div = 10**digits
    return (
        _as_int(getattr(cpd, "grossProfit", 0)) / div,
        _as_int(getattr(cpd, "swap", 0)) / div,
        _as_int(getattr(cpd, "commission", 0)) / div,
    )


def _position_closed(event: Any) -> bool | None:
    """True/False fra position.positionStatus; None hvis eventet mangler
    position-felt (da må kaller falle tilbake på volum-sjekk)."""
    if not event.HasField("position"):
        return None
    status = getattr(event.position, "positionStatus", None)
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    return status == _POSITION_STATUS_CLOSED


class ExitEngine:
    """Posisjons-styring + cTrader-event-handlere.

    Én instans per bot-prosess. Ikke thread-safe for samtidige writes;
    Twisted-reactor-tråden eier state-mutasjoner.
    """

    def __init__(
        self,
        *,
        client: CtraderClient,
        safety: SafetyMonitor,
        config: ReloadableConfig,
        active_states: list[TradeState],
        entry: EntryEngine,
        trade_log_path: Path | None = None,
        candles: CandlesConfig | None = None,
    ) -> None:
        self._client = client
        self._safety = safety
        self._config = config
        self._active_states = active_states
        self._entry = entry
        self._candle_rules = candles or CandlesConfig()
        self._right_close = self._candle_rules.close == "bid"
        self._shadow_failed = False
        self._trade_log_path = trade_log_path or DEFAULT_TRADE_LOG_PATH
        self._lock = Lock()
        # Foreldreløse logg-linjer (`_book_orphan_log_entries`): posisjoner
        # som er ferdigbehandlet i denne prosessen, mislykkede deal-oppslag
        # per posisjon, og oppslaget som venter på svar akkurat nå
        # (kvittering, oppslag, sendt) — None når ingenting venter.
        self._orphan_done: set[int] = set()
        self._orphan_failures: dict[int, int] = {}
        self._orphan_pending: tuple[object, _OrphanLookup, datetime] | None = None
        # Posisjon → lukkingen, når boten så den, men lot linja stå åpen for å
        # få meglerens beløp (`_leave_result_to_broker`).
        self._left_open: dict[int, _LeftOpen] = {}
        # Posisjon → når boten ba megler lukke hele (`_close_is_underway`).
        self._close_sent: dict[int, datetime] = {}
        # Sendte ordre der den ventende staten er fjernet uten at vi vet om
        # ordren ble fylt (signal-id → staten). Dukker posisjonen opp, tas
        # den over med ordrens egne verdier. Siste ordre per signal-id
        # gjelder; ryddes ved fill og ved overtakelse.
        self._orders_without_state: dict[str, TradeState] = {}
        # [RECONCILE-AVVIK] er logget for (posisjon, felt, megler-verdi).
        self._divergence_logged: set[tuple[int, str, float]] = set()

    # ─────────────────────────────────────────────────────────
    # P0-P5: manage_open_positions (kalles fra EntryEngine pr candle)
    # ─────────────────────────────────────────────────────────

    def manage_open_positions(self, symbol_id: int, candle: Candle) -> None:
        """Iterer IN_TRADE-states for symbolet og kjør P0-P5 exit-prioritet.

        Portert fra `trading_bot.py:_manage_open_positions` (2304-2510), og
        endret siden. Indikatorer leses fra `self._entry`, og
        `CtraderClient.send_new_order`/`amend_sl_tp`/`close_position` brukes
        som transport.
        """
        remove: list[TradeState] = []
        states_for_sid = [
            s
            for s in self._active_states
            if s.phase == TradePhase.IN_TRADE and s.symbol_id == symbol_id
        ]
        for state in states_for_sid:
            if state.position_id is None:
                continue

            state.candles_since_entry += 1
            close = (
                candle.close if self._right_close else self._effective_close(state, candle.close)
            )
            horizon = (state.horizon or "SCALP").upper()
            is_makro = horizon == "MAKRO"
            # SWING+MAKRO holdes uten tids-tak og uten kortsiktig EMA9-exit;
            # kun trail/SL/T1/give-back/geo/kill styrer utgang.
            is_long_horizon = horizon in ("SWING", "MAKRO")
            # SWING/MAKRO bruker 1H ATR/EMA; SCALP bruker 15m
            if horizon in ("SWING", "MAKRO"):
                atr = self._entry.get_atr14_h1(symbol_id) or self._entry.get_atr14(symbol_id)
                ema_c = self._entry.get_ema9_h1(symbol_id, 0) or self._entry.get_ema9(symbol_id, 0)
            else:
                atr = self._entry.get_atr14(symbol_id)
                ema_c = self._entry.get_ema9(symbol_id, 0)
            is_sell = state.direction == "sell"
            rules = (self._entry.signal_data or {}).get("rules", {})
            hcfg = state.horizon_config or {}
            geo_mult = hcfg.get(
                "exit_geo_spike_atr_mult",
                rules.get("geo_spike_atr_multiplier", 2.0),
            )

            # ── P0: Software-SL-breach-vakt ──────────────────
            # Sikkerhetsnett hvis server-side SL mangler eller amend ble
            # avvist (TRADING_BAD_STOPS, INVALID_REQUEST). Bot stenger
            # selv hvis pris allerede har gått forbi state.stop_price. Uten
            # stopp (tatt over uten stopp hos megler og i loggen) gjelder P1.
            stop = _bot_stop(state) if self._right_close else state.stop_price
            if (
                state.stop_touched
                if self._right_close
                else _has_reached(state.direction, close, stop)
            ):
                log.warning(
                    "[SL-BREACH] %s — kursen har vært på stoppen %.5f, close %.5f (%s). "
                    "STENGER software-side.",
                    state.signal_id,
                    stop,
                    close,
                    "sell" if is_sell else "buy",
                )
                if self._close_all(state, close, "SL-BREACH"):
                    remove.append(state)
                continue
            if state.stop_touched:
                log.info(
                    "[STOPP-SKYGGE] %s — kursen har vært på stoppen %.5f, men posisjonen er "
                    "fortsatt åpen (%s). Med riktig close ville boten stengt den nå.",
                    state.signal_id,
                    _bot_stop(state),
                    "sell" if is_sell else "buy",
                )
                state.stop_touched = False

            # ── P1: Geo-spike ────────────────────────────────
            # Katastrofe-vern for posisjoner uten SL (stop_price=0). Med SL
            # er det P0 som lukker. Terskelen er i INTRADAG-ATR (15m/1H)
            # mens setup-SL er satt i dags-ATR — 2×1H-ATR ≈ 0.4×dATR, så med
            # SL fyrte vakten FØR planlagt SL og forhåndsstoppet geometrien
            # med tap hver gang (session 2026-06-12, live-data: 44
            # GEO-SPIKE-exits, 0% win, -94.7R sum).
            if atr and not state.stop_price:
                move_against = close - state.entry_price if is_sell else state.entry_price - close
                geo_threshold = geo_mult * atr
                if move_against > geo_threshold:
                    log.warning(
                        "[GEO-SPIKE] %s — %.5f > terskel %.5f (%.2f×ATR, uten SL). STENGER.",
                        state.signal_id,
                        move_against,
                        geo_threshold,
                        geo_mult,
                    )
                    if self._close_all(state, close, "GEO-SPIKE"):
                        remove.append(state)
                    continue

            # ── P2: Kill-switch ──────────────────────────────
            if state.kill_switch:
                log.warning("[KILL] %s — stenger.", state.signal_id)
                if self._close_all(state, close, "KILL"):
                    remove.append(state)
                continue

            # ── P2.5: Weekend-gate ───────────────────────────
            weekend = self._weekend_action()
            if weekend["close_scalp"] and horizon == "SCALP":
                log.info("[WEEKEND] %s SCALP — stenger før helg.", state.signal_id)
                if self._close_all(state, close, "WEEKEND-CLOSE"):
                    remove.append(state)
                continue
            # MAKRO ekskludert: skal tåle volatilitet over flere helger;
            # stoppen hos megler håndterer ekte krise-gap mandag morgen.
            # SWING-SL er 1×ATR(D1) fra generator; weekend-stramming må
            # måles i samme enhet. 1.5×ATR(1H) ≈ 0.3×ATR(D1) ga scalp-stops
            # på SWING hver fredag kveld (2026-09-04: EURUSD strammet 6×
            # på én time). Uten kjent D1-ATR (eldre reconcile) hoppes over.
            weekend_atr = state.atr_d1 if state.atr_d1 > 0 else None
            if weekend["tighten_sl"] and horizon == "SWING" and weekend_atr is not None:
                tighter_sl = self._compute_weekend_sl(state, close, weekend_atr)
                if tighter_sl is not None:
                    old_sl = _bot_stop(state)
                    tighter_sl = self._round_price(state.symbol_id, tighter_sl)
                    # Før T1 må TP følge med: megleren fjerner take-profit
                    # når amenden bare har SL (se `_tp_for_sl_amend`).
                    keep_tp = self._tp_for_sl_amend(state, close)
                    sent = self._client.amend_sl_tp(
                        position_id=state.position_id,
                        stop_loss=tighter_sl,
                        take_profit=keep_tp,
                        # Resten etter T1 går med trailing. Uten feltet slår
                        # megleren den av.
                        trailing_stop_loss=True if state.trail_active else None,
                    )
                    if sent is None:
                        # Kallet gikk ikke ut (kontoen ikke innlogget). Da
                        # står `stop_price` også: helge-stoppen skal stå hos
                        # megler gjennom helgen, og neste candle prøver igjen
                        # bare så lenge boten vet at den ikke er flyttet.
                        log.warning(
                            "[WEEKEND] %s helge-stopp %.5f ble IKKE sendt til megler. "
                            "Stoppen er fortsatt %.5f; prøver igjen ved neste candle.",
                            state.signal_id,
                            tighter_sl,
                            old_sl,
                        )
                    else:
                        state.stop_price = tighter_sl
                        state.stop_confirmed = False
                        log.info(
                            "[WEEKEND] %s SL strammet: %.5f → %.5f (%.1f×ATR(D1)=%.5f), %s",
                            state.signal_id,
                            old_sl,
                            tighter_sl,
                            self._config.weekend.sl_atr_mult,
                            weekend_atr,
                            f"sendt med TP={keep_tp:.5f}"
                            if keep_tp is not None
                            else "sendt uten TP",
                        )

            gp = self._config.group_params.get(get_group_name(state.instrument or ""))
            if gp is None:
                gp = self._config.group_params["fx"]
            progress = self._compute_progress(state, close)
            state.peak_progress = max(state.peak_progress, progress)

            log.debug(
                "[EXIT-EVAL] %s progress=%.2f peak=%.2f trail=%s candles=%d",
                state.signal_id,
                progress,
                state.peak_progress,
                state.trail_level,
                state.candles_since_entry,
            )

            # ── P3: T1 nådd (partial close + BE + trail-aktiv) ──
            # MAKRO har ingen fast T1 (tp=None fra setup-generator) — hopp
            # over partial-close, BE-flytting og trail-aktivering. Trailing
            # er aktivert fra entry og håndteres i P3.5 nedenfor.
            if not is_makro and not state.t1_price_reached:
                t1_reached = close <= state.t1_price if is_sell else close >= state.t1_price
                if t1_reached:
                    t1_close_pct = hcfg.get("exit_t1_close_pct", 0.50)
                    close_vol, remaining = self._calc_close_volume(state, t1_close_pct)
                    forced_full = remaining == 0
                    pnl_vol = close_vol
                    sent = self._client.close_position(
                        position_id=state.position_id, volume=close_vol
                    )
                    if sent is None:
                        # Ikke sendt = ikke solgt. Uten dette ville boten regnet
                        # T1 som tatt og aldri solgt halvparten.
                        log.warning(
                            "[T1] %s — T1 nådd, men delsalget ble IKKE sendt til megler. "
                            "Prøver igjen ved neste candle.",
                            state.signal_id,
                        )
                        continue
                    state.remaining_volume = remaining
                    # En SCALP kan være trailet før T1, med stopp og mål
                    # bekreftet. Nå skal målet bort.
                    state.stop_confirmed = False
                    self._set_break_even(state, symbol_id)
                    state.t1_price_reached = True
                    state.t1_hit = True
                    state.trail_active = True
                    trail_mult = self._resolve_trail_mult(state, hcfg, rules, gp)
                    self._update_trail(state, close, symbol_id, trail_mult)
                    log.info(
                        "[T1] %s — T1 nådd. Stengte %d enheter (%s). Trail aktivert.",
                        state.signal_id,
                        close_vol,
                        "hele" if forced_full else "50%",
                    )
                    if forced_full:
                        self._close_sent[state.position_id] = datetime.now(timezone.utc)
                        state.remaining_volume = pnl_vol
                        self._log_trade_closed(state, "T1", state.t1_price)
                        state.remaining_volume = 0
                        remove.append(state)
                    else:
                        self._mark_t1_sale(state)
                        # Megleren kan ha avvist stoppen og trailingen over
                        # fordi salget var underveis. Spør den om litt.
                        self._client.send_reconcile_in(self._config.t1_check.delay_sec)
                    continue

            # ── P3.5: Trailing stop (post-T1, kun SCALP/SWING) ──────────
            # MAKRO trailes server-side av cTrader på original SL-distanse
            # (1.5×ATR(D1), aktivert via trailing_stop_loss=True ved entry
            # — se entry.py). Bot-side trail bruker ATR(1H) og er for trang
            # for en 30-90-dagers horisont: live-data 2026-05/06 viste
            # median holdetid 1.2t og 10 % winrate fordi den brede
            # generator-SL-en ble amendet bort umiddelbart etter entry.
            if state.trail_active and not is_makro:
                trail_mult = self._resolve_trail_mult(state, hcfg, rules, gp)
                self._update_trail(state, close, symbol_id, trail_mult)
                if state.trail_level is not None:
                    trail_hit = (
                        close < state.trail_level if not is_sell else close > state.trail_level
                    )
                    if trail_hit:
                        log.info(
                            "[TRAIL STOP] %s — close %.5f brøt trail %.5f. Stenger.",
                            state.signal_id,
                            close,
                            state.trail_level,
                        )
                        if self._close_all(state, close, "TRAIL"):
                            remove.append(state)
                        continue

            # ── P3.6: Give-back beskyttelse (pre-T1) ──────────
            # MAKRO har ingen T1-mål — give-back måles relativt til T1 og
            # er meningsløst her. Trail i P3.5 ivaretar exit.
            if not is_makro and not state.t1_price_reached:
                gb_peak = rules.get("giveback_peak_threshold", gp.gb_peak)
                gb_exit = rules.get("giveback_exit_threshold", gp.gb_exit)
                if state.peak_progress >= gb_peak and progress <= gb_exit:
                    log.info(
                        "[GIVE-BACK] %s — peak=%.0f%% nå=%.0f%%. Stenger.",
                        state.signal_id,
                        state.peak_progress * 100,
                        progress * 100,
                    )
                    if self._close_all(state, close, "GIVE-BACK"):
                        remove.append(state)
                    continue

            # ── P4: EMA9-kryss (post-T1) ──────────────────────
            # Kun SCALP bruker kortsiktig EMA9-exit. SWING/MAKRO holder
            # uavhengig av 15m EMA9 — trail er eneste exit-mekanikk
            # utover P1/P2/P3/P3.6.
            ema9_exit_enabled = gp.ema9_exit
            if hcfg.get("exit_ema_tf") == "D1":
                ema9_exit_enabled = False  # D1-EMA ikke implementert
            reconcile_grace = 3 if state.reconciled else 0
            if (
                not is_long_horizon
                and state.t1_price_reached
                and ema_c
                and ema9_exit_enabled
                and state.candles_since_entry > reconcile_grace
            ):
                ema_crossed = close > ema_c if is_sell else close < ema_c
                if ema_crossed:
                    log.info("[EMA9 KRYSS] %s — stenger rest.", state.signal_id)
                    if self._close_all(state, close, "EMA9"):
                        remove.append(state)
                    continue

            # ── P5a: Timeout ──────────────────────────────────
            # SWING+MAKRO holdes til trail/SL/T1 utløses — ingen tids-exit.
            # Kun SCALP får 8-candle-timeout.
            exp = state.expiry_candles
            timeout_partial_pct = hcfg.get("exit_timeout_partial_pct", 0.50)
            if (
                not is_long_horizon
                and not state.t1_price_reached
                and state.candles_since_entry >= exp
            ):
                if progress > timeout_partial_pct:
                    base_trail = self._resolve_trail_mult(state, hcfg, rules, gp)
                    if not state.trail_active:
                        log.info(
                            "[TIMEOUT] %s — progress=%.0f%% > %.0f%%. Aktiverer trailing, "
                            "gir mer tid.",
                            state.signal_id,
                            progress * 100,
                            timeout_partial_pct * 100,
                        )
                    state.trail_active = True
                    self._update_trail(state, close, symbol_id, base_trail * (2 / 3))
                elif progress > 0.0:
                    log.info(
                        "[8-CANDLE] %s — progress=%.0f%% marginalt. Stenger.",
                        state.signal_id,
                        progress * 100,
                    )
                    if self._close_all(state, close, "8-CANDLE-MARGINAL"):
                        remove.append(state)
                    continue
                else:
                    log.info(
                        "[8-CANDLE] %s — progress=%.0f%% i tap. Stenger.",
                        state.signal_id,
                        progress * 100,
                    )
                    if self._close_all(state, close, "8-CANDLE-LOSS"):
                        remove.append(state)
                    continue

            # ── P5b: Hard close ───────────────────────────────
            # SWING+MAKRO unntatt fra hard close også. Kun SCALP.
            if not is_long_horizon and state.candles_since_entry >= exp * 2:
                log.info("[16-CANDLE] %s — hard close.", state.signal_id)
                if self._close_all(state, close, "16-CANDLE"):
                    remove.append(state)
                continue

        # Neste candle begynner nå. Egen løkke: runden over hopper ut med `continue`.
        for state in states_for_sid:
            state.candle_start_stop = _bot_stop(state)

        for s in remove:
            if s in self._active_states:
                self._active_states.remove(s)

    # ─────────────────────────────────────────────────────────
    # Helpers: weekend, progress, trail, BE, close-volume
    # ─────────────────────────────────────────────────────────

    def _round_price(self, symbol_id: int, value: float) -> float:
        """Rund pris til symbolets price_digits før ordre-amend.
        cTrader avviser INVALID_REQUEST hvis flere desimaler enn tillatt.
        """
        digits = self._client.symbol_price_digits.get(symbol_id, 5)
        return round(value, digits)

    def _tp_for_sl_amend(self, state: TradeState, close: float) -> float | None:
        """Take-profit som skal følge med når stoppen endres FØR T1.

        `CtraderClient.amend_sl_tp` setter bare feltene som er oppgitt, og
        megleren fjerner take-profit når feltet mangler. En amend med bare
        ny SL lot derfor posisjonen stå uten TP (GBPUSD SWING #17734498
        etter helge-stramming 4. og 11. des 2026: 52 timer til sammen, og
        TP kom tilbake bare fordi prosessen tilfeldig restartet).

        Returnerer gjeldende T1 rundet til symbolets desimaler (samme
        avrunding som fill-amenden i `on_execution`) så lenge T1 er kjent
        og ikke nådd. Ellers None, og feltet utelates som før:

        - Etter T1 skal resten gå med BE + trail uten TP, og uten kjent T1
          (MAKRO, reconcile uten TP) finnes det ingen TP å beholde.
        - `close` er kursen runden dømmer etter. Har den nådd T1 (samme
          sammenligning som P3), tar P3 T1 i samme runde. Helgestrammingen
          (P2.5) kjører før P3 og ser ennå ikke flagget.
        - Ligger TP på eller bak siste kurs (kjøp: bid, salg: ask), kan
          megleren ikke ha den. Enten avviser den hele amenden, og da blir
          heller ikke den nye stoppen satt, eller så lukker den hele
          posisjonen med en gang. Med `candles.close: low` kan et kjøp ha
          bid over T1 uten at candlen har «nådd» T1. En TP megleren
          faktisk har, er fylt før kursen kommer forbi den, så vakten tar
          ikke bort en TP som står hos megler. Uten kjent kurs sendes TP.

        Brukes ikke av `_set_break_even` — se kommentaren der.
        """
        t1 = _as_float(state.t1_price)
        if state.t1_price_reached or not (0 < t1 < float("inf")):
            return None
        is_sell = state.direction == "sell"
        if (close <= t1) if is_sell else (close >= t1):
            return None
        tp = self._round_price(state.symbol_id, t1)
        if is_sell:
            ask = _as_float(self._client.last_ask.get(state.symbol_id, 0))
            if ask > 0 and tp >= ask:
                return None
        else:
            bid = _as_float(self._client.last_bid.get(state.symbol_id, 0))
            if bid > 0 and tp <= bid:
                return None
        return tp

    def _weekend_action(self) -> dict[str, bool]:
        """Fredag-lukkevindu CET: 19-20 strammer SL, ≥20 lukker SCALP.

        Portert fra `trading_bot.py:_weekend_action` (1750-1760).
        """
        now = datetime.now(CET)
        if now.weekday() != 4:
            return {"close_scalp": False, "tighten_sl": False}
        if now.hour >= 20:
            return {"close_scalp": True, "tighten_sl": True}
        if now.hour >= 19:
            return {"close_scalp": False, "tighten_sl": True}
        return {"close_scalp": False, "tighten_sl": False}

    def _compute_weekend_sl(self, state: TradeState, close: float, atr: float) -> float | None:
        """Returnerer strammere weekend-SL (mult×ATR fra nåpris), eller None
        hvis ny SL ikke er strammere enn nåværende. `atr` skal være i
        samme enhet som posisjonens SL-geometri (ATR(D1) for SWING).
        Nåværende er stoppen megleren har: etter T1 er det trailen, som kan
        stå strammere enn `stop_price`.
        Portert fra `trading_bot.py:_compute_weekend_sl` (1762-1773)."""
        if not atr:
            return None
        mult = self._config.weekend.sl_atr_mult
        current = _bot_stop(state)
        if state.direction == "sell":
            new_sl = close + mult * atr
            return round(new_sl, 5) if new_sl < current else None
        new_sl = close - mult * atr
        return round(new_sl, 5) if new_sl > current else None

    def _compute_progress(self, state: TradeState, close: float) -> float:
        """Fremgang mot T1: 0.0=entry, 1.0=T1-nådd, negativ=mot SL.
        Portert fra `trading_bot.py:_compute_progress` (2604-2615)."""
        if not state.t1_price or state.t1_price == state.entry_price:
            return 0.0
        t1_dist = abs(state.t1_price - state.entry_price)
        if state.direction == "buy":
            return (close - state.entry_price) / t1_dist
        return (state.entry_price - close) / t1_dist

    def _update_trail(self, state: TradeState, close: float, symbol_id: int, mult: float) -> None:
        """Stram trail-nivået når det nye er bedre, og send stoppen til
        cTrader når megleren ikke alt har den (`_broker_has_stop`).
        Portert fra `trading_bot.py:_update_trail` (2617-2659)."""
        horizon = (state.horizon or "SCALP").upper()
        if horizon in ("SWING", "MAKRO"):
            atr = self._entry.get_atr14_h1(symbol_id) or 0.0
            # Time-ATR mangler de første minuttene etter innlogging. ATR på 15
            # minutter er omtrent halvparten, og et trail-nivå løsnes aldri
            # igjen. Har megleren stoppen, trailer den videre imens.
            if not atr and not state.stop_confirmed:
                atr = self._entry.get_atr14(symbol_id) or 0.0
                if atr:
                    log.warning(
                        "[TRAIL] %s — time-ATR mangler. Avstanden regnes av 15-minutters ATR og "
                        "blir omtrent halvparten av det signalet ber om.",
                        state.signal_id,
                    )
        else:
            atr = self._entry.get_atr14(symbol_id) or 0.0
        if not atr:
            return
        trail_dist = mult * atr
        pd = self._client.symbol_price_digits.get(symbol_id, 5)

        # Megleren holder den avstanden stoppen har til kursen når den kommer
        # fram, og for et salg er det ask. Regnet fra close fikk et salg som
        # hadde snudd, for kort avstand (OIL BRENT 9. nov 2026: 1,18 der
        # signalet ba om 1,43).
        price = self._exit_quote(state) or close
        if state.direction == "buy":
            new_trail = round(min(close, price) - trail_dist, pd)
            improved = state.trail_level is None or new_trail > state.trail_level
        else:
            new_trail = round(max(close, price) + trail_dist, pd)
            improved = state.trail_level is None or new_trail < state.trail_level
        if improved:
            state.trail_level = new_trail

        # M10: Advar hvis trail betydelig overskriver reconciled-SL
        if state.reconciled and state.reconciled_sl and atr and state.trail_level is not None:
            divergence = abs(state.trail_level - state.reconciled_sl)
            if divergence > atr and not getattr(state, "_m10_trail_logged", False):
                log.warning(
                    "[M10] %s — trail overskriver reconciled-SL %.5f → %.5f "
                    "(avvik %.5f > 1×ATR). Logger én gang per state.",
                    state.signal_id,
                    state.reconciled_sl,
                    state.trail_level,
                    divergence,
                )
                state._m10_trail_logged = True  # type: ignore[attr-defined]

        # state.position_id er Optional[int] under konstruksjon, men er
        # garantert satt før vi trail-er SL (kalles kun fra T1-/M10-logikk
        # som krever åpen posisjon).
        assert state.position_id is not None
        # Trail skal aldri gjøre SL LØSERE enn state.stop_price (som kan
        # være satt strammere av f.eks. weekend-tighten i P2.5 eller
        # break-even i P3). `_bot_stop` velger den tightere av de to.
        effective_sl = self._round_price(state.symbol_id, _bot_stop(state))
        if self._broker_has_stop(state, effective_sl):
            return
        # Hver trail-amend (re)aktiverer server-side trailing fra ny
        # SL-distanse. Når bot/PC går av etter dette, fortsetter cTrader
        # å ratchet'e SL videre uten bot-tilstedeværelse.
        # Trail FØR T1 (SCALP-timeout i P5a, og P3.5 på candlene etter)
        # må ha med TP, ellers fjerner megleren den. Etter T1 svarer
        # hjelperen None, og resten går uten TP som før.
        target = self._tp_for_sl_amend(state, close)
        sent = self._client.amend_sl_tp(
            position_id=state.position_id,
            stop_loss=effective_sl,
            take_profit=target,
            trailing_stop_loss=True,
        )
        if sent is not None and state.remaining_volume and _is_rest_after_t1(state):
            # Neste candle sender stoppen på nytt hvis megleren ikke har
            # bekreftet den. Med få kurser lukker en candle sent, og da kan
            # den neste komme før den faste avstemmingen.
            self._client.send_reconcile_in(self._config.t1_check.delay_sec)
        log.info(
            "[TRAIL] %s — stopp %.*f %s til megler med trailing, %s (avstand %.*f, ønsket %.*f).",
            state.signal_id,
            pd,
            effective_sl,
            "sendt" if sent is not None else "ble IKKE sendt",
            f"med TP={target:.5f}" if target is not None else "uten TP",
            pd,
            abs(price - effective_sl),
            pd,
            trail_dist,
        )

    def _broker_has_stop(self, state: TradeState, stop: float) -> bool:
        """Har megleren alt denne stoppen? Da skal den ikke sendes på nytt.

        Megleren trailer med avstanden stoppen hadde til kursen da den ble
        sendt. Sendes den samme stoppen igjen etter at kursen har trukket seg
        tilbake, måles avstanden på nytt. Den blir kortere for hver gang og
        aldri lengre, så resten stoppes ut før signalet ber om det. 9. nov 2026
        (OIL BRENT #17670201) hadde stoppen stått stille i 2,5 minutter. Den
        fulgte kursen igjen fra sekundet boten sendte den.
        """
        digits = _as_int(self._client.symbol_price_digits.get(state.symbol_id, 5))
        moved = abs(stop - (state.stop_price or 0.0))
        return state.stop_confirmed and moved <= _DIVERGENCE_STEPS * 10**-digits

    def _exit_quote(self, state: TradeState) -> float:
        """Kursen posisjonen lukkes på nå: ask for et salg, bid for et kjøp
        (0 = ukjent)."""
        quotes = self._client.last_ask if state.direction == "sell" else self._client.last_bid
        return _as_float(quotes.get(state.symbol_id, 0))

    def _price_has_passed(self, state: TradeState, stop: float) -> bool:
        """Har kursen nådd eller passert stoppen? Da kan megleren ikke ta imot
        den. Ukjent kurs regnes som nei."""
        return _has_reached(state.direction, self._exit_quote(state), stop)

    def check_stops(self, symbol_id: int) -> None:
        """Merk posisjonene der kursen er på stoppen. Kalles for hver kurs.

        Et kjøp lukkes på bid og et salg på ask, så det er den kursen som
        teller. Har megleren stoppen, lukker den selv. Er posisjonen åpen når
        candlen er ferdig, mangler megleren stoppen, og P0 lukker. Med
        `candles.close: low` logges det bare.

        En kurs som ikke har rørt seg siden innloggingen, kan være gammel og
        teller ikke.
        """
        if self._right_close:
            self._mark_touched_stops(symbol_id)
        elif self._candle_rules.shadow and not self._shadow_failed:
            try:
                self._mark_touched_stops(symbol_id)
            except Exception:
                self._shadow_failed = True
                log.exception(
                    "[STOPP-SKYGGE] feilet og er av til neste oppstart. Handelen går som før."
                )

    def _mark_touched_stops(self, symbol_id: int) -> None:
        if self._client.quote_age_sec(symbol_id) > self._config.t1_check.max_quote_age_sec:
            return
        for state in self._active_states:
            if state.symbol_id != symbol_id or state.phase != TradePhase.IN_TRADE:
                continue
            stop = _bot_stop(state)
            if self._broker_has_stop(state, stop):
                stop = state.stop_price  # botens tall kan være ett steg strammere
            if state.stop_touched or not self._price_has_passed(state, stop):
                continue
            state.stop_touched = True
            # Tidspunktet og kursene viser i ettertid om megleren lukket med en
            # gang, og om det bare var spreaden som var på stoppen.
            log.info(
                "[STOPP-KURS] %s — kursen er på stoppen %.5f (%s, bid %.5f, ask %.5f).",
                state.signal_id,
                stop,
                state.direction,
                _as_float(self._client.last_bid.get(symbol_id, 0)),
                _as_float(self._client.last_ask.get(symbol_id, 0)),
            )

    def _effective_close(self, state: TradeState, close: float) -> float:
        """Kursen runden dømmer etter med `candles.close: low`: candlens close,
        eller kursen nå når candlen kan være eldre enn stoppen.

        Candlene har close = low, og megleren trailer stoppen opp etter
        kursen. Er stoppen hevet siden candlen begynte, kan den stå over bunnen
        uten at kursen har vært på den. Et kjøp ble da solgt mens kursen lå
        godt over stoppen. Var candlen forbi stoppen som gjaldt da den begynte,
        har kursen vært på den, og da gjelder candlen. Det gjør den også når
        kursen nå er ukjent.
        """
        stop = state.stop_price
        if not _has_reached(state.direction, close, stop):
            return close
        if _has_reached(state.direction, close, state.candle_start_stop):
            return close
        price = self._exit_quote(state)
        if price <= 0:
            return close
        log.info(
            "[SL-VAKT] %s — candlen var innom %.5f, forbi stoppen %.5f, men det kan ha vært før "
            "stoppen ble strammet eller før boten tok over. Regner fra kursen nå, %.5f.",
            state.signal_id,
            close,
            stop,
            price,
        )
        return price

    def _set_break_even(self, state: TradeState, symbol_id: int) -> None:
        """Flytt SL til break-even + ATR-buffer (post-T1).
        Portert fra `trading_bot.py:_set_break_even` (2531-2584)."""
        rules = (self._entry.signal_data or {}).get("rules", {})
        gp = (
            self._config.group_params.get(get_group_name(state.instrument or ""))
            or self._config.group_params["fx"]
        )
        ratio = rules.get("be_buffer_atr_ratio", gp.be_atr)
        atr = self._entry.get_atr14(symbol_id) or 0.0
        spread = self._client.last_ask.get(symbol_id, 0) - self._client.last_bid.get(symbol_id, 0)
        buffer_ = spread + ratio * atr

        if state.direction == "sell":
            be_stop = state.entry_price + buffer_
        else:
            be_stop = state.entry_price - buffer_

        pd = self._client.symbol_price_digits.get(symbol_id, 5)
        pip_size = 10**-pd
        be_stop = round(be_stop, pd)

        bid = self._client.last_bid.get(symbol_id, 0)
        ask = self._client.last_ask.get(symbol_id, 0)
        if state.direction == "buy" and bid and be_stop >= bid:
            be_stop = round(bid - pip_size, pd)
        if state.direction == "sell" and ask and be_stop <= ask:
            be_stop = round(ask + pip_size, pd)

        # Flytt kun hvis bedre enn nåværende SL
        if state.direction == "sell" and state.stop_price and be_stop >= state.stop_price:
            return
        if state.direction == "buy" and state.stop_price and be_stop <= state.stop_price:
            return

        # M10: Advar hvis BE betydelig overskriver reconciled-SL
        if state.reconciled and state.reconciled_sl:
            atr_cmp = atr or 1.0
            divergence = abs(be_stop - state.reconciled_sl)
            if divergence > atr_cmp:
                log.warning(
                    "[M10] %s — BE overskriver reconciled-SL %.5f → %.5f "
                    "(avvik %.5f > 1×ATR). Verifiser manuelt satt broker-SL.",
                    state.signal_id,
                    state.reconciled_sl,
                    be_stop,
                    divergence,
                )

        # state.position_id satt før BE-flytting (krever åpen posisjon).
        assert state.position_id is not None
        be_stop = self._round_price(state.symbol_id, be_stop)
        # BE-move skjer ved T1-hit og markerer overgang til trail-fase
        # for SCALP/SWING. Aktiver server-side trailing slik at SL
        # ratchet'er videre fra BE selv om bot/PC slås av etterpå.
        # BE sendes med vilje UTEN take-profit: kursen står på T1 når
        # dette kalles, så TP=T1 på amenden ville fått megleren til å
        # lukke resten med en gang. At feltet utelates er det som fjerner
        # TP hos megler, slik at resten går med BE + trail.
        # Bruk IKKE `_tp_for_sl_amend` her: P3 kaller denne funksjonen
        # FØR `state.t1_price_reached` settes, så flagget sier fortsatt
        # «T1 ikke nådd». BE skal aldri ha TP, uansett hva hjelperen svarer.
        self._client.amend_sl_tp(
            position_id=state.position_id,
            stop_loss=be_stop,
            trailing_stop_loss=True,
        )
        state.stop_price = be_stop
        log.info(
            "[BE] %s — stop til %s (buffer=%.5f spread=%.5f atr=%.5f)",
            state.signal_id,
            be_stop,
            buffer_,
            spread,
            atr,
        )

    def _calc_close_volume(self, state: TradeState, fraction: float) -> tuple[int, int]:
        """Returnerer (close_volume, remaining). Hvis remaining < min_volume:
        steng hele. Portert fra `trading_bot.py:_calc_close_volume` (2586-2602)."""
        info = self._client.symbol_info.get(state.symbol_id, {})
        min_vol = info.get("min_volume", 1) or 1
        step = info.get("step_volume", min_vol) or min_vol

        desired = int(state.remaining_volume * fraction)
        desired = (desired // step) * step
        desired = max(desired, min_vol)

        remaining = state.remaining_volume - desired
        if remaining < min_vol:
            return (state.remaining_volume, 0)
        return (desired, remaining)

    def _resolve_trail_mult(
        self,
        state: TradeState,
        hcfg: dict[str, Any],
        rules: dict[str, Any],
        gp: Any,
    ) -> float:
        """horizon_config.exit_trail_atr_mult[group] overstyrer
        rules.trail_atr_multiplier som overstyrer gp.trail_atr."""
        mult = signal_trail_mult(hcfg, state.instrument or "")
        return mult if mult is not None else rules.get("trail_atr_multiplier", gp.trail_atr)

    def _close_all(self, state: TradeState, close_price: float, reason: str) -> bool:
        """Lukk hele resten av posisjonen og logg.

        Returnerer False når lukkingen ikke gikk ut (klienten gir None når
        kontoen ikke er innlogget). Posisjonen står da åpen hos megler:
        ingenting føres som lukket, kalleren beholder staten, og neste
        candle vurderer den på nytt.
        """
        if state.position_id is not None:
            sent = self._client.close_position(
                position_id=state.position_id, volume=state.remaining_volume
            )
            if sent is None:
                log.warning(
                    "[LUKKING] %s pos #%s — lukking (%s) ble IKKE sendt til megler. "
                    "Posisjonen styres videre; prøver igjen ved neste candle.",
                    state.signal_id,
                    state.position_id,
                    reason,
                )
                return False
            self._close_sent[state.position_id] = datetime.now(timezone.utc)
        self._log_trade_closed(state, reason, close_price)
        return True

    # ─────────────────────────────────────────────────────────
    # PnL-beregning (estimert, overskrives av cTrader-deal hvis mulig)
    # ─────────────────────────────────────────────────────────

    def _calc_pnl(self, state: TradeState, close_price: float) -> dict[str, Any]:
        """Estimert PnL i USD + pips. Portert fra
        `trading_bot.py:_calc_pnl` (1896-1959).

        Fallback til siste bid/ask hvis close_price=0."""
        if not state.entry_price:
            return {}
        if not close_price:
            close_price = self._client.last_bid.get(
                state.symbol_id, 0
            ) or self._client.last_ask.get(state.symbol_id, 0)
        if not close_price:
            return {}

        instr = state.instrument or ""
        direction_mult = 1 if state.direction == "buy" else -1
        price_diff = (close_price - state.entry_price) * direction_mult
        pd = self._client.symbol_price_digits.get(state.symbol_id, 5)
        pip_size = _PIP_MAP.get(pd, 0.01)
        pips = round(price_diff / pip_size, 1) if pip_size else 0

        vol = (state.remaining_volume or 0) / 100.0
        if instr in _USD_BASE:
            pnl_usd = round(price_diff * vol / close_price, 2) if close_price else 0.0
        else:
            pnl_usd = round(price_diff * vol, 2)

        # Trekk fra halv-spread (entry) — real commission legges til hvis registrert
        spread = getattr(state, "_entry_spread", 0) or 0
        if spread and vol:
            if instr in _USD_BASE:
                spread_cost = round(spread * vol / close_price, 4) if close_price else 0
            else:
                spread_cost = round(spread * vol, 4)
            pnl_usd = round(pnl_usd - spread_cost, 2)

        commission = getattr(state, "_real_commission", 0) or 0
        if commission:
            pnl_usd = round(pnl_usd + commission, 2)  # commission negativ

        return {
            "close_price": round(close_price, pd),
            "pips": pips,
            "pnl_usd": pnl_usd,
        }

    # ─────────────────────────────────────────────────────────
    # Trade-close-logging + reconcile-logging
    # ─────────────────────────────────────────────────────────

    def _log_trade_closed(
        self,
        state: TradeState,
        reason: str,
        close_price: float = 0.0,
        *,
        real_complete: bool = False,
    ) -> None:
        """Oppdater åpen entry for posisjonen med close-data + PnL.

        Portert fra `trading_bot.py:_log_trade_closed` (1961-2008), men
        UTEN `_git_push_log`-kall. Akkumulerer daily_loss via
        `SafetyMonitor.add_loss` ved negativ PnL.

        Entry matches på position_id først (signal-id kan ha flere åpne
        entries etter re-entry/zombie — signal-id-match alene tilordnet
        lukkingen til eldste entry). `real_complete=True` betyr at
        `state._real_pnl` dekker hele posisjonen (server-lukking);
        ellers er evt. real-del kun T1-partial og resten estimeres.

        Mangler boten beløpet for et tidligere salg, føres ingenting her
        (`_leave_result_to_broker`).
        """
        try:
            if not self._trade_log_path.exists():
                return
            data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
            target = self._find_open_log_entry(data, state)
            if self._leave_result_to_broker(
                target, state, reason, close_price, real_complete=real_complete
            ):
                return
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M timezone.utc")
            pnl = self._calc_pnl(state, close_price)
            real = getattr(state, "_real_pnl", None)
            account_ccy = (self._config.sizing.account_currency or "USD").upper()
            if pnl:
                # Estimatet fra _calc_pnl er i USD; ekte deal-tall fra
                # cTrader er i kontovaluta. Før estimatet i kontovaluta
                # så daglig tap og logg har én enhet (2026-09-05: bot-
                # initierte tap telte ~1/9 av server-tap i NOK-grensen).
                est_usd = pnl.get("pnl_usd", 0.0)
                rate = self._entry.usd_to_account_rate()
                if rate is None:
                    log.warning(
                        "[TRADE-LOG] %s — mangler USD→%s-kurs; estimert PnL føres i USD.",
                        state.signal_id,
                        account_ccy,
                    )
                    pnl["pnl_ccy"] = "USD"
                else:
                    pnl["pnl_est_usd"] = est_usd
                    pnl["pnl_usd"] = round(est_usd * rate, 2)
                    pnl["pnl_ccy"] = account_ccy
            if real is not None and pnl:
                pnl["pnl_ccy"] = account_ccy
                if real_complete or state.remaining_volume <= 0:
                    pnl["pnl_usd"] = real
                    pnl["pnl_real"] = True
                else:
                    pnl["pnl_real_partial"] = real
                    pnl["pnl_usd"] = round(real + pnl.get("pnl_usd", 0.0), 2)
            pnl_val = pnl.get("pnl_usd", 0) if pnl else 0
            result = _close_result(reason, pnl_val)
            # Daglig tap: det som legges til nå — patches mot ekte deal senere
            loss_added = abs(pnl["pnl_usd"]) if pnl and pnl.get("pnl_usd", 0) < 0 else 0.0
            if pnl:
                pnl["daily_loss_added"] = loss_added
            if target is not None:
                target["closed_at"] = now
                target["result"] = result
                target["exit_reason"] = reason
                if pnl:
                    target["pnl"] = pnl
            else:
                # En åpen linje for en ANNEN posisjon med samme signal-id får
                # aldri lukkingen. Da står den ikke i loggen i det hele tatt
                # — si fra, så beløpet i linja under kan føres for hånd.
                log.warning(
                    "[TRADE-LOG] %s pos #%s — fant ingen åpen linje for posisjonen i loggen. "
                    "Lukkingen (%s) er ikke ført der.",
                    state.signal_id,
                    state.position_id,
                    reason,
                )
            data["last_updated"] = now
            # Skrivefeil skal ikke hoppe over loss-cooldown og daglig tap
            # under — de er sikkerhetsnett uavhengig av loggen (2026-11-09:
            # full disk → [Errno 28] her, ingen cooldown, re-entry på
            # samme nivå 10 t senere).
            try:
                self._atomic_write_json(data)
            except OSError as exc:
                log.error(
                    "[TRADE-LOG] %s pos #%s — lukking (%s) IKKE skrevet til logg: %s. "
                    "Entry står åpen; rett med scripts/backfill_lost_close_pnl.py "
                    "--position-ids %s.",
                    state.signal_id,
                    state.position_id,
                    reason,
                    exc,
                    state.position_id,
                )
            # Cooldown, pause og daglig tap føres under. Står linja likevel
            # åpen (skrivefeilen over), skal foreldreløs-rutinen ikke
            # bokføre samme lukking én gang til i denne prosessen.
            if state.position_id is not None:
                self._orphan_done.add(state.position_id)
            # Loss-cooldown: registrer signal_id + entry-nivå slik at
            # EntryEngine blokkerer re-entry på samme nivå. Verner mot
            # loss → re-entry → loss-loop i sideways-marked.
            if result == "loss" and state.signal_id:
                self._entry.record_lost_signal(state.signal_id, state.entry_price)
            # Re-entry-pause: enhver full lukking (vinn eller tap) starter
            # pausen for (instrument, retning) — se CooldownConfig.
            self._entry.record_exit(state.instrument, state.direction)
            real_tag = " [cTrader]" if pnl.get("pnl_real") else " [est]"
            pnl_str = (
                f"  {pnl['pnl_usd']:+.2f} {pnl.get('pnl_ccy', 'USD')} "
                f"({pnl['pips']:+.1f} pips){real_tag}"
                if pnl
                else ""
            )
            log.info(
                "[TRADE-LOG] %s stengt: %s (%s)%s",
                state.signal_id,
                result,
                reason,
                pnl_str,
            )
            if loss_added > 0:
                self._safety.add_loss(loss_added)
                log.info(
                    "[DAGLIG TAP] Akkumulert: %.0f %s",
                    self._safety.daily_loss,
                    account_ccy,
                )
        except Exception as exc:
            log.warning("[TRADE-LOG] Lukking feilet: %s", exc)

    def _leave_result_to_broker(
        self,
        line: dict[str, Any] | None,
        state: TradeState,
        reason: str,
        close_price: float,
        *,
        real_complete: bool,
    ) -> bool:
        """Mangler boten beløpet for et tidligere salg av posisjonen?

        Resultatet er summen av alle salgene. Et salg boten ikke så (T1 like
        før forbindelsen røk, eller et salg for hånd mens boten var nede) står
        verken i minnet eller i loggen. Da blir linja stående åpen, og
        `_book_orphan_log_entries` fører hele handelen med meglerens tall og
        `reason` ved neste reconcile. Pausen for nye ordre starter likevel med
        det samme.

        Et tap skal likevel alltid telle i daglig tap og sperre nivået. Når
        rutinen ikke kommer til å se på `line` (posisjonens åpne linje), føres
        derfor det boten vet, og det samme når den gir opp (`_finish_orphan`).
        """
        closing = 0 if real_complete else state.remaining_volume
        accounted = state.booked_volume + closing
        if accounted >= state.full_volume:
            return False
        position_id = state.position_id
        if (
            position_id is None
            or position_id in self._orphan_done
            or not self._config.orphan_close.enabled
            or _line_position_id(line) != position_id
        ):
            log.warning(
                "[DELSALG] %s pos #%s — lukket (%s), men boten har bare beløp for %d av %d, og "
                "resten kan ikke hentes automatisk. Fører det boten vet. Rett med "
                "scripts/backfill_lost_close_pnl.py --position-ids %s.",
                state.signal_id,
                position_id,
                reason,
                accounted,
                state.full_volume,
                position_id,
            )
            return False
        self._left_open[position_id] = _LeftOpen(state, reason, close_price, real_complete)
        self._entry.record_exit(state.instrument, state.direction)
        log.warning(
            "[DELSALG] %s pos #%s — lukket (%s), men boten har bare beløp for %d av %d. "
            "Linja står åpen; hele resultatet hentes fra megler ved neste reconcile.",
            state.signal_id,
            state.position_id,
            reason,
            accounted,
            state.full_volume,
        )
        return True

    def _mark_t1_sale(self, state: TradeState) -> None:
        """Skriv på logglinja at T1-salget er sendt, før megleren har svart.

        Ryker forbindelsen i samme sekund, kommer verken svaret eller stopp-
        endringene fram, og målet står igjen hos megler. Starter boten så på
        nytt, er merket det eneste som skiller T1-salget fra et salg for hånd:
        har megleren `left` eller mindre igjen, ble salget utført. `stop` er
        stoppen resten skal ha, break-even eller trailen.
        """
        mark = {
            "sent_at": datetime.now(timezone.utc).strftime(_LOG_TS_FORMAT),
            "left": state.remaining_volume,
            "stop": _bot_stop(state),
        }
        try:
            self._change_open_line(state, lambda line: line.update(t1_sale=mark))
        except Exception as exc:
            log.warning(
                "[T1] %s pos #%s — T1-salget ble ikke merket i loggen: %s.",
                state.signal_id,
                state.position_id,
                exc,
            )

    def _change_open_line(
        self, state: TradeState, change: Callable[[dict[str, Any]], object]
    ) -> None:
        """Endre posisjonens åpne linje i loggen. Kaster når den ikke finnes."""
        data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
        line = self._find_open_log_entry(data, state)
        if line is None:
            raise LookupError("fant ingen åpen linje for posisjonen")
        change(line)
        data["last_updated"] = datetime.now(timezone.utc).strftime(_LOG_TS_FORMAT)
        self._atomic_write_json(data)

    def _book_partial_close(self, state: TradeState, deal: Any, *, volume: int, net: float) -> None:
        """En del av posisjonen er solgt, og resten står åpen hos megler.

        Som regel er det botens eget T1-salg, ellers et salg for hånd i
        cTrader. Salget skrives på posisjonens linje i loggen. I minnet alene
        ville det vært glemt ved neste omstart: megleren sier bare hvor mye
        som er igjen, og beløpet for salget ville manglet i resultatet.
        """
        # Et salg for hånd er ikke trukket fra `remaining_volume` ennå; det
        # er botens eget (P3 gjør det når ordren sendes).
        left = state.full_volume - state.booked_volume
        if 0 < left < state.remaining_volume:
            state.remaining_volume = left
        sale = {
            "deal_id": _as_int(getattr(deal, "dealId", 0)),
            "closed_at": datetime.now(timezone.utc).strftime(_LOG_TS_FORMAT),
            "volume": volume,
            "close_price": _as_float(getattr(deal, "executionPrice", 0)),
            "pnl": net,
        }
        try:
            self._change_open_line(
                state, lambda line: line.setdefault("partial_closes", []).append(sale)
            )
        except Exception as exc:
            log.warning(
                "[DELSALG] %s pos #%s — salget (volum %d, %+.2f) ble ikke skrevet til loggen: "
                "%s. Starter boten på nytt før resten er lukket, hentes resultatet fra megler.",
                state.signal_id,
                state.position_id,
                volume,
                net,
                exc,
            )
            return
        log.info(
            "[DELSALG] %s pos #%s — volum %d solgt, %+.2f. Igjen: %d.",
            state.signal_id,
            state.position_id,
            volume,
            net,
            state.remaining_volume,
        )

    @staticmethod
    def _find_open_log_entry(data: dict[str, Any], state: TradeState) -> dict[str, Any] | None:
        """Åpen entry (result=None) for staten: position_id først.

        Signal-id er fast per (instrument, retning, horisont) og gjenbrukes
        i måneder. Reserven på signal-id treffer derfor bare linjer UTEN
        position_id når staten har en: en åpen linje med en annen
        position_id (foreldreløs, eller en annen posisjon i samme slot)
        skal aldri få lukkingen.
        """
        open_entries = [
            e
            for e in data.get("entries", [])
            if isinstance(e, dict) and e.get("result") is None and isinstance(e.get("signal"), dict)
        ]
        if state.position_id is not None:
            for e in open_entries:
                if e["signal"].get("position_id") == state.position_id:
                    return e
        for e in open_entries:
            sig = e["signal"]
            if sig.get("id") != state.signal_id:
                continue
            if state.position_id is not None and sig.get("position_id") is not None:
                continue
            return e
        return None

    def _classify_server_close(self, state: TradeState, exec_price: float) -> str:
        """Årsak for server-side lukking ut fra fill-pris vs SL/T1."""
        if not exec_price or not state.entry_price:
            return "SL"
        dir_mult = 1 if state.direction == "buy" else -1
        profit = (exec_price - state.entry_price) * dir_mult
        stop = _bot_stop(state)
        if state.t1_price and state.t1_price > 0 and stop:
            if abs(exec_price - state.t1_price) < abs(exec_price - stop):
                return "TP"
        if profit > 0:
            return "TRAIL"  # SL flyttet i pluss (BE / server-trail)
        return "SL"

    def _on_server_close(self, state: TradeState, exec_price: float) -> None:
        """cTrader lukket hele posisjonen (SL/TP/trail/manuelt).

        `state._real_pnl` er allerede akkumulert med denne dealen. Logg
        med ekte fill-pris + PnL og fjern staten slik at den ikke blokkerer
        nye entries (KONFLIKT/KORRELASJON) eller re-lukkes som SL-BREACH.
        """
        reason = self._classify_server_close(state, exec_price)
        log.info(
            "[STENGT SERVER] %s — %s @ %.5f (pos #%s). Fjerner state.",
            state.signal_id,
            reason,
            exec_price,
            state.position_id,
        )
        self._log_trade_closed(state, reason, exec_price, real_complete=True)
        with self._lock:
            if state in self._active_states:
                self._active_states.remove(state)

    def _patch_log_real_close(self, position_id: int, net_real: float, exec_price: float) -> None:
        """Bot-initiert lukking er logget med estimat før dealen kom —
        overskriv med ekte PnL/fill. Idempotent: hopper over entries som
        allerede har `pnl_real`."""
        try:
            if not self._trade_log_path.exists():
                return
            data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
            for e in data.get("entries", []):
                if not isinstance(e, dict):
                    continue
                sig = e.get("signal", {})
                if sig.get("position_id") != position_id or e.get("result") is None:
                    continue
                pnl = dict(e.get("pnl") or {})
                if pnl.get("pnl_real"):
                    return
                partial = pnl.pop("pnl_real_partial", 0.0) or 0.0
                total = round(partial + net_real, 2)
                pnl["pnl_usd"] = total
                pnl["pnl_real"] = True
                pnl["pnl_ccy"] = (self._config.sizing.account_currency or "USD").upper()
                if exec_price:
                    pnl["close_price"] = exec_price
                # Daglig tap ble akkumulert med estimatet ved lukking —
                # korriger til ekte tall (samme enhet, kontovaluta).
                prev_added = float(pnl.get("daily_loss_added") or 0.0)
                new_loss = abs(total) if total < 0 else 0.0
                if abs(new_loss - prev_added) > 0.005:
                    self._safety.adjust_loss(new_loss - prev_added)
                    log.info(
                        "[DAGLIG TAP] Korrigert med ekte deal: %+.2f → akkumulert %.0f",
                        new_loss - prev_added,
                        self._safety.daily_loss,
                    )
                pnl["daily_loss_added"] = new_loss
                e["pnl"] = pnl
                if e.get("exit_reason") not in ("GEO-SPIKE", "KILL"):
                    e["result"] = "win" if total > 0 else ("loss" if total < 0 else "managed")
                now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M timezone.utc")
                data["last_updated"] = now
                self._atomic_write_json(data)
                log.info(
                    "[TRADE-LOG] %s pos #%s — PnL patchet med ekte deal: %+.2f USD",
                    sig.get("id"),
                    position_id,
                    total,
                )
                return
        except Exception as exc:
            log.warning("[TRADE-LOG] PnL-patch feilet for pos #%s: %s", position_id, exc)

    def _lookup_signal_log_entry(
        self, *, signal_id: str, position_id: int | None
    ) -> dict[str, Any] | None:
        """Slå opp original signal-dict fra signal_log.json.

        Returnerer signal-objektet (med stop, t1, horizon, instrument osv)
        på linja `_lookup_log_line` finner, eller None.
        """
        line = self._lookup_log_line(signal_id=signal_id, position_id=position_id)
        return line["signal"] if line is not None else None

    def _lookup_log_line(self, *, signal_id: str, position_id: int | None) -> dict[str, Any] | None:
        """Slå opp posisjonens linje i signal_log.json.

        Matcher først på position_id (mest pålitelig), så signal.id som
        fallback (i tilfelle position_id ikke ble logget ved åpning).
        None hvis ikke funnet. Brukes av reconcile-flowen for å
        gjenopprette horizon, SL, TP og salg fra forrige prosess.
        """
        path = self._trade_log_path
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("[RECONCILE-RESTORE] kunne ikke lese %s: %s", path, exc)
            return None
        entries = data.get("entries", []) if isinstance(data, dict) else []

        # Primær: position_id-match
        if position_id is not None:
            for entry in entries:
                sig = entry.get("signal") if isinstance(entry, dict) else None
                if isinstance(sig, dict) and sig.get("position_id") == position_id:
                    return entry
        # Fallback: signal.id-match (nyeste først — entries er reverse-chrono)
        for entry in entries:
            sig = entry.get("signal") if isinstance(entry, dict) else None
            if isinstance(sig, dict) and sig.get("id") == signal_id:
                return entry
        return None

    def _sold_earlier(
        self, line: dict[str, Any], *, volume: int, symbol_id: int, target_gone: bool
    ) -> _SoldEarlier:
        """Hva er solgt av posisjonen før denne prosessen tok den over?

        Megleren oppgir bare det som er igjen (`volume`). Salgene boten så,
        står på logglinja, og et T1-salg er merket der før svaret kom
        (`_mark_t1_sale`). Har megler enda mindre igjen enn salgene
        forklarer, ble noe solgt uten at boten så det.

        `target_gone`: posisjonen skal ha et mål, men megleren har ikke noe.
        Uten merke, men med et salg ingen har ført, betyr det at T1 er tatt.
        Er alt på plass, er målet bare mistet.
        """
        sales = [s for s in line.get("partial_closes") or [] if isinstance(s, dict)]
        booked = sum(_as_int(s.get("volume")) for s in sales)
        mark = line.get("t1_sale") or {}
        at_t1 = volume <= _as_int(mark.get("left"))
        seen = volume + booked
        opened = _as_int(line["signal"].get("volume"))
        if opened <= 0:
            # Linjer fra før `volume` fantes har bare lots, med to desimaler.
            lots = _as_float(line["signal"].get("lots"))
            info = self._client.symbol_info.get(symbol_id) or {}
            if lots > 0 and info.get("lot_size"):
                if (volume_to_lots(seen, info) or 0.0) < lots:
                    opened = round(lots * info["lot_size"])
            elif target_gone or at_t1:
                # Volumet er ukjent: avstemmingen kan komme før symbol-
                # detaljene. Mangler målet, er T1 den vanlige forklaringen,
                # og T1 selger halvparten. Er tallet for høyt, gjør det bare
                # at resultatet hentes fra megler.
                opened = 2 * seen
        opened = max(opened, seen)
        t1 = at_t1 or (target_gone and seen < opened)
        stop = _as_float(mark.get("stop")) if t1 else 0.0
        if line.get("result") is not None:
            # Linja er alt lukket, med beløpene på. Resten får en ny linje.
            return _SoldEarlier(t1, volume, 0, 0.0, stop)
        pnl = round(sum(_as_float(s.get("pnl")) for s in sales), 2)
        return _SoldEarlier(t1, opened, booked, pnl, stop)

    def _lookup_reconcile_levels(
        self, *, signal_id: str, position_id: int
    ) -> tuple[float, float] | None:
        """Slå opp original SL/TP fra signal_log.json for reconcile-restore.

        Returnerer (stop, t1) hvis funnet (t1=0.0 hvis ikke logget).
        Krever stop > 0 — entries med stop=0 (orphan-posisjoner) returnerer
        None. Brukes ved restart hvis cTrader rapporterer SL=0 på en åpen
        posisjon — typisk fordi tidligere amend-kall ble avvist
        (INVALID_REQUEST e.l.) og posisjonen lå ubeskyttet på server.
        """
        sig = self._lookup_signal_log_entry(signal_id=signal_id, position_id=position_id)
        if sig is None or not _same_position(sig, position_id):
            # Nivåene til en ANNEN posisjon med samme signal-id er verre enn
            # ingen: de kan ligge på feil side av kursen og stenge handelen.
            return None
        stop_raw = sig.get("stop")
        if stop_raw is None:
            return None
        try:
            stop = float(stop_raw)
        except (TypeError, ValueError):
            return None
        if stop <= 0:
            return None
        t1_raw = sig.get("t1")
        try:
            t1 = float(t1_raw) if t1_raw is not None else 0.0
        except (TypeError, ValueError):
            t1 = 0.0
        return (stop, t1)

    def _restore_reconciled_levels(
        self, state: TradeState, *, sent: TradeState | None = None
    ) -> None:
        """Hvis reconcile fant SL=0 på server, prøv å gjenopprette SL/TP
        fra signal_log.json og send amend til cTrader. Trygt å kalle
        for alle reconciled states — no-op hvis SL allerede satt.

        Bot restarter ofte (deploy/crash); SL/TP server-side kan mangle
        hvis tidligere amend feilet. Uten restore står posisjonen
        ubeskyttet til neste BE/trail-trigger — som kan være timer unna.

        En posisjon som trailes (MAKRO, og resten etter T1) har ikke noe
        mål, og får stoppen tilbake med trailing: en amend uten feltet slår
        trailingen av hos megler.
        """
        if state.stop_price > 0:
            return  # SL satt fra reconcile — ingenting å gjøre
        if state.position_id is None or state.symbol_id is None:
            return
        # `sent` er vår egen ordre uten fill-melding: loggen har ingen linje
        # for den, og ville svart med nivåene til en tidligere handel.
        levels = (
            (sent.stop_price, sent.t1_price)
            if sent is not None and sent.stop_price > 0
            else self._lookup_reconcile_levels(
                signal_id=state.signal_id, position_id=state.position_id
            )
        )
        if levels is None:
            log.warning(
                "[RECONCILE-RESTORE] %s — fant ikke original SL i signal_log; "
                "posisjon #%d står uten SL på server.",
                state.signal_id,
                state.position_id,
            )
            return
        stop, t1 = levels
        sl_rounded = self._round_price(state.symbol_id, stop)
        tp_arg = (
            self._round_price(state.symbol_id, t1) if t1 > 0 and not state.trail_active else None
        )
        try:
            self._client.amend_sl_tp(
                position_id=state.position_id,
                stop_loss=sl_rounded,
                take_profit=tp_arg,
                trailing_stop_loss=True if state.trail_active else None,
            )
        except Exception as exc:
            log.warning(
                "[RECONCILE-RESTORE] %s — amend feilet: %s. SL fortsatt 0 på server.",
                state.signal_id,
                exc,
            )
            return
        state.stop_price = sl_rounded
        state.reconciled_sl = sl_rounded
        if tp_arg is not None:
            state.t1_price = tp_arg
            state.reconciled_tp = tp_arg
            state.t1_hit = False
            state.t1_price_reached = False
        log.info(
            "[RECONCILE-RESTORE] %s — SL=%.5f TP=%s gjenopprettet fra signal_log "
            "(amend sendt til cTrader).",
            state.signal_id,
            sl_rounded,
            f"{tp_arg:.5f}" if tp_arg else ("ingen" if state.trail_active else "ukjent"),
        )

    def _log_reconcile_opened(
        self,
        state: TradeState,
        *,
        horizon_known: bool = False,
        sent: TradeState | None = None,
    ) -> None:
        """Legg til RECONCILE-state i signal_log hvis ikke allerede der.
        Portert fra `trading_bot.py:_log_reconcile_opened` (1847-1884).

        «Allerede der» avgjøres på position_id når den åpne linja har en.
        Signal-id gjenbrukes i måneder, så en åpen linje med samme
        signal-id kan høre til en annen posisjon (foreldreløs linje). Da
        skal den nye posisjonen ha sin egen linje, ellers føres lukkingen
        dens på feil linje. Bare linjer uten position_id sammenlignes på
        signal-id.

        `horizon_known`: statens horisont er lest fra loggen (ikke
        SWING-defaulten). Bare da skrives den på den nye linja.

        `sent`: den ventende staten for ordren, når det var fill-meldingen
        som gikk tapt. Linja får da det en vanlig åpning ville fått
        (ordretid, T1, risiko, grade og score).
        """
        try:
            if self._trade_log_path.exists():
                data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
            else:
                data = {"entries": []}
            for e in data.get("entries", []):
                if not isinstance(e, dict) or e.get("result") is not None:
                    continue
                sig = e.get("signal")
                if not isinstance(sig, dict):
                    continue
                line_position_id = sig.get("position_id")
                if line_position_id is not None:
                    same_position = line_position_id == state.position_id
                else:
                    same_position = sig.get("id") == state.signal_id
                if same_position:
                    log.info(
                        "[TRADE-LOG] %s allerede i logg (reconcile)",
                        state.signal_id,
                    )
                    return
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M timezone.utc")
            entry = {
                "timestamp": now,
                "closed_at": None,
                "result": None,
                "exit_reason": None,
                "signal": {
                    "id": state.signal_id,
                    "instrument": state.instrument or state.signal_id,
                    "direction": state.direction.upper(),
                    "entry": round(state.entry_price, 5),
                    "stop": round(state.stop_price, 5),
                    "t1": None,
                    "position_id": state.position_id,
                    "lots": volume_to_lots(
                        state.full_volume,
                        self._client.symbol_info.get(state.symbol_id),
                    ),
                    "volume": state.full_volume,
                    "trail_atr_mult": signal_trail_mult(state.horizon_config, state.instrument),
                    "risk_pct": None,
                    # Horisonten staten ble tatt over med, når den er kjent
                    # fra loggen. Uten den finner neste oppstart denne linja
                    # på position_id, uten horisont, og styrer f.eks. en
                    # MAKRO-posisjon som SWING.
                    "horizon": state.horizon if horizon_known else None,
                    "reconciled": True,
                },
            }
            if sent is not None:
                if sent.order_sent_at is not None:
                    entry["timestamp"] = sent.order_sent_at.strftime(_LOG_TS_FORMAT)
                entry["signal"].update(
                    {
                        "t1": round(sent.t1_price, 5) if sent.t1_price else None,
                        "risk_pct": sent.risk_pct_used,
                        "grade": sent.grade,
                        "score": sent.score,
                        "max_score": sent.max_score,
                        "atr": round(sent.atr_d1, 6) if sent.atr_d1 else None,
                    }
                )
            data["entries"] = [entry, *data.get("entries", [])]
            # Pyright smal-typer data-verdi til list[Unknown] etter forrige
            # tilordning; reell type er dict[str, Any] (json-blob).
            data["last_updated"] = now  # pyright: ignore[reportArgumentType]
            self._atomic_write_json(data)
            log.info("[TRADE-LOG] %s lagt til via reconcile", state.signal_id)
        except Exception as exc:
            log.warning("[TRADE-LOG] Reconcile-logging feilet: %s", exc)

    def _atomic_write_json(self, data: dict[str, Any]) -> None:
        """Atomisk skriving av signal_log.json via tempfile + os.replace."""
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

    # ─────────────────────────────────────────────────────────
    # cTrader event-handlere (wires to CtraderCallbacks)
    # ─────────────────────────────────────────────────────────

    def on_trailing_sl_changed(self, event: Any) -> None:
        """ProtoOATrailingSLChangedEvent (2107): cTrader har flyttet
        server-side trailing-SL på en posisjon (MAKRO trailes av serveren
        på original SL-distanse, satt ved entry). Synk `state.stop_price`
        slik at P0-breach, logg og R-beregning bruker samme nivå som
        serveren. Før sep 2026 ble eventet ignorert («Uhåndtert type:
        2107», ~850 stk/uke) og state hang igjen på entry-SL.

        Kun stramming aksepteres: serveren trailer aldri løsere, og en
        løsere SL fra et forsinket/omstokket event skal ikke overskrive
        en BE- eller trail-stramming boten selv har gjort.
        """
        pos_id = _as_int(getattr(event, "positionId", 0))
        new_sl = _as_float(getattr(event, "stopPrice", 0))
        if pos_id <= 0 or new_sl <= 0:
            return
        with self._lock:
            state = next(
                (
                    s
                    for s in self._active_states
                    if s.phase == TradePhase.IN_TRADE and s.position_id == pos_id
                ),
                None,
            )
        if state is None:
            log.debug("[TRAIL-SERVER] pos #%d ukjent for bot — ignorerer SL=%.5f", pos_id, new_sl)
            return
        old_sl = state.stop_price or 0.0
        is_sell = state.direction == "sell"
        tighter = old_sl <= 0 or (new_sl < old_sl if is_sell else new_sl > old_sl)
        if not tighter:
            log.debug(
                "[TRAIL-SERVER] %s — server-SL %.5f ikke strammere enn %.5f, beholder.",
                state.signal_id,
                new_sl,
                old_sl,
            )
            return
        state.stop_price = new_sl
        log.info(
            "[TRAIL-SERVER] %s — SL %.5f → %.5f (pos #%d, %s)",
            state.signal_id,
            old_sl,
            new_sl,
            pos_id,
            state.horizon or "?",
        )

    def on_execution(self, event: Any) -> None:
        """ORDER_FILLED / PARTIAL / deal-close. Portert fra
        `trading_bot.py:_on_execution` (2074-2180).

        Også: ORDER_ACCEPTED → capture real orderId på LIMIT-state.
        ORDER_EXPIRED / ORDER_CANCELLED / ORDER_REJECTED → fjern
        AWAITING_CONFIRMATION-state slik at nytt signal kan opprette
        en fersk state (forhindrer at "død" LIMIT-state holder igjen
        dedup-blokken på samme instrument+retning+horisont).
        """
        # Lat-import for å unngå avhengighet under test-stub-flyten.
        # protobuf-genererte symboler er ikke i stub-filer; pyright ser
        # ProtoOAExecutionType som ukjent — runtime-import fungerer fint.
        try:
            from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
                ProtoOAExecutionType,  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
            )

            _ACCEPTED = ProtoOAExecutionType.ORDER_ACCEPTED
            _EXPIRED = ProtoOAExecutionType.ORDER_EXPIRED
            _CANCELLED = ProtoOAExecutionType.ORDER_CANCELLED
            _REJECTED = ProtoOAExecutionType.ORDER_REJECTED
        except Exception:
            _ACCEPTED = _EXPIRED = _CANCELLED = _REJECTED = None  # type: ignore[assignment]

        exec_type = getattr(event, "executionType", None)

        # ORDER_ACCEPTED: capture real orderId for LIMIT-state.
        # KUN for LIMIT — entry.py setter state.order_id = -1 som placeholder
        # ved LIMIT-send. MARKET-state har order_id=None og skal forbli
        # None, ellers bryter `is_limit`-check (`state.order_id is not
        # None and state.order_id != 0`) og SL/TP amendes aldri på fill.
        if _ACCEPTED is not None and exec_type == _ACCEPTED and event.HasField("order"):
            order = event.order
            label = order.tradeData.label if order.HasField("tradeData") else ""
            if label.startswith("SE-"):
                sig_id = label[3:]
                with self._lock:
                    state = next((s for s in self._active_states if s.signal_id == sig_id), None)
                    # Kun placeholder -1 erstattes: senere ACCEPTED-events
                    # (SL/TP-ordre på samme label) skal ikke overskrive
                    # LIMIT-ens ekte orderId.
                    if state is not None and state.order_id == -1:
                        state.order_id = order.orderId
                        log.info(
                            "[ORDRE AKSEPTERT] %s — orderId=%d (LIMIT venter på fyll)",
                            sig_id,
                            order.orderId,
                        )
            return

        # ORDER_EXPIRED / ORDER_CANCELLED / ORDER_REJECTED: rydd state
        if exec_type in (_EXPIRED, _CANCELLED, _REJECTED) and exec_type is not None:
            if event.HasField("order"):
                order = event.order
                label = order.tradeData.label if order.HasField("tradeData") else ""
                if label.startswith("SE-"):
                    sig_id = label[3:]
                    type_name = {
                        _EXPIRED: "UTLØPT",
                        _CANCELLED: "KANSELLERT",
                        _REJECTED: "AVVIST",
                    }.get(exec_type, "?")
                    with self._lock:
                        state = next(
                            (s for s in self._active_states if s.signal_id == sig_id),
                            None,
                        )
                        if state is not None and state.phase == TradePhase.AWAITING_CONFIRMATION:
                            log.info(
                                "[LIMIT %s] %s — fjerner state.",
                                type_name,
                                sig_id,
                            )
                            self._active_states.remove(state)
            return

        # Deal-info: lagre commission, evt. gross/swap/commission fra close
        if event.HasField("deal"):
            deal = event.deal
            log.info(
                "[DEAL] dealId=%s posId=%s dealStatus=%s moneyDigits=%s commission=%s",
                getattr(deal, "dealId", "?"),
                getattr(deal, "positionId", "?"),
                getattr(deal, "dealStatus", "?"),
                getattr(deal, "moneyDigits", "?"),
                getattr(deal, "commission", "?"),
            )
            commission = getattr(deal, "commission", None)
            money_digits = getattr(deal, "moneyDigits", 2)
            if commission is not None and money_digits:
                comm_real = round(commission / (10**money_digits), 4)
                pos_id = getattr(deal, "positionId", None)
                if pos_id and comm_real != 0:
                    matched = next(
                        (s for s in self._active_states if s.position_id == pos_id),
                        None,
                    )
                    if matched is not None:
                        matched._real_commission = (  # type: ignore[attr-defined]
                            getattr(matched, "_real_commission", 0.0) + comm_real
                        )
                        log.info(
                            "[DEAL] Kommisjon: %s USD for pos #%s",
                            comm_real,
                            pos_id,
                        )
            if deal.HasField("closePositionDetail"):
                cpd = deal.closePositionDetail
                gross = getattr(cpd, "grossProfit", None)
                if gross is not None:
                    pnl_real = round(gross / (10**money_digits), 2)
                    swap = getattr(cpd, "swap", 0) or 0
                    swap_real = round(swap / (10**money_digits), 4) if swap else 0
                    comm_cpd = getattr(cpd, "commission", 0) or 0
                    comm_real2 = round(comm_cpd / (10**money_digits), 4) if comm_cpd else 0
                    net_real = round(pnl_real + swap_real + comm_real2, 2)
                    pos_id = getattr(deal, "positionId", None)
                    exec_price = _as_float(getattr(deal, "executionPrice", 0))
                    closed_vol = _as_int(getattr(cpd, "closedVolume", 0))
                    if pos_id:
                        matched = next(
                            (s for s in self._active_states if s.position_id == pos_id),
                            None,
                        )
                        if matched is not None:
                            matched._real_pnl = (  # type: ignore[attr-defined]
                                getattr(matched, "_real_pnl", 0.0) + net_real
                            )
                            log.info(
                                "[DEAL-CLOSE] Real PnL: gross=%s swap=%s comm=%s "
                                "net=%s for pos #%s",
                                pnl_real,
                                swap_real,
                                comm_real2,
                                net_real,
                                pos_id,
                            )
                            # Server-side full lukking (SL/TP/trail/manuelt):
                            # posisjonen er borte hos cTrader — logg som
                            # lukket NÅ med ekte fill, og fjern staten.
                            # Uten dette ble staten stående IN_TRADE til
                            # neste candle merket den «SL-BREACH» (est-PnL),
                            # og close_position ga POSITION_NOT_FOUND
                            # (observert 2026-08/09: 27/43 «SL-BREACH» hadde
                            # DEAL-CLOSE FØR varselet, 0 lukket av bot).
                            # positionStatus er autoritativ (T1-partial har
                            # closedVolume == remaining etter bot-side
                            # oppdatering, men status OPEN). Volum-fallback
                            # kun når eventet mangler position-felt.
                            closed_fully = _position_closed(event)
                            if closed_fully is None:
                                closed_fully = 0 < matched.remaining_volume <= closed_vol
                            sold = closed_vol or _as_int(getattr(deal, "filledVolume", 0))
                            matched.booked_volume += sold
                            if closed_fully and matched.phase == TradePhase.IN_TRADE:
                                self._on_server_close(matched, exec_price)
                                return
                            if not closed_fully:
                                self._book_partial_close(matched, deal, volume=sold, net=net_real)
                        else:
                            # Bot-initiert lukking: staten er allerede fjernet
                            # og entry logget med estimert PnL — patch inn
                            # ekte deal-tall og faktisk fill-pris.
                            self._patch_log_real_close(pos_id, net_real, exec_price)

        if not event.HasField("position"):
            return
        pos = event.position
        label = pos.tradeData.label if pos.HasField("tradeData") else ""
        if not label.startswith("SE-"):
            return
        sig_id = label[3:]
        state = next((s for s in self._active_states if s.signal_id == sig_id), None)
        if state is None:
            self._take_over_unmatched_fill(event, pos, sig_id)
            return
        if state.phase == TradePhase.IN_TRADE:
            if state.position_id != pos.positionId:
                # Ikke et duplikat: en ny posisjon på samme signal-id.
                self._take_over_unmatched_fill(event, pos, sig_id)
            return  # duplikat-event

        self._orders_without_state.pop(sig_id, None)
        state.position_id = pos.positionId
        state.phase = TradePhase.IN_TRADE
        # M1: Bruk faktisk filled volume (kan være < full_volume ved partial)
        filled: int | None = None
        if event.HasField("deal"):
            d = event.deal
            filled = getattr(d, "filledVolume", None) or getattr(d, "volume", None)
        if filled and filled < state.full_volume:
            log.warning(
                "[PARTIAL-FILL] %s — fikk %d/%d (%.1f%%). Fortsetter med "
                "faktisk volum; risiko = mindre enn planlagt.",
                sig_id,
                filled,
                state.full_volume,
                filled / state.full_volume * 100,
            )
            state.full_volume = filled
            state.remaining_volume = filled
        elif filled:
            state.remaining_volume = filled
        else:
            state.remaining_volume = state.full_volume

        bid = self._client.last_bid.get(state.symbol_id, 0)
        ask = self._client.last_ask.get(state.symbol_id, 0)
        state._entry_spread = (  # type: ignore[attr-defined]
            round(ask - bid, 6) if bid and ask else 0
        )
        log.info(
            "[UTFØRT] %s — posisjon #%d åpnet (vol=%d spread=%s)",
            sig_id,
            pos.positionId,
            state.remaining_volume,
            getattr(state, "_entry_spread", 0),
        )

        # Server-SL er autoritativ: både LIMIT (absolutt SL på ordren) og
        # MARKET (relativ SL fra fill) har SL festet av cTrader ved fill.
        # Synk state.stop_price til den (P0-breach og logg bruker samme
        # nivå som serveren). Amend kun hvis serveren IKKE har SL —
        # og da med trailing for MAKRO, ellers ville en amend uten
        # trailingStopLoss slå av server-trailingen som ordren aktiverte.
        server_sl = _as_float(getattr(pos, "stopLoss", 0))
        server_tp = _as_float(getattr(pos, "takeProfit", 0))
        pd = self._client.symbol_price_digits.get(state.symbol_id, 5)
        if server_sl > 0:
            state.stop_price = server_sl
            if server_tp > 0:
                state.t1_price = server_tp
            log.info(
                "[FILL] SL=%.5f TP=%s festet av server (%s)",
                server_sl,
                f"{server_tp:.5f}" if server_tp > 0 else "ingen",
                "LIMIT" if state.order_id else "MARKET",
            )
        else:
            sl = round(state.stop_price, pd)
            tp = round(state.t1_price, pd) if state.t1_price > 0 else None
            is_makro = (state.horizon or "").upper() == "MAKRO"
            self._client.amend_sl_tp(
                position_id=pos.positionId,
                stop_loss=sl,
                take_profit=tp,
                trailing_stop_loss=True if is_makro else None,
            )
            log.warning(
                "[AMEND] Server rapporterte ingen SL ved fill — sender SL=%s TP=%s (digits=%d)",
                sl,
                tp if tp else 0,
                pd,
            )

        # Ordren går ut på første kurs i en ny candle, så bunnen er ikke eldre
        # enn stoppen.
        state.candle_start_stop = state.stop_price

        # Trade-log-åpning eies av EntryEngine (hot-path)
        self._entry._log_trade_opened(state)

    def on_order_error(self, event: Any) -> None:
        """Ordre-feil. POSITION_NOT_FOUND → detekter TP/SL eksternt lukket.
        Portert fra `trading_bot.py:_on_order_error` (2182-2215)."""
        code = getattr(event, "errorCode", "?")
        desc = getattr(event, "description", "?")
        log.error("[ORDRE FEIL] %s (kode %s)", desc, code)
        with self._lock:
            if code == "POSITION_NOT_FOUND":
                # Scope lukkingen til DEN posisjonen eventet gjelder. Tidligere
                # masse-lukket vi alle IN_TRADE-states på én POSITION_NOT_FOUND
                # (typisk fra en posisjon som nettopp ble lukket legitimt) — uten
                # å faktisk lukke dem på cTrader. Resultat: logg/UI ut av sync og
                # live-posisjoner som boten sluttet å manage (kun hard SL igjen).
                pos_id = getattr(event, "positionId", 0) or 0
                order_id = getattr(event, "orderId", 0) or 0
                # Fallback (session 2026-06-12): cTrader-error-eventet har i
                # praksis verken positionId eller orderId satt — ID-en står
                # kun i beskrivelsesteksten ("Position not found with id
                # 16742913"). Uten parse ble staten ALDRI matchet → trail-
                # amend re-trigget POSITION_NOT_FOUND hvert kvarter i
                # timevis (observert 2026-06-11: samme posId 13+ ganger).
                if not pos_id:
                    m = re.search(r"position not found with id\s+(\d+)", str(desc), re.IGNORECASE)
                    if m:
                        pos_id = int(m.group(1))
                target: TradeState | None = None
                if pos_id:
                    target = next(
                        (
                            s
                            for s in self._active_states
                            if s.phase == TradePhase.IN_TRADE and s.position_id == pos_id
                        ),
                        None,
                    )
                if target is None and order_id:
                    target = next(
                        (
                            s
                            for s in self._active_states
                            if s.phase == TradePhase.IN_TRADE and s.order_id == order_id
                        ),
                        None,
                    )
                if target is None:
                    log.warning(
                        "[ORDRE FEIL] POSITION_NOT_FOUND uten match "
                        "(posId=%s orderId=%s) — ingen state fjernet.",
                        pos_id or "?",
                        order_id or "?",
                    )
                    return
                # Etter T1 har resten ikke noe mål: det var stoppen som tok den.
                is_tp = False
                if target.t1_price and not target.t1_price_reached:
                    bid = self._client.last_bid.get(target.symbol_id, 0)
                    ask = self._client.last_ask.get(target.symbol_id, 0)
                    last_price = bid or ask or 0.0
                    if last_price:
                        dist_t1 = abs(last_price - target.t1_price)
                        dist_stop = (
                            abs(last_price - target.stop_price)
                            if target.stop_price
                            else float("inf")
                        )
                        if dist_t1 < dist_stop:
                            is_tp = True
                reason = "TP" if is_tp else "SL"
                exit_prc = target.t1_price if is_tp else _bot_stop(target)
                log.info(
                    "[STENGT EKSTERNT] %s — %s truffet. Fjerner.",
                    target.signal_id,
                    reason,
                )
                self._log_trade_closed(target, reason, exit_prc)
                if target in self._active_states:
                    self._active_states.remove(target)
                return
            # Rydd stuck states (aldri fikk posisjon)
            stuck = [
                s
                for s in list(self._active_states)
                if s.phase != TradePhase.IN_TRADE and s.position_id is None and s.entry_price > 0
            ]
            for s in stuck:
                log.warning("[ORDRE FEIL] Fjerner stuck state: %s", s.signal_id)
                if s in self._active_states:
                    self._active_states.remove(s)
                if s.order_sent:
                    # Feilen kan gjelde en annen ordre. Blir denne fylt
                    # likevel, skal posisjonen få sine egne verdier.
                    self._orders_without_state[s.signal_id] = s

    def _prune_states_missing_at_broker(self, res: Any) -> None:
        """Fjern IN_TRADE-states hvis posisjon ikke finnes i reconcile-svaret.

        Reconcile-svaret er autoritativt for åpne posisjoner. En state
        uten broker-posisjon er en fantom (close-event tapt under
        frakobling/nedetid) som ellers blokkerer nye entries via
        KONFLIKT/KORRELASJON og sender døde amends (POSITION_NOT_FOUND).
        Logges først som `lost-close` med estimert PnL (pris nå), slik
        at cooldown og daglig tap virker umiddelbart. Deretter hentes
        posisjonens deals fra cTrader og entryen patches med ekte fill,
        PnL, lukketid og exit-årsak (`_request_lost_close_deals`).
        Estimatet overvurderte vinnere systematisk: prisen ved
        oppvåkning ≠ trail-SL-en som faktisk stengte (12. okt → 9. nov
        2026: logget +44,6k, reelt +17,0k NOK).
        """
        broker_ids = {p.positionId for p in res.position}
        with self._lock:
            phantoms = [
                s
                for s in self._active_states
                if s.phase == TradePhase.IN_TRADE
                and s.position_id is not None
                and s.position_id not in broker_ids
            ]
        for state in phantoms:
            last = self._client.last_bid.get(state.symbol_id, 0) or self._client.last_ask.get(
                state.symbol_id, 0
            )
            log.warning(
                "[RECONCILE-PRUNE] %s — pos #%s finnes ikke hos broker. "
                "Logger som lost-close (est @ %.5f) og fjerner state.",
                state.signal_id,
                state.position_id,
                last or 0.0,
            )
            self._log_trade_closed(state, "lost-close", last or 0.0)
            with self._lock:
                if state in self._active_states:
                    self._active_states.remove(state)
            self._request_lost_close_deals(state)

    def _release_unanswered_orders(self, res: Any) -> None:
        """Fjern ventende states der ordren er sendt, men svaret aldri kom.

        En MARKET-ordre reserverer plassen (`order_sent`) til fill eller
        avslag kommer. Faller forbindelsen i sekundet etter sending, kommer
        ingen av delene, og staten ville sperret instrumentet og talt i
        gruppe- og totaltakene til neste restart. Reconcile-svaret er fasit:

        - Megler HAR posisjonen: `on_reconcile` tar den over nå, så den
          ventende staten må bort med en gang, uansett alder. Ellers styrer
          to states samme posisjon, og T1 selges to ganger.
        - Megler har den ikke: ordren ble aldri utført (eller er alt lukket).
          Er den yngre enn `entry_guard.unanswered_order_sec`, kan svaret
          være underveis, og staten røres ikke.

        LIMIT-ordre (`order_id` satt) røres aldri; de venter på fill med
        vilje. De fjernede statene huskes (`_orders_without_state`): de vet
        mer om handelen enn loggen, som ikke har noen linje for den ennå.
        """
        try:
            limit = timedelta(seconds=self._config.entry_guard.unanswered_order_sec)
            now = datetime.now(timezone.utc)
            managed = {s.position_id for s in self._active_states if s.position_id is not None}
            filled = {
                pos.tradeData.label[3:]
                for pos in res.position
                if pos.positionId not in managed
                and pos.HasField("tradeData")
                and pos.tradeData.label.startswith("SE-")
            }
            with self._lock:
                stuck = [
                    s
                    for s in self._active_states
                    if s.phase == TradePhase.AWAITING_CONFIRMATION
                    and s.order_sent
                    and s.order_id is None
                    and s.order_sent_at is not None
                    and (s.signal_id in filled or now - s.order_sent_at >= limit)
                ]
                for state in stuck:
                    self._active_states.remove(state)
                    self._orders_without_state[state.signal_id] = state
            for state in stuck:
                log.warning(
                    "[ORDRE UTEN SVAR] %s [%s] %s %s — sendt %s, men verken fill eller avslag "
                    "kom. %s Plassen er frigjort.",
                    state.signal_id,
                    state.horizon,
                    state.instrument,
                    state.direction,
                    state.order_sent_at.strftime("%Y-%m-%d %H:%M:%S UTC")
                    if state.order_sent_at
                    else "?",
                    "Megler har posisjonen; den tas over under."
                    if state.signal_id in filled
                    else "Megler har ingen posisjon for den: aldri utført, eller fylt og "
                    "lukket under bruddet (sjekk historikken i cTrader).",
                )
        except Exception as exc:
            log.warning("[ORDRE UTEN SVAR] opprydding feilet: %s", exc)

    def _take_over_unmatched_fill(self, event: Any, pos: Any, sig_id: str) -> None:
        """En av våre ordre ble fylt, men ingen state venter på den.

        Staten kan være fjernet mens fill-meldingen var underveis (ordre uten
        svar, eller opprydding etter en ordrefeil på et annet instrument).
        Posisjonen ville da stått uten styring og uten linje i loggen til
        neste periodiske reconcile, inntil 15 min. Be om en nå.
        """
        try:
            if (
                not event.HasField("deal")
                or event.deal.HasField("closePositionDetail") is not False
            ):
                return  # lukking, eller en hendelse uten handel
            if any(s.position_id == pos.positionId for s in self._active_states):
                return
            log.warning(
                "[UTFØRT] %s — posisjon #%s ble åpnet, men boten har ingen ventende ordre for "
                "den. Ber om avstemming så den tas over.",
                sig_id,
                pos.positionId,
            )
            self._client.send_reconcile()
        except Exception as exc:
            log.warning("[UTFØRT] %s — håndtering av umatchet fill feilet: %s", sig_id, exc)

    # ─────────────────────────────────────────────────────────
    # Lost-close: ekte deal-tall fra cTrader
    # ─────────────────────────────────────────────────────────

    def _lost_close_log_entry(
        self, data: dict[str, Any], position_id: int | None
    ) -> dict[str, Any] | None:
        """Entryen som ble logget `lost-close` for posisjonen og ikke
        allerede har ekte PnL."""
        if position_id is None:
            return None
        for e in data.get("entries", []):
            if not isinstance(e, dict) or e.get("exit_reason") != "lost-close":
                continue
            if (e.get("signal") or {}).get("position_id") != position_id:
                continue
            if (e.get("pnl") or {}).get("pnl_real"):
                continue
            return e
        return None

    def _request_lost_close_deals(
        self,
        state: TradeState,
        *,
        opened_at: datetime | None = None,
        to_dt: datetime | None = None,
        closes: dict[int, Any] | None = None,
    ) -> None:
        """Be cTrader om posisjonens deals, ett ≤6-dagers vindu av gangen
        bakover fra nå til åpningstidspunktet (så tidligere partial-
        closes også kommer med). Svaret patches inn i
        `_on_lost_close_deals`. Feil her lar estimatet stå."""
        position_id = state.position_id
        if position_id is None:
            return
        try:
            now = datetime.now(timezone.utc)
            if opened_at is None:
                if not self._trade_log_path.exists():
                    return
                data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
                entry = self._lost_close_log_entry(data, position_id)
                if entry is None:
                    return
                opened = _parse_log_ts(entry.get("timestamp")) or (now - _DEAL_LOOKUP_WINDOW)
                opened_at = min(opened - _DEAL_LOOKUP_OPEN_MARGIN, now - timedelta(minutes=1))
            to_dt = to_dt or now
            from_dt = max(opened_at, to_dt - _DEAL_LOOKUP_WINDOW)
            collected = closes if closes is not None else {}
            self._client.request_position_deals(
                position_id,
                int(from_dt.timestamp() * 1000),
                int(to_dt.timestamp() * 1000),
                lambda _pid, deals: self._on_lost_close_deals(
                    state, deals, opened_at=opened_at, from_dt=from_dt, closes=collected
                ),
            )
        except Exception as exc:
            log.warning(
                "[LOST-CLOSE] %s pos #%s — deal-oppslag feilet (%s); estimatet står.",
                state.signal_id,
                position_id,
                exc,
            )

    def _on_lost_close_deals(
        self,
        state: TradeState,
        deals: list[Any] | None,
        *,
        opened_at: datetime,
        from_dt: datetime,
        closes: dict[int, Any],
    ) -> None:
        if deals is None:
            log.warning(
                "[LOST-CLOSE] %s pos #%s — fikk ikke deal-historikk fra cTrader; "
                "estimatet står. Rett med scripts/backfill_lost_close_pnl.py.",
                state.signal_id,
                state.position_id,
            )
            return
        for deal in deals:
            if deal.HasField("closePositionDetail"):
                closes[_as_int(getattr(deal, "dealId", 0)) or id(deal)] = deal
        if from_dt > opened_at:
            self._request_lost_close_deals(state, opened_at=opened_at, to_dt=from_dt, closes=closes)
            return
        if not closes:
            log.warning(
                "[LOST-CLOSE] %s pos #%s — ingen closing-deal funnet siden %s; estimatet står.",
                state.signal_id,
                state.position_id,
                opened_at.strftime("%Y-%m-%d %H:%M UTC"),
            )
            return
        self._patch_log_lost_close(state, list(closes.values()))

    def _patch_log_lost_close(self, state: TradeState, close_deals: list[Any]) -> None:
        """Erstatt lost-close-estimatet med summen av posisjonens ekte
        closing-deals: PnL, fill-pris, lukketid og exit-årsak. Korrigerer
        daglig tap med differansen og registrerer loss-cooldown hvis
        estimatet var vinn, men fasiten tap. Idempotent."""
        try:
            close_deals = sorted(
                close_deals, key=lambda d: _as_int(getattr(d, "executionTimestamp", 0))
            )
            gross = swap = commission = 0.0
            for deal in close_deals:
                g, s, c = _close_deal_amounts(deal)
                gross, swap, commission = gross + g, swap + s, commission + c
            total = round(gross + swap + commission, 2)
            last = close_deals[-1]
            exec_price = _as_float(getattr(last, "executionPrice", 0))
            exec_ms = _as_int(getattr(last, "executionTimestamp", 0))

            data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
            entry = self._lost_close_log_entry(data, state.position_id)
            if entry is None:
                return
            pnl = dict(entry.get("pnl") or {})
            est = pnl.get("pnl_usd")
            pnl.pop("pnl_real_partial", None)
            # Pips/close_price regnes på hele posisjonen fra ekte fill.
            geometry = self._calc_pnl(state, exec_price) if exec_price else {}
            for key in ("close_price", "pips"):
                if key in geometry:
                    pnl[key] = geometry[key]
            pnl["lost_close_est"] = est
            pnl["pnl_usd"] = total
            pnl["pnl_real"] = True
            pnl["pnl_ccy"] = (self._config.sizing.account_currency or "USD").upper()
            pnl["gross_profit"] = round(gross, 2)
            pnl["swap"] = round(swap, 2)
            pnl["commission"] = round(commission, 2)
            pnl["backfilled"] = True
            # Daglig tap ble akkumulert med estimatet ved oppdagelse.
            # Telleren gjelder dagen megleren lukket: er dealen fra i dag
            # (UTC), korrigeres estimatet til ekte tall. Er den fra en
            # tidligere dato, trekkes hele estimatet ut igjen — et tap
            # megleren tok en annen dag skal ikke låse dagens handel.
            prev_added = float(pnl.get("daily_loss_added") or 0.0)
            closed_today = not exec_ms or self._is_today_utc(exec_ms)
            new_loss = abs(total) if total < 0 and closed_today else 0.0
            if abs(new_loss - prev_added) > 0.005:
                self._safety.adjust_loss(new_loss - prev_added)
                log.info(
                    "[DAGLIG TAP] Korrigert med ekte deal%s: %+.2f → akkumulert %.0f",
                    "" if closed_today else " fra en tidligere dato",
                    new_loss - prev_added,
                    self._safety.daily_loss,
                )
            pnl["daily_loss_added"] = new_loss
            prev_result = entry.get("result")
            result = "win" if total > 0 else ("loss" if total < 0 else "managed")
            reason = self._classify_server_close(state, exec_price)
            entry["pnl"] = pnl
            entry["result"] = result
            entry["exit_reason"] = reason
            if exec_ms:
                entry["closed_at"] = datetime.fromtimestamp(
                    exec_ms / 1000, tz=timezone.utc
                ).strftime(_LOG_TS_FORMAT)
            data["last_updated"] = datetime.now(timezone.utc).strftime(_LOG_TS_FORMAT)
            self._atomic_write_json(data)
            log.info(
                "[LOST-CLOSE] %s pos #%s — ekte deal: %s @ %.5f, %+.2f %s (estimat var %s). "
                "Lukket %s.",
                state.signal_id,
                state.position_id,
                reason,
                exec_price,
                total,
                pnl["pnl_ccy"],
                f"{est:+.2f}" if isinstance(est, (int, float)) else "ukjent",
                entry.get("closed_at"),
            )
            if result == "loss" and prev_result != "loss" and state.signal_id:
                self._entry.record_lost_signal(state.signal_id, state.entry_price)
        except Exception as exc:
            log.warning(
                "[LOST-CLOSE] %s pos #%s — patch med ekte deal feilet: %s",
                state.signal_id,
                state.position_id,
                exc,
            )

    @staticmethod
    def _is_today_utc(exec_ms: int) -> bool:
        """Ligger tidspunktet (unix ms) på dagens UTC-dato?"""
        when = datetime.fromtimestamp(exec_ms / 1000, tz=timezone.utc)
        return when.date() == datetime.now(timezone.utc).date()

    # ─────────────────────────────────────────────────────────
    # Foreldreløse logg-linjer: megler lukket mens prosessen var nede
    # ─────────────────────────────────────────────────────────

    def _book_orphan_log_entries(self, res: Any) -> None:
        """Bokfør lukkinger boten aldri så, med ekte tall fra megler.

        En logg-linje uten resultat, med `signal.position_id`, der
        posisjonen verken står i reconcile-svaret eller holdes av en state
        i minnet, ble lukket av megler mens bot-prosessen var nede.
        Fantom-ryddingen (`_prune_states_missing_at_broker`) ser bare
        states i minnet, og minnet er tomt etter en restart — linja ble
        stående åpen for alltid (22. des 2026: åtte linjer, +37 062 NOK
        utenfor loggen for seks av dem).

        Her hentes posisjonens deals fra cTrader, og linja bokføres når
        closing-deals finnes og lukket volum er lik åpnet volum. Aldri
        estimat: ellers står linja åpen med én advarsel. Ett oppslag om
        gangen (send-køen mot megler deles med ordre og stoppendringer),
        ferskeste posisjon først. Hver posisjon slås opp høyst én gang per
        prosess; bare transportfeil prøves igjen ved et senere reconcile,
        inntil `orphan_close.max_lookup_attempts`.
        """
        try:
            cfg = self._config.orphan_close
            if not cfg.enabled:
                return
            if self._orphan_pending is not None:
                _receipt, job, sent = self._orphan_pending
                waited = (datetime.now(timezone.utc) - sent).total_seconds()
                if waited < cfg.reply_timeout_seconds:
                    return  # forrige runde er ikke ferdig
                # Klienten skal alltid svare (deals eller None). Et svar som
                # aldri kom skal ikke sperre rutinen resten av prosessens liv.
                log.warning(
                    "[ORPHAN-CLOSE] %s pos #%s — deal-oppslaget har stått uten svar i %.0f s. "
                    "Regnes som tapt.",
                    job.signal_id,
                    job.position_id,
                    waited,
                )
                self._orphan_pending = None
                self._orphan_lookup_failed(job)
            queue = self._orphan_lookups({p.positionId for p in res.position})
            if not queue:
                return
            log.info(
                "[ORPHAN-CLOSE] %d åpne logg-linje(r) uten posisjon hos megler — henter deals: %s",
                len(queue),
                ", ".join(f"#{job.position_id}" for job in queue),
            )
            self._next_orphan_lookup(queue)
        except Exception as exc:
            log.warning("[ORPHAN-CLOSE] Søk etter foreldreløse logg-linjer feilet: %s", exc)

    def _orphan_lookups(self, broker_ids: set[int]) -> list[_OrphanLookup]:
        """Foreldreløse linjer som skal slås opp nå, ferskeste først.

        Linjer som ikke lar seg slå opp (flere linjer for samme posisjon,
        uleselig åpningstid, åpnet for mer enn
        `orphan_close.max_lookback_days` siden) gir én advarsel og prøves
        ikke igjen i denne prosessen.
        """
        if not self._trade_log_path.exists():
            return []
        data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
        held = {s.position_id for s in self._active_states}
        # Linjer per posisjon telles uansett om de er åpne eller lukket:
        # står posisjonen alt på en lukket linje, ville summen fra megler
        # komme i tillegg til det som er ført der.
        line_count: dict[int, int] = {}
        open_lines: dict[int, dict[str, Any]] = {}
        for entry in data.get("entries", []) if isinstance(data, dict) else []:
            position_id = _line_position_id(entry)
            if position_id is None:
                continue
            line_count[position_id] = line_count.get(position_id, 0) + 1
            if entry.get("result") is None:
                open_lines.setdefault(position_id, entry)

        now = datetime.now(timezone.utc)
        max_days = self._config.orphan_close.max_lookback_days
        limit = now - timedelta(days=max_days)
        lookups: list[_OrphanLookup] = []
        for position_id, entry in open_lines.items():
            if position_id in broker_ids or position_id in held or position_id in self._orphan_done:
                continue
            sig = entry["signal"]
            opened = _parse_log_ts(entry.get("timestamp"))
            if line_count[position_id] > 1:
                problem = (
                    f"{line_count[position_id]} linjer i loggen for samme posisjon "
                    "(slå dem sammen med scripts/merge_duplicate_log_entries.py først)"
                )
            elif opened is None:
                problem = "uleselig åpningstid"
            elif opened < limit:
                problem = (
                    f"åpnet {opened:%Y-%m-%d}, mer enn {max_days} dager siden "
                    "(orphan_close.max_lookback_days)"
                )
            else:
                reconciled = bool(sig.get("reconciled"))
                # Reconcile-linjer har adopsjonstid som timestamp: åpnings-
                # dealen ligger før den, så det letes helt til taket.
                start = min(opened - _DEAL_LOOKUP_OPEN_MARGIN, now - timedelta(minutes=1))
                floor = limit if reconciled else max(limit, start)
                lookups.append(
                    _OrphanLookup(position_id, str(sig.get("id") or ""), floor, reconciled)
                )
                continue
            log.warning(
                "[ORPHAN-CLOSE] %s pos #%s — står åpen i loggen uten posisjon hos megler, "
                "men slås ikke opp: %s. Rett med scripts/backfill_lost_close_pnl.py "
                "--position-ids %s.",
                sig.get("id"),
                position_id,
                problem,
                position_id,
            )
            self._finish_orphan(position_id)
        # Posisjoner megler ikke svarte for sist går bakerst, så én som
        # alltid feiler ikke sperrer for resten. Ellers ferskeste først:
        # færrest vinduer, og pause/cooldown for den haster mest.
        lookups.sort(
            key=lambda job: (
                self._orphan_failures.get(job.position_id, 0),
                -job.floor.timestamp(),
            )
        )
        return lookups

    def _finish_orphan(self, position_id: int) -> None:
        """Posisjonen slås ikke opp igjen i denne prosessen.

        Så boten lukkingen selv, men uten å få meglerens beløp, føres det den
        vet: daglig tap og loss-cooldown skal ikke vente på en omstart.
        """
        self._orphan_done.add(position_id)
        left = self._left_open.pop(position_id, None)
        if left is not None:
            self._log_trade_closed(
                left.state, left.reason, left.close_price, real_complete=left.real_complete
            )

    def _next_orphan_lookup(self, queue: list[_OrphanLookup]) -> None:
        """Start oppslaget for neste posisjon i køen, eller avslutt runden."""
        if queue:
            self._request_orphan_deals(queue.pop(0), queue, to_dt=datetime.now(timezone.utc))

    def _request_orphan_deals(
        self, job: _OrphanLookup, queue: list[_OrphanLookup], *, to_dt: datetime
    ) -> None:
        """Be om posisjonens deals i ett vindu (≤ 6 dager) som slutter i
        `to_dt`. Samme vandring bakover som lost-close."""
        from_dt = max(job.floor, to_dt - _DEAL_LOOKUP_WINDOW)
        # Settes før kallet: klienten kan svare med det samme (None uten
        # forbindelse), og svaret skal da finne sitt eget oppslag.
        receipt = object()
        self._orphan_pending = (receipt, job, datetime.now(timezone.utc))
        try:
            self._client.request_position_deals(
                job.position_id,
                int(from_dt.timestamp() * 1000),
                int(to_dt.timestamp() * 1000),
                lambda _pid, deals: self._on_orphan_deals(
                    receipt, job, queue, deals, from_dt=from_dt
                ),
            )
        except Exception as exc:
            log.warning(
                "[ORPHAN-CLOSE] %s pos #%s — deal-oppslag kunne ikke sendes: %s",
                job.signal_id,
                job.position_id,
                exc,
            )
            if self._orphan_pending is not None and self._orphan_pending[0] is receipt:
                self._orphan_pending = None
                self._orphan_lookup_failed(job)

    def _on_orphan_deals(
        self,
        receipt: object,
        job: _OrphanLookup,
        queue: list[_OrphanLookup],
        deals: list[Any] | None,
        *,
        from_dt: datetime,
    ) -> None:
        """Svar på ett vindu: bokfør, les neste vindu bakover, eller gi opp.

        Kalles fra reactor-tråden. Ingenting skal slippe ut herfra, og køen
        skal alltid enten gå videre eller frigis.
        """
        if self._orphan_pending is None or self._orphan_pending[0] is not receipt:
            return  # svar på et oppslag som alt er avsluttet (regnet som tapt)
        self._orphan_pending = None
        if deals is None:
            # Sendefeil, timeout eller feilsvar — trolig forbindelsen.
            # Resten av køen venter til neste reconcile.
            self._orphan_lookup_failed(job)
            return
        read_more = False
        try:
            if not self._config.orphan_close.enabled:
                return  # slått av mens runden gikk (SIGHUP): resten av køen droppes
            for deal in deals:
                owner = _as_int(getattr(deal, "positionId", 0))
                if owner and owner != job.position_id:
                    continue  # en annen posisjons deal skal aldri inn i summen
                job.deals[_as_int(getattr(deal, "dealId", 0)) or id(deal)] = deal
            opened, closed = _deal_volumes(list(job.deals.values()))
            if closed > 0 and opened == closed:
                # Lukket volum = åpnet volum: deal-lista dekker hele
                # posisjonens liv, og summen er fasit.
                self._book_orphan_close(job)
            elif from_dt > job.floor:
                read_more = True
            else:
                self._warn_orphan_unresolved(job, opened, closed)
        except Exception as exc:
            log.warning(
                "[ORPHAN-CLOSE] %s pos #%s — behandling av deals feilet: %s. Sjekk linja i "
                "loggen; rett eventuelt med scripts/backfill_lost_close_pnl.py --position-ids %s.",
                job.signal_id,
                job.position_id,
                exc,
                job.position_id,
            )
        if read_more:
            self._request_orphan_deals(job, queue, to_dt=from_dt)
            return
        self._finish_orphan(job.position_id)
        self._next_orphan_lookup(queue)

    def _orphan_lookup_failed(self, job: _OrphanLookup) -> None:
        """Megler svarte ikke. Tell forsøket; gi opp for denne prosessen
        når taket er nådd."""
        attempts = self._orphan_failures.get(job.position_id, 0) + 1
        self._orphan_failures[job.position_id] = attempts
        max_attempts = self._config.orphan_close.max_lookup_attempts
        if attempts < max_attempts:
            log.warning(
                "[ORPHAN-CLOSE] %s pos #%s — fikk ikke deal-historikk fra cTrader "
                "(forsøk %d av %d). Prøver igjen ved neste reconcile.",
                job.signal_id,
                job.position_id,
                attempts,
                max_attempts,
            )
            return
        log.warning(
            "[ORPHAN-CLOSE] %s pos #%s — fikk ikke deal-historikk fra cTrader "
            "(forsøk %d av %d). Gir opp i denne prosessen; linja står åpen. Rett med "
            "scripts/backfill_lost_close_pnl.py --position-ids %s.",
            job.signal_id,
            job.position_id,
            attempts,
            max_attempts,
            job.position_id,
        )
        self._finish_orphan(job.position_id)

    def _warn_orphan_unresolved(self, job: _OrphanLookup, opened: int, closed: int) -> None:
        """Hele tidsrommet er lest uten en lukking som lar seg kontrollere.
        Linja står åpen — det gjettes ikke."""
        if closed <= 0:
            why = "ingen closing-deal funnet"
        elif opened <= 0:
            why = "closing-deal funnet, men ikke åpnings-dealen"
            if job.reconciled:
                why += " (reconcile-linje: loggens tid er adopsjonstiden)"
        else:
            why = f"lukket volum {closed} er ulikt åpnet volum {opened}"
        log.warning(
            "[ORPHAN-CLOSE] %s pos #%s — %s siden %s. Ikke bokført; linja står åpen. "
            "Rett med scripts/backfill_lost_close_pnl.py --position-ids %s.",
            job.signal_id,
            job.position_id,
            why,
            job.floor.strftime("%Y-%m-%d %H:%M UTC"),
            job.position_id,
        )

    def _book_orphan_close(self, job: _OrphanLookup) -> None:
        """Før posisjonens ekte lukking inn på den åpne linja, og kjør
        bivirkningene en vanlig lukking har: re-entry-pause fra ekte
        lukketid, loss-cooldown ved tap, og daglig tap når megleren lukket
        i dag (UTC)."""
        closes = sorted(
            (d for d in job.deals.values() if d.HasField("closePositionDetail")),
            key=lambda d: (
                _as_int(getattr(d, "executionTimestamp", 0)),
                _as_int(getattr(d, "dealId", 0)),
            ),
        )
        gross = swap = commission = 0.0
        for deal in closes:
            g, s, c = _close_deal_amounts(deal)
            gross, swap, commission = gross + g, swap + s, commission + c
        total = round(gross + swap + commission, 2)
        last = closes[-1]
        exec_price = _as_float(getattr(last, "executionPrice", 0))
        exec_ms = _as_int(getattr(last, "executionTimestamp", 0))
        if exec_ms <= 0:
            raise ValueError("closing-deal uten tidspunkt")
        closed_at = datetime.fromtimestamp(exec_ms / 1000, tz=timezone.utc)

        # Les loggen på nytt: oppslaget kan ha tatt minutter. Posisjonen skal
        # fortsatt stå på nøyaktig én linje, og den skal være åpen.
        data = json.loads(self._trade_log_path.read_text(encoding="utf-8"))
        lines = [e for e in data.get("entries", []) if _line_position_id(e) == job.position_id]
        if len(lines) != 1 or lines[0].get("result") is not None:
            log.info(
                "[ORPHAN-CLOSE] %s pos #%s — linja er endret siden reconcile "
                "(ikke lenger én åpen linje for posisjonen). Ingenting ført.",
                job.signal_id,
                job.position_id,
            )
            return
        entry = lines[0]
        sig = entry["signal"]
        instrument = str(sig.get("instrument") or "")
        state = TradeState(
            signal_id=str(sig.get("id") or ""),
            position_id=job.position_id,
            phase=TradePhase.CLOSED,
            entry_price=_as_float(sig.get("entry")),
            stop_price=_as_float(sig.get("stop")),
            t1_price=_as_float(sig.get("t1")),
            direction=str(sig.get("direction") or "").lower(),
            instrument=instrument,
            symbol_id=_as_int(self._client.symbol_map.get(instrument, 0)),
        )

        prior = entry.get("pnl")
        pnl: dict[str, Any] = dict(prior) if isinstance(prior, dict) else {}
        pnl.pop("pnl_real_partial", None)
        # Kurs og pips fra siste closing-deal. Uten symbolets desimaler er
        # pip-størrelsen ukjent — da utelates pips heller enn å gjettes.
        geometry = (
            self._calc_pnl(state, exec_price)
            if exec_price and state.symbol_id in self._client.symbol_price_digits
            else {}
        )
        if geometry:
            pnl["close_price"] = geometry["close_price"]
            pnl["pips"] = geometry["pips"]
        else:
            pnl.pop("pips", None)
            if exec_price:
                pnl["close_price"] = round(exec_price, _LOG_PRICE_DECIMALS)
        account_ccy = (self._config.sizing.account_currency or "USD").upper()
        pnl["pnl_usd"] = total
        pnl["pnl_real"] = True
        pnl["pnl_ccy"] = account_ccy
        pnl["gross_profit"] = round(gross, 2)
        pnl["swap"] = round(swap, 2)
        pnl["commission"] = round(commission, 2)
        pnl["backfilled"] = True
        # Daglig tap telles på dagen megleren lukket: et tap fra en
        # tidligere UTC-dato skal ikke låse dagens handel.
        loss = abs(total) if total < 0 else 0.0
        counted = loss if self._is_today_utc(exec_ms) else 0.0
        pnl["daily_loss_added"] = counted
        seen = self._left_open.pop(job.position_id, None)
        # «lost-close» er bare at meldingen uteble. Årsaken leses av kursen.
        reason = seen.reason if seen else "lost-close"
        if reason == "lost-close":
            reason = self._classify_server_close(seen.state if seen else state, exec_price)
        result = _close_result(reason, total)
        entry["pnl"] = pnl
        entry["result"] = result
        entry["exit_reason"] = reason
        entry["closed_at"] = closed_at.strftime(_LOG_TS_FORMAT)
        data["last_updated"] = datetime.now(timezone.utc).strftime(_LOG_TS_FORMAT)
        # Som i `_log_trade_closed`: skrivefeil skal ikke hoppe over
        # sikkerhetsnettene under.
        try:
            self._atomic_write_json(data)
        except OSError as exc:
            log.error(
                "[ORPHAN-CLOSE] %s pos #%s — ekte lukking (%s, %+.2f %s) IKKE skrevet til "
                "logg: %s. Linja står åpen; rett med scripts/backfill_lost_close_pnl.py "
                "--position-ids %s.",
                state.signal_id,
                job.position_id,
                reason,
                total,
                account_ccy,
                exc,
                job.position_id,
            )
        log.info(
            "[ORPHAN-CLOSE] %s pos #%s — %s. Ekte deal: "
            "%s @ %.5f, %+.2f %s (%d closing-deal(s)). Lukket %s.",
            state.signal_id,
            job.position_id,
            "boten manglet beløpet for et salg"
            if seen
            else "lukket hos megler uten at boten så det",
            reason,
            exec_price,
            total,
            account_ccy,
            len(closes),
            entry["closed_at"],
        )
        self._entry.record_exit(state.instrument, state.direction, closed_at=closed_at)
        if result == "loss" and state.signal_id and self._loss_cooldown_applies(closed_at):
            self._entry.record_lost_signal(state.signal_id, state.entry_price)
        if counted > 0:
            self._safety.add_loss(counted)
            log.info("[DAGLIG TAP] Akkumulert: %.0f %s", self._safety.daily_loss, account_ccy)
        elif loss > 0:
            log.info(
                "[DAGLIG TAP] Tapet på pos #%s ble tatt %s — telles ikke i dagens teller.",
                job.position_id,
                closed_at.strftime("%Y-%m-%d"),
            )

    def _loss_cooldown_applies(self, closed_at: datetime) -> bool:
        """Samme aldersregel som EntryEngine bruker når tap lastes fra
        loggen ved oppstart: et tap som er for gammelt til å lastes da,
        registreres heller ikke nå."""
        cfg = self._config.cooldown
        if not cfg.permanent_after_loss:
            max_age_h = float(cfg.loss_ttl_hours)
        elif cfg.loss_level_max_age_days > 0:
            max_age_h = cfg.loss_level_max_age_days * 24.0
        else:
            return True
        age_h = (datetime.now(timezone.utc) - closed_at).total_seconds() / 3600.0
        return age_h < max_age_h

    # ─────────────────────────────────────────────────────────
    # Reconcile
    # ─────────────────────────────────────────────────────────

    def _log_broker_divergence(self, state: TradeState, pos: Any) -> None:
        """Si fra i klartekst når meglerens SL/TP avviker fra botens tilstand.

        Bare en logglinje — ingen amend og ingen endring av tilstand.
        Avviste eller tapte stoppendringer er ellers usynlige. For resten
        etter T1 brukes `_secure_rest_after_t1`, som også retter dem: 22. des
        2026 (SILVER #17806440) sto botens stopp på 42,218, mens megleren
        fortsatt hadde 42,329. Sammenligner stopLoss og, før T1,
        takeProfit. Avvik på mer enn ett pris-steg logges én gang per
        posisjon, felt og megler-verdi.

        WARNING når megleren har svakere vern enn boten tror (løsere eller
        ingen stopp, annen eller ingen TP). INFO når meglerens stopp er
        strammere — det er normalt etter en frakobling, når megleren har
        trailet videre uten at boten fikk hendelsene.
        """
        try:
            if state.position_id is None:
                return
            digits = _as_int(self._client.symbol_price_digits.get(state.symbol_id, 5))
            step = 10**-digits
            checks = [("stopLoss", _as_float(getattr(pos, "stopLoss", 0)), _bot_stop(state))]
            if not state.t1_price_reached:
                checks.append(
                    ("takeProfit", _as_float(getattr(pos, "takeProfit", 0)), state.t1_price or 0.0)
                )
            for field, broker, bot in checks:
                key = (state.position_id, field, broker)
                if abs(broker - bot) <= _DIVERGENCE_STEPS * step or key in self._divergence_logged:
                    continue
                self._divergence_logged.add(key)
                tighter = (
                    field == "stopLoss"
                    and broker > 0
                    and bot > 0
                    and (broker < bot if state.direction == "sell" else broker > bot)
                )
                log.log(
                    logging.INFO if tighter else logging.WARNING,
                    "[RECONCILE-AVVIK] %s pos #%s — %s hos megler er %.*f, boten har %.*f%s. "
                    "Ingenting er endret.",
                    state.signal_id,
                    state.position_id,
                    field,
                    digits,
                    broker,
                    digits,
                    bot,
                    " (megleren står strammere)" if tighter else "",
                )
        except Exception as exc:
            log.debug("[RECONCILE-AVVIK] sammenligning feilet for %s: %s", state.signal_id, exc)

    def _close_is_underway(self, position_id: int) -> bool:
        """Har boten nettopp bedt megler lukke hele posisjonen?

        Da er staten borte og linja i loggen ført. At posisjonen fortsatt står
        i meglerens liste, betyr bare at lukkingen ikke er utført ennå. Tas den
        over på nytt, føres den samme handelen to ganger. Kommer det ikke noe
        svar innen fristen, er den ikke lukket, og neste avstemming tar over.
        """
        sent_at = self._close_sent.get(position_id)
        limit = timedelta(seconds=self._config.entry_guard.unanswered_order_sec)
        return sent_at is not None and datetime.now(timezone.utc) - sent_at < limit

    def _secure_rest_after_t1(self, state: TradeState, pos: Any) -> bool:
        """Sørg for at megleren har stoppen boten ga resten etter T1.

        Stoppen og trailingen sendes i samme øyeblikk som T1-salget. 22. des
        2026 (SILVER #17806440) slo de aldri inn: resten sto med den gamle
        stoppen og det gamle målet, og målet lukket den fem minutter senere.
        `pos` er det megleren sier den har nå. Mangler stoppen, eller står
        målet igjen, sendes stoppen på nytt, og boten kontrollerer forsøket.
        Har kursen alt passert den, ville megleren avvist den. Da lukkes
        resten, som stoppen ville gjort.

        Stoppen kan være på plass uten trailing: den sto der fra før da
        endringen ble avvist, eller T1 ble solgt for hånd. Svarer megleren at
        den ikke trailer, sendes stoppen derfor på nytt, inntil
        `trailing_attempts` ganger. Så godtas svaret, for det har vært feil før
        (`_says_trailing`), og hver sending kan korte avstanden. Svarer den ja
        og senere nei, begynner det på nytt.

        Returnerer False når det ikke er en rest etter T1: før T1, og når T1
        er ukjent eller ikke finnes (MAKRO). Der kan stoppen være flyttet for
        hånd, og avstemmingen sender ingenting (`_confirm_trailed_stop`).
        """
        if state.position_id is None or not _is_rest_after_t1(state):
            return False
        try:
            cfg = self._config.t1_check
            digits = _as_int(self._client.symbol_price_digits.get(state.symbol_id, 5))
            broker_stop = _as_float(getattr(pos, "stopLoss", 0))
            target = _as_float(getattr(pos, "takeProfit", 0))
            self._adopt_tighter_stop(state, broker_stop)
            stop = self._round_price(state.symbol_id, _bot_stop(state))
            if not stop:
                return False
            has_stop = abs(broker_stop - stop) <= _DIVERGENCE_STEPS * 10**-digits
            trailing = _says_trailing(pos)
            asked_enough = state.trailing_settled or state.stop_attempts >= cfg.trailing_attempts
            if has_stop and target <= 0 and (trailing or asked_enough):
                if not state.stop_confirmed:
                    log.info(
                        "[T1-STOPP] %s pos #%s — megler har stoppen %.*f og ikke noe mål "
                        "(trailing ifølge megler: %s).",
                        state.signal_id,
                        state.position_id,
                        digits,
                        stop,
                        _yes_no(trailing),
                    )
                state.stop_confirmed = True
                state.stop_attempts = 0
                state.trailing_settled = not trailing
                return True
            state.stop_confirmed = False
            # Har megleren mer enn boten regner med, er T1-salget ikke utført
            # ennå, og en lukking oppå det kan bli avvist.
            sale_pending = _as_int(pos.tradeData.volume) > state.remaining_volume
            if (
                not has_stop
                and not sale_pending
                and self._price_has_passed(state, stop)
                and self._client.quote_age_sec(state.symbol_id) <= cfg.max_quote_age_sec
            ):
                price = self._exit_quote(state)
                log.warning(
                    "[T1-STOPP] %s pos #%s — kursen %.*f har passert stoppen %.*f, som megler "
                    "ikke har (den har %.*f). Lukker resten.",
                    state.signal_id,
                    state.position_id,
                    digits,
                    price,
                    digits,
                    stop,
                    digits,
                    broker_stop,
                )
                if self._close_all(state, price, "SL-BREACH") and state in self._active_states:
                    self._active_states.remove(state)
                return True
            sent = self._client.amend_sl_tp(
                position_id=state.position_id, stop_loss=stop, trailing_stop_loss=True
            )
            if sent is not None:
                state.stop_attempts += 1
            log.warning(
                "[T1-STOPP] %s pos #%s — megler har stopp %.*f, mål %.*f og trailing: %s. Resten "
                "skal ha stopp %.*f med trailing og uten mål. %s.",
                state.signal_id,
                state.position_id,
                digits,
                broker_stop,
                digits,
                target,
                _yes_no(trailing),
                digits,
                stop,
                f"Sendt på nytt (forsøk {state.stop_attempts})"
                if sent is not None
                else "Kunne ikke sendes nå",
            )
            if sent is not None and state.stop_attempts < cfg.max_attempts:
                self._client.send_reconcile_in(cfg.delay_sec)
        except Exception:
            log.exception("[T1-STOPP] %s — kontrollen feilet", state.signal_id)
        return True

    def _confirm_trailed_stop(self, state: TradeState, pos: Any) -> None:
        """Har megleren stoppen og målet til en posisjon boten trailer uten at
        T1 er solgt: en SCALP der tiden er ute, eller en med ukjent T1?

        Her sendes ingenting. Mangler noe, sender neste candle det på nytt.
        Svarer megleren at den ikke trailer, holdes bekreftelsen igjen bare én
        gang på rad. Svaret har vært feil før (`_says_trailing`), og ellers
        ville stoppen blitt sendt på hver candle.
        """
        if (state.horizon or "").upper() == "MAKRO":
            return  # trailes av megleren alene
        trailing = _says_trailing(pos)
        if state.trail_level is None and not trailing:
            # Ikke trailet ennå, eller slått av for hånd rett etter en omstart.
            state.stop_confirmed = False
            return
        digits = _as_int(self._client.symbol_price_digits.get(state.symbol_id, 5))
        slack = _DIVERGENCE_STEPS * 10**-digits
        broker_stop = _as_float(getattr(pos, "stopLoss", 0))
        broker_target = _as_float(getattr(pos, "takeProfit", 0))
        self._adopt_tighter_stop(state, broker_stop)
        state.stop_confirmed = (
            abs(broker_stop - _bot_stop(state)) <= slack
            and abs(broker_target - state.t1_price) <= slack  # 0 når T1 er ukjent
            and (trailing or state.trailing_settled)
        )
        state.trailing_settled = not trailing

    def _adopt_tighter_stop(self, state: TradeState, broker_stop: float) -> None:
        """Har megleren trailet videre mens boten var frakoblet, eller er
        stoppen strammet for hånd, gjelder den stoppen. Neste candle ville
        ellers løsnet den."""
        digits = _as_int(self._client.symbol_price_digits.get(state.symbol_id, 5))
        known = _bot_stop(state)
        state.stop_price = _tighter_stop(state.direction, state.stop_price, broker_stop)
        if abs(_bot_stop(state) - known) > _DIVERGENCE_STEPS * 10**-digits:
            log.info(
                "[RECONCILE] %s pos #%s — megler har strammere stopp (%.*f) enn boten visste om "
                "(%.*f). Boten bruker meglerens.",
                state.signal_id,
                state.position_id,
                digits,
                broker_stop,
                digits,
                known,
            )

    @staticmethod
    def _adopt_smaller_volume(state: TradeState, pos: Any) -> None:
        """Har megleren mindre igjen enn boten tror, gjelder meglerens tall.

        Det skjer når noe er solgt for hånd uten at boten fikk beskjed. Ellers
        ber den senere om å lukke mer enn som finnes. Beløpet for salget
        mangler fortsatt, og hentes fra megler når resten er lukket
        (`_leave_result_to_broker`). Har megleren mer, er et salg underveis.
        """
        left = _as_int(pos.tradeData.volume)
        if not 0 < left < state.remaining_volume:
            return
        log.warning(
            "[RECONCILE-AVVIK] %s pos #%s — megler har volum %d igjen, boten trodde %d. "
            "Boten bruker meglerens tall.",
            state.signal_id,
            state.position_id,
            left,
            state.remaining_volume,
        )
        state.remaining_volume = left

    def on_reconcile(self, res: Any) -> None:
        """Ta over åpne SE-posisjoner ved oppstart.
        Portert fra `trading_bot.py:_on_reconcile` (2235-2298).

        Kalles også periodisk. Rekkefølge: fjern states uten megler-
        posisjon (lost-close), frigjør ordre som aldri fikk svar, ta over
        posisjoner boten ikke styrer, og til slutt bokfør logg-linjer
        megleren lukket mens prosessen var nede
        (`_book_orphan_log_entries`). For en rest etter T1 kan den også sende
        stoppen på nytt eller lukke resten (`_secure_rest_after_t1`)."""
        log.info("[RECONCILE] %d åpne posisjoner funnet.", len(res.position))
        self._prune_states_missing_at_broker(res)
        self._release_unanswered_orders(res)
        for pos in res.position:
            label = pos.tradeData.label if pos.HasField("tradeData") else ""
            log.info("  → #%s %s", pos.positionId, label)
            if not label.startswith("SE-"):
                continue
            sym_id = pos.tradeData.symbolId if pos.HasField("tradeData") else None
            if not sym_id:
                continue
            managed = next(
                (s for s in self._active_states if s.position_id == pos.positionId), None
            )
            if managed is not None:
                # Styres allerede: ikke ta over på nytt. Resten etter T1 skal
                # ha stoppen boten ga den. For andre sendes ingenting herfra.
                self._adopt_smaller_volume(managed, pos)
                if not self._secure_rest_after_t1(managed, pos):
                    self._confirm_trailed_stop(managed, pos)
                    self._log_broker_divergence(managed, pos)
                continue
            if self._close_is_underway(pos.positionId):
                log.info("[RECONCILE] #%s er under lukking og tas ikke over.", pos.positionId)
                continue

            direction = "sell" if pos.tradeData.tradeSide == 2 else "buy"
            stop = pos.stopLoss if pos.stopLoss else 0.0
            tp = pos.takeProfit if pos.takeProfit else 0.0
            entry = pos.price if pos.price else 0.0
            has_tp = tp > 0.0
            vol = pos.tradeData.volume if pos.HasField("tradeData") else 0

            # Slå opp original signal-meta fra signal_log.json. Reconcile
            # via cTrader-protokollen rapporterer kun pos-nivå-felt
            # (stopLoss, takeProfit, price, volume) — ikke horizon/grade
            # eller original t1 hvis TP ble fjernet på serveren. Uten
            # signal_log-oppslag faller state.horizon til SWING-default
            # (state.py:65), som blant annet betyr at MAKRO-posisjoner
            # mister sin trailing-from-entry-policy (entry.py:752–765).
            line = self._lookup_log_line(signal_id=label[3:], position_id=pos.positionId)
            sig_log = line["signal"] if line is not None else None
            # Ordren er vår, men fill-meldingen nådde aldri en ventende state.
            # Da har loggen ingen linje for posisjonen, og oppslaget over
            # faller tilbake på en tidligere handel med samme signal-id.
            # Staten som ble fjernet har de riktige verdiene. Finnes den ikke
            # (omstart), gjelder horisonten fortsatt — signal-id er fast per
            # horisont — men T1 hører til den gamle handelen.
            sent = self._orders_without_state.pop(label[3:], None)
            if sent is not None:
                line = None
                sig_log = {
                    "horizon": sent.horizon,
                    "t1": sent.t1_price,
                    "atr": sent.atr_d1,
                    "trail_atr_mult": signal_trail_mult(sent.horizon_config, sent.instrument),
                }
            elif sig_log is not None and not _same_position(sig_log, pos.positionId):
                line = None
                sig_log = {**sig_log, "t1": None}
            horizon_known = bool(sig_log and sig_log.get("horizon"))
            log_horizon = (sig_log.get("horizon") if sig_log else None) or "SWING"
            log_horizon = str(log_horizon).upper()
            log_t1 = 0.0
            log_atr = 0.0
            log_trail = 0.0
            if sig_log is not None:
                log_trail = _as_float(sig_log.get("trail_atr_mult"))
                try:
                    log_t1 = float(sig_log.get("t1") or 0.0)
                except (TypeError, ValueError):
                    log_t1 = 0.0
                try:
                    log_atr = float(sig_log.get("atr") or 0.0)
                except (TypeError, ValueError):
                    log_atr = 0.0
            is_makro = log_horizon == "MAKRO"
            is_long_horizon = log_horizon in ("SWING", "MAKRO")

            # MAKRO har ingen T1 by design (entry.py:749) — trail er aktiv
            # fra entry. Ved restart må vi reprodusere trail_active=True.
            # SCALP/SWING der T1 er solgt: resten går videre med trailing og
            # uten mål. At målet mangler hos megler beviser det ikke alene
            # (det kan være mistet), og at det står der motbeviser det ikke
            # (amenden som fjerner det kan være avvist) — se `_sold_earlier`.
            # SCALP/SWING med has_tp=True: T1-grenen virker normalt.
            # SCALP/SWING med has_tp=False og log_t1>0: TP ble mistet
            # (typisk amend-feil) — vi forsøker å gjenopprette TP via
            # amend nedenfor, og holder t1_price_reached=False.
            # SCALP/SWING uten kjent TP og uten log_t1: aktiver trail som
            # nød-exit; ellers står posisjonen kun på hard SL.
            sold = (
                self._sold_earlier(
                    line,
                    volume=vol,
                    symbol_id=sym_id,
                    target_gone=not is_makro and not has_tp and log_t1 > 0,
                )
                if line is not None
                else _SoldEarlier(t1=False, opened=vol, booked=0, pnl=0.0, stop=0.0)
            )
            t1_sold = sold.t1 and not is_makro

            state = TradeState(
                signal_id=label[3:],
                position_id=pos.positionId,
                phase=TradePhase.IN_TRADE,
                entry_price=entry,
                stop_price=stop,
                t1_price=self._round_price(sym_id, log_t1) if t1_sold and not has_tp else tp,
                full_volume=sold.opened,
                remaining_volume=vol,
                booked_volume=sold.booked,
                direction=direction,
                symbol_id=sym_id,
                expiry_candles=32,
                horizon=log_horizon,
                t1_hit=t1_sold or not has_tp,
                t1_price_reached=t1_sold or not has_tp,
                trail_active=is_makro or t1_sold,
                atr_d1=log_atr,
            )
            if sold.booked:
                state._real_pnl = sold.pnl  # type: ignore[attr-defined]
            instr_name = next(
                (k for k, v in self._client.symbol_map.items() if v == sym_id),
                label[3:].split("-")[0],
            )
            state.instrument = instr_name
            if log_trail > 0:
                state.horizon_config = {
                    "exit_trail_atr_mult": {get_group_name(instr_name): log_trail}
                }
            state.reconciled = True
            state.reconciled_sl = stop
            state.reconciled_tp = tp

            self._active_states.append(state)
            tp_str = "T1=solgt" if t1_sold else f"T1={tp:.5f}" if has_tp else "T1=ukjent"
            log.info(
                "[RECONCILE] Tok over posisjon %s #%d %s @ %.5f SL=%.5f %s "
                "horisont=%s trail_active=%s (trailing ifølge megler: %s)",
                label,
                pos.positionId,
                direction,
                entry,
                stop,
                tp_str,
                log_horizon,
                state.trail_active,
                _yes_no(_says_trailing(pos)),
            )
            if t1_sold:
                log.info(
                    "[RECONCILE-T1] %s — T1 er alt solgt. Resten (%d av %d) går videre med "
                    "trailing, uten mål. %s",
                    state.signal_id,
                    vol,
                    sold.opened,
                    f"Ført så langt: {sold.pnl:+.2f}."
                    if sold.opened == vol + sold.booked
                    else "Boten mangler beløpet for et salg; det hentes fra megler når resten er "
                    "lukket.",
                )
            # Hvis SL=0 på server, prøv gjenopprette fra signal_log.json
            # før vi setter staten i "managed"-modus. Bot restarter ofte;
            # tidligere INVALID_REQUEST-amend kan ha latt posisjonen ligge
            # ubeskyttet — vi skal aldri slette eksisterende SL ved restart,
            # men vi må SETTE en hvis serveren mangler den.
            if state.stop_price <= 0:
                self._restore_reconciled_levels(state, sent=sent)
            # Resten etter T1 beholder stoppen den fikk ved salget. Har megleren
            # en løsere (endringen ble avvist, som 22. des 2026), får den denne
            # under (`_secure_rest_after_t1`).
            if t1_sold:
                state.stop_price = _tighter_stop(direction, state.stop_price, sold.stop)

            # Gjenopprett TP når server-TP er borte men signal_log har
            # original t1 > 0 (typisk SCALP/SWING der TP-amend feilet).
            # MAKRO hopper over — den hadde aldri TP by design.
            # Sjekk state.t1_price (ikke has_tp): hvis _restore_reconciled_
            # levels nettopp restorerte TP, skal vi ikke amende på nytt.
            if (
                not is_makro
                and state.t1_price <= 0
                and log_t1 > 0
                and state.stop_price > 0
                and state.position_id is not None
                and state.symbol_id is not None
            ):
                tp_rounded = self._round_price(state.symbol_id, log_t1)
                sl_rounded = self._round_price(state.symbol_id, state.stop_price)
                try:
                    self._client.amend_sl_tp(
                        position_id=state.position_id,
                        stop_loss=sl_rounded,
                        take_profit=tp_rounded,
                    )
                    state.t1_price = tp_rounded
                    state.reconciled_tp = tp_rounded
                    state.t1_hit = False
                    state.t1_price_reached = False
                    log.info(
                        "[RECONCILE-TP] %s — TP=%.5f gjenopprettet fra signal_log (amend sendt).",
                        state.signal_id,
                        tp_rounded,
                    )
                except Exception as exc:
                    log.warning(
                        "[RECONCILE-TP] %s — amend feilet: %s. Aktiverer trail som nød-exit.",
                        state.signal_id,
                        exc,
                    )
                    state.trail_active = True

            # Aktiver trail som nød-exit for posisjoner uten T1 (verken
            # på server eller i log) og som ikke er MAKRO. Ellers står
            # de kun på hard SL — ingen progressiv beskyttelse.
            elif not state.trail_active and state.t1_price <= 0 and log_t1 <= 0:
                state.trail_active = True
                log.info(
                    "[RECONCILE-TRAIL] %s — ingen T1 (server eller log). "
                    "Aktiverer trail som nød-exit på hard SL.",
                    state.signal_id,
                )

            # SWING+MAKRO ekskluderes fra timeout/EMA9-exit i exit-loop
            # (linjer som sjekker `not is_long_horizon`). Sett `expiry`
            # passende for å hindre at noen kant-case-grein utløser
            # tids-stopp på SWING/MAKRO. SCALP beholder default 32.
            if is_long_horizon:
                state.expiry_candles = 9999

            self._log_reconcile_opened(state, horizon_known=horizon_known, sent=sent)
            if not self._secure_rest_after_t1(state, pos):
                self._confirm_trailed_stop(state, pos)

        self._book_orphan_log_entries(res)


# ─────────────────────────────────────────────────────────────
# Hjelpere for foreldreløse logg-linjer og megler-avvik
# ─────────────────────────────────────────────────────────────

# Kurs i loggen når symbolets desimaler er ukjente: som entry/stop/t1.
_LOG_PRICE_DECIMALS = 5
# [RECONCILE-AVVIK] gjelder avvik på «mer enn ett pris-steg». Halvt steg
# ekstra tar avrunding: boten sender avrundede nivåer, megleren svarer
# med flyttall.
_DIVERGENCE_STEPS = 1.5


class _SoldEarlier(NamedTuple):
    """Salg fra en posisjon før prosessen tok den over (`_sold_earlier`)."""

    t1: bool  # T1 er solgt
    opened: int  # volumet linja i loggen gjelder
    booked: int  # solgt volum boten har beløpet for
    pnl: float  # det beløpet, i kontovaluta
    stop: float  # stoppen boten ga resten da T1 ble solgt (0 = ukjent)


class _LeftOpen(NamedTuple):
    """Argumentene til `_log_trade_closed` for en lukking som venter på
    meglerens beløp."""

    state: TradeState
    reason: str
    close_price: float
    real_complete: bool


class _OrphanLookup:
    """Deal-oppslaget for én foreldreløs logg-linje.

    `floor` er hvor langt tilbake det letes. `deals` samler alt megleren
    har svart så langt (deal-id → deal), på tvers av vinduer.
    """

    __slots__ = ("deals", "floor", "position_id", "reconciled", "signal_id")

    def __init__(self, position_id: int, signal_id: str, floor: datetime, reconciled: bool) -> None:
        self.position_id = position_id
        self.signal_id = signal_id
        self.floor = floor
        self.reconciled = reconciled
        self.deals: dict[int, Any] = {}


def _line_position_id(entry: Any) -> int | None:
    """position_id for en logg-linje (åpen eller lukket), ellers None."""
    if not isinstance(entry, dict):
        return None
    sig = entry.get("signal")
    if not isinstance(sig, dict):
        return None
    position_id = sig.get("position_id")
    if isinstance(position_id, bool) or not isinstance(position_id, int):
        return None
    return position_id


def _same_position(sig: dict[str, Any], position_id: int) -> bool:
    """Gjelder logg-linjas signal denne posisjonen? Linjer uten position_id
    (eldre, eller ikke logget ved åpning) godtas på signal-id alene."""
    logged = sig.get("position_id")
    return logged is None or logged == position_id


def _deal_volumes(deals: list[Any]) -> tuple[int, int]:
    """(åpnet, lukket) volum i en posisjons deal-liste.

    Samme regnestykke som scripts/backfill_lost_close_pnl.py: åpnet er fylt
    volum på deals uten closePositionDetail (en avvist åpnings-deal har
    fylt volum 0), lukket er fylt volum på closing-deals. Er de like,
    dekker lista hele posisjonens liv. Ellers kan en delvis lukking mangle
    i summen.
    """
    opened = closed = 0
    for deal in deals:
        filled = _as_int(getattr(deal, "filledVolume", 0))
        if deal.HasField("closePositionDetail"):
            closed += filled or _as_int(getattr(deal.closePositionDetail, "closedVolume", 0))
        else:
            opened += filled
    return opened, closed


def _close_result(reason: str, pnl: float) -> str:
    """Vinner eller tap, ut fra summen av alle salgene av posisjonen.

    «SL» er bare hvordan resten ble lukket. Etter T1 ligger stoppen på
    break-even, så T1-salget kan ha gjort handelen til en vinner. GEO-SPIKE og
    KILL er alltid tap, slik at nivået sperres.
    """
    if reason in ("GEO-SPIKE", "KILL"):
        return "loss"
    if pnl > 0:
        return "win"
    return "loss" if pnl < 0 or reason == "SL" else "managed"


def _tighter_stop(direction: str, a: float, b: float) -> float:
    """Den strammeste av to stopper; 0 betyr «ingen»."""
    if not a or not b:
        return a or b
    return max(a, b) if direction == "buy" else min(a, b)


def _has_reached(direction: str, price: float, stop: float) -> bool:
    """Har `price` nådd eller passert stoppen? Nei når en av dem er ukjent (0)."""
    if price <= 0 or stop <= 0:
        return False
    return price >= stop if direction == "sell" else price <= stop


def _says_trailing(pos: Any) -> bool:
    """Sier megleren at den trailer posisjonen? Et ja er til å stole på. I des
    2021 svarte API-et nei også for posisjoner som ble trailet
    (https://community.ctrader.com/forum/connect-api-support/37239/)."""
    return getattr(pos, "trailingStopLoss", False) is True


def _yes_no(answer: bool) -> str:
    return "ja" if answer else "nei"


def _is_rest_after_t1(state: TradeState) -> bool:
    """T1 er solgt, og resten går med trailing og uten mål. Nei når T1 er
    ukjent eller ikke finnes (MAKRO); da er `t1_price` 0."""
    return state.t1_price_reached and state.trail_active and state.t1_price > 0


def _bot_stop(state: TradeState) -> float:
    """Stoppen boten mener megleren har: den strammeste av `stop_price`
    og bot-trailen, samme valg som `_update_trail` sender."""
    return _tighter_stop(state.direction, state.stop_price or 0.0, state.trail_level or 0.0)
