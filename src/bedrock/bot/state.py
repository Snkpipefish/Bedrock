"""Rene data-beholdere for bot-state.

Portert 1:1 fra `~/scalp_edge/trading_bot.py:335-398` per Fase 8-plan
(`docs/migration/bot_refactor.md § 3.5`). Ingen logikk-endring.

- `TradePhase`: enum for fase i trade-lifecycle
- `Candle`: én lukket candle (brukes for 15m/5m/1h)
- `TradeState`: mutable state per åpen trade — eies av `entry`/`exit`
- `CandleBuffer`: rullerende buffer med siste 50 candles + "current" fields

`TradeState` forblir `@dataclass` (ikke Pydantic) i Fase 8. Endring til
Pydantic krever ADR — mutasjon skjer på mange steder i exit-koden og
Pydantic v2 `validate_assignment` vil legge til overhead som ikke trengs
enda.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto


class TradePhase(Enum):
    AWAITING_CONFIRMATION = auto()
    IN_TRADE = auto()
    CLOSED = auto()


@dataclass
class Candle:
    """Representerer én lukket candle (15m/5m/1h)."""

    open: float
    high: float
    low: float
    close: float
    volume: int
    timestamp: datetime


@dataclass
class TradeState:
    """Intern state per åpen trade."""

    signal_id: str
    position_id: int | None = None
    phase: TradePhase = TradePhase.AWAITING_CONFIRMATION
    entry_price: float = 0.0
    t1_price: float = 0.0
    stop_price: float = 0.0
    full_volume: int = 0  # cents/lots × 100
    remaining_volume: int = 0  # etter T1 / 8-candle halvlukk
    # Lukket volum boten har beløpet for (dealene i `_real_pnl`). Er det
    # mindre enn det som faktisk er lukket, skjedde et salg uten at boten
    # så det (`ExitEngine._leave_result_to_broker`).
    booked_volume: int = 0
    t1_hit: bool = False  # første halvlukk gjort (T1 eller 8-candle)
    t1_price_reached: bool = False  # T1-målet faktisk nådd (ekte vinner)
    candles_since_entry: int = 0
    confirmation_candles: int = 0
    expiry_candles: int = 32
    direction: str = "sell"  # "buy" | "sell"
    kill_switch: bool = False
    instrument: str = ""
    symbol_id: int = 0
    # ── Horizon-config (fra signal) ──────────────────────────────
    horizon: str = "SWING"
    grade: str | None = None
    # Score-trace (session 2026-06-12): rå score + horisontens max —
    # logges per trade slik at R-multiple-analyse kan gates på
    # normalisert score (grade viste seg ikke-prediktiv på live-data).
    score: float | None = None
    max_score: float | None = None
    horizon_config: dict = field(default_factory=dict)
    correlation_group: str | None = None
    # ATR(D1) fra setup-generatoren (sig["atr"]). Brukes av weekend-
    # stramming (P2.5) slik at SWING-SL måles i samme enhet som
    # generator-SL, ikke i 1H-ATR (≈ 0.2× D1).
    atr_d1: float = 0.0
    # Reservert når en ordre (MARKET eller LIMIT) er sendt men ikke
    # bekreftet — dup-guard i `_execute_trade_impl`. Skilles fra
    # `order_id` slik at MARKET-states beholder order_id=None og
    # fill-håndteringen kan skille LIMIT (SL/TP på ordren) fra MARKET.
    order_sent: bool = False
    # Når plassen ble reservert (UTC). Reconcile bruker den til å frigjøre
    # ordre som aldri fikk svar (`ExitEngine._release_unanswered_orders`).
    order_sent_at: datetime | None = None
    order_id: int | None = None  # for limit orders (-1 = sendt, venter orderId)
    lots_used: float | None = None  # ønsket lot-størrelse ved entry (før stepVolume)
    risk_pct_used: float | None = None  # risk-% tier brukt (0.25/0.5/1.0)
    # ── Exit-tracking (P3.5 / P3.6) ───────────────────────────────
    peak_progress: float = 0.0  # høyeste urealisert fremgang mot T1 (0–1+)
    trail_level: float | None = None  # nåværende trailing stop-nivå
    trail_active: bool = False  # trailing aktivert (etter T1 eller P5a)
    # Stoppen (den strammeste av `stop_price` og `trail_level`) da 15m-candlen
    # begynte, eller da ordren ble fylt. 0 = ukjent: første candle etter at boten
    # tok over posisjonen. Er stoppen strammet siden, kan bunnen av candlen være
    # eldre enn den (`ExitEngine._effective_close`). Brukes med `close: low`.
    candle_start_stop: float = 0.0
    # Kursen har vært på stoppen (`ExitEngine.check_stops`). Lagres ikke, så
    # etter en omstart teller bare nye kurser.
    stop_touched: bool = False
    # Posisjoner boten trailer: megleren har sagt at den har stoppen (og målet)
    # boten ga den. Da sendes ikke den samme stoppen på nytt.
    stop_confirmed: bool = False
    # Resten etter T1: hvor mange ganger på rad stoppen er sendt på nytt uten
    # at megleren har bekreftet den (`ExitEngine._secure_rest_after_t1`).
    stop_attempts: int = 0
    # Megleren har svart at den ikke trailer. Neste nei godtas, til den svarer
    # ja.
    trailing_settled: bool = False
    reconciled: bool = False  # Overtatt via reconcile (grace period for EMA9)
    # M10: Broker-SL/TP ved reconcile-tidspunkt — brukes til å varsle
    # hvis botens trail/BE-logikk overskriver manuelt satte verdier.
    reconciled_sl: float = 0.0
    reconciled_tp: float = 0.0


@dataclass
class CandleBuffer:
    """Holder de siste N lukkede candles per symbol + "current" under-bygging."""

    candles: deque = field(default_factory=lambda: deque(maxlen=50))
    current_open: float | None = None
    current_high: float | None = None
    current_low: float | None = None
    current_close: float | None = None
    current_ts: int | None = None  # Unix ms
