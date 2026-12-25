"""Tester for `bot.exit`: lukkinger boten gikk glipp av (trinn 2, del B2).

Megleren lukker en posisjon mens bot-prosessen er nede. Linja i signal_log
står da åpen, og ingen state i minnet vet om posisjonen. Etter et
reconcile-svar skal boten hente posisjonens deals og føre inn ekte tall.

Dekker:
- bokføring fra én og flere closing-deals, vindu for vindu bakover
- daglig tap telles på dagen megleren lukket (foreldreløs linje og lost-close)
- re-entry-pause med ekte lukketid, loss-cooldown ved tap
- aldri estimat: ingen closing-deal, volum-avvik, transportfeil
- hva som ikke røres: åpen hos megler, state i minnet, linje uten position_id
- ett oppslag om gangen, tak på forsøk og på hvor langt tilbake det letes
- treff på position_id foran signal-id (lukking og reconcile-linje)
- [RECONCILE-AVVIK] når meglerens SL/TP avviker fra botens tilstand
"""
# pyright: reportAttributeAccessIssue=false
# (ctrader-open-api har ingen type-stubs; proto-klassene lages ved import.)

from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAReconcileRes
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOADeal, ProtoOAPosition

from bedrock.bot.config import BotConfig, ReloadableConfig, load_bot_config_from_yaml_string
from bedrock.bot.entry import EntryEngine
from bedrock.bot.exit import ExitEngine
from bedrock.bot.safety import SafetyMonitor
from bedrock.bot.state import TradePhase, TradeState

# Tirsdag kveld: klokka i `bot.exit` står her i alle testene.
NOW = datetime(2026, 12, 22, 21, 32, tzinfo=timezone.utc)
TS = "%Y-%m-%d %H:%M timezone.utc"
BUY, SELL = 1, 2
EURUSD, GOLD, SILVER = 1, 2, 3
SYMBOLS = {"EURUSD": EURUSD, "GOLD": GOLD, "SILVER": SILVER}
DIGITS = {EURUSD: 5, GOLD: 2, SILVER: 3}
USDNOK_SID = 99
SCRIPT_HINT = "scripts/backfill_lost_close_pnl.py --position-ids"


# ─────────────────────────────────────────────────────────────
# Fixtures og hjelpere
# ─────────────────────────────────────────────────────────────


class Clock:
    """Klokka i `bot.exit`. Står stille til testen flytter den."""

    def __init__(self) -> None:
        self.now = NOW

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    from bedrock.bot import exit as exit_mod

    the_clock = Clock()

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            current = the_clock.now
            return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)

    monkeypatch.setattr(exit_mod, "datetime", _Frozen)
    return the_clock


@pytest.fixture
def safety(tmp_path: Path) -> SafetyMonitor:
    return SafetyMonitor(state_path=tmp_path / "daily.json")


@pytest.fixture
def config() -> ReloadableConfig:
    return BotConfig().reloadable  # NOK-konto, som i drift


class FakeDeals:
    """Megleren i testene: svarer på `request_position_deals` fra en deal-liste.

    Svarene leveres først når testen ber om det (`answer`/`run`), slik de
    kommer asynkront fra cTrader. `failures` = antall kommende svar som blir
    transportfeil (deals=None).
    """

    def __init__(self, deals: Iterable[Any] = ()) -> None:
        self.deals = list(deals)
        self.calls: list[tuple[int, int, int]] = []
        self.failures = 0
        self._pending: deque[tuple[int, int, int, Callable[[int, list[Any] | None], None]]] = (
            deque()
        )

    def request(
        self,
        position_id: int,
        from_ms: int,
        to_ms: int,
        on_result: Callable[[int, list[Any] | None], None],
    ) -> None:
        self.calls.append((position_id, from_ms, to_ms))
        self._pending.append((position_id, from_ms, to_ms, on_result))

    @property
    def in_flight(self) -> list[int]:
        return [p[0] for p in self._pending]

    def answer(self) -> None:
        position_id, from_ms, to_ms, on_result = self._pending.popleft()
        if self.failures > 0:
            self.failures -= 1
            on_result(position_id, None)
            return
        on_result(
            position_id,
            [
                d
                for d in self.deals
                if d.positionId == position_id and from_ms <= d.executionTimestamp <= to_ms
            ],
        )

    def run(self) -> None:
        for _ in range(500):
            if not self._pending:
                return
            self.answer()
        raise AssertionError("deal-oppslagene stopper ikke")


@dataclass
class Bot:
    client: MagicMock
    broker: FakeDeals
    entry: EntryEngine
    ex: ExitEngine
    states: list[TradeState]
    log_path: Path


def _boot(
    tmp_path: Path,
    safety: SafetyMonitor,
    config: ReloadableConfig,
    deals: Iterable[Any] = (),
    *,
    states: list[TradeState] | None = None,
) -> Bot:
    """En fersk bot-prosess: tomt minne, loggen slik den ligger på disk."""
    client = MagicMock()
    client.symbol_map = dict(SYMBOLS)
    client.symbol_price_digits = dict(DIGITS)
    client.symbol_digits = dict(DIGITS)
    client.symbol_info = {
        sid: {"lot_size": 100_000, "min_volume": 1000, "step_volume": 1000}
        for sid in SYMBOLS.values()
    }
    client.last_bid = {USDNOK_SID: 10.0}
    client.last_ask = {}
    client.spread_history = {sid: deque(maxlen=20) for sid in SYMBOLS.values()}
    client.price_feed_sids = {"USDNOK": USDNOK_SID}
    client.account_balance = 400_000.0
    broker = FakeDeals(deals)
    client.request_position_deals = broker.request
    active = states if states is not None else []
    log_path = tmp_path / "signal_log.json"
    entry = EntryEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active,
        stats_path=tmp_path / "stats.json",
        trade_log_path=log_path,
    )
    entry.on_symbols_ready(client)
    ex = ExitEngine(
        client=client,
        safety=safety,
        config=config,
        active_states=active,
        entry=entry,
        trade_log_path=log_path,
    )
    entry.set_manage_open_positions(ex.manage_open_positions)
    return Bot(client, broker, entry, ex, active, log_path)


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _line(
    position_id: int | None,
    *,
    signal_id: str = "eur-buy-swing",
    opened: datetime = NOW - timedelta(days=2),
    instrument: str = "EURUSD",
    direction: str = "BUY",
    entry: float = 1.0800,
    stop: float = 1.0750,
    t1: float | None = 1.0900,
    horizon: str = "SWING",
    **sig: Any,
) -> dict[str, Any]:
    """Logg-linje slik boten skriver den ved åpning."""
    return {
        "timestamp": opened.strftime(TS),
        "closed_at": None,
        "result": None,
        "exit_reason": None,
        "signal": {
            "id": signal_id,
            "instrument": instrument,
            "direction": direction,
            "entry": entry,
            "stop": stop,
            "t1": t1,
            "position_id": position_id,
            "lots": 1.0,
            "risk_pct": 0.5,
            "horizon": horizon,
            **sig,
        },
    }


def _write_log(tmp_path: Path, *lines: dict[str, Any]) -> Path:
    path = tmp_path / "signal_log.json"
    data = {"entries": list(lines), "last_updated": "2026-12-22 04:05 timezone.utc"}
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _logged(tmp_path: Path, position_id: int) -> dict[str, Any]:
    entries = json.loads((tmp_path / "signal_log.json").read_text(encoding="utf-8"))["entries"]
    hits = [e for e in entries if e["signal"].get("position_id") == position_id]
    assert len(hits) == 1, f"forventet én linje for pos {position_id}, fant {len(hits)}"
    return hits[0]


def _deal(
    deal_id: int, position_id: int, when: datetime, *, volume: int, price: float, side: int
) -> Any:
    d = ProtoOADeal()
    d.dealId = deal_id
    d.orderId = deal_id
    d.positionId = position_id
    d.volume = volume
    d.filledVolume = volume
    d.symbolId = 1
    d.createTimestamp = _ms(when)
    d.executionTimestamp = _ms(when)
    d.executionPrice = price
    d.tradeSide = side
    d.dealStatus = 2  # FILLED
    return d


def _opening(
    deal_id: int,
    position_id: int,
    when: datetime,
    *,
    volume: int = 100_000,
    price: float = 1.0800,
) -> Any:
    return _deal(deal_id, position_id, when, volume=volume, price=price, side=BUY)


def _closing(
    deal_id: int,
    position_id: int,
    when: datetime,
    *,
    price: float,
    gross: float,
    volume: int = 100_000,
    swap: float = 0.0,
    commission: float = 0.0,
) -> Any:
    """Closing-deal med beløp i kontovaluta (moneyDigits=2 som hos megler)."""
    d = _deal(deal_id, position_id, when, volume=volume, price=price, side=SELL)
    cpd = d.closePositionDetail
    cpd.entryPrice = price
    cpd.grossProfit = round(gross * 100)
    cpd.swap = round(swap * 100)
    cpd.commission = round(commission * 100)
    cpd.balance = 40_000_000
    cpd.closedVolume = volume
    cpd.moneyDigits = 2
    return d


def _position(
    position_id: int,
    *,
    label: str,
    symbol_id: int = EURUSD,
    side: int = BUY,
    volume: int = 100_000,
    price: float = 1.0800,
    stop_loss: float = 1.0750,
    take_profit: float = 1.0900,
) -> Any:
    p = ProtoOAPosition()
    p.positionId = position_id
    p.tradeData.symbolId = symbol_id
    p.tradeData.volume = volume
    p.tradeData.tradeSide = side
    p.tradeData.label = label
    p.positionStatus = 1  # OPEN
    p.swap = 0
    p.price = price
    if stop_loss:
        p.stopLoss = stop_loss
    if take_profit:
        p.takeProfit = take_profit
    return p


def _reconcile(*positions: Any) -> Any:
    res = ProtoOAReconcileRes()
    res.ctidTraderAccountId = 1
    for p in positions:
        res.position.append(p)
    return res


def _orphan_warnings(caplog: pytest.LogCaptureFixture, position_id: int) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and "[ORPHAN-CLOSE]" in r.getMessage()
        and f"#{position_id}" in r.getMessage()
    ]


def _in_trade(position_id: int, signal_id: str = "eur-buy-swing", **kw: Any) -> TradeState:
    base: dict[str, Any] = {
        "signal_id": signal_id,
        "symbol_id": EURUSD,
        "instrument": "EURUSD",
        "direction": "buy",
        "entry_price": 1.0800,
        "stop_price": 1.0750,
        "t1_price": 1.0900,
        "full_volume": 100_000,
        "remaining_volume": 100_000,
        "position_id": position_id,
        "phase": TradePhase.IN_TRADE,
        "horizon": "SWING",
    }
    base.update(kw)
    return TradeState(**base)


# En vanlig taper: åpnet for to dager siden, stoppet ut i går kveld.
OPENED = NOW - timedelta(days=2)
CLOSED_YESTERDAY = datetime(2026, 12, 21, 19, 5, 17, tzinfo=timezone.utc)
CLOSED_TODAY = datetime(2026, 12, 22, 18, 32, 41, tzinfo=timezone.utc)


def _loser(position_id: int = 42, *, closed: datetime = CLOSED_YESTERDAY) -> list[Any]:
    return [
        _opening(1000 + position_id, position_id, OPENED - timedelta(seconds=20)),
        _closing(
            2000 + position_id,
            position_id,
            closed,
            price=1.0749,
            gross=-510.00,
            swap=-12.34,
            commission=-1.50,
        ),
    ]


LOSER_NET = -523.84


# ─────────────────────────────────────────────────────────────
# Bokføring med ekte tall
# ─────────────────────────────────────────────────────────────


def test_orphan_line_is_booked_from_single_closing_deal(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Fersk prosess, linja står åpen, posisjonen er borte hos megler:
    linja skal få meglerens tall, lukketid og årsak."""
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser())

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    e = _logged(tmp_path, 42)
    assert e["result"] == "loss"
    assert e["exit_reason"] == "SL"
    assert e["closed_at"] == "2026-12-21 19:05 timezone.utc"
    assert e["pnl"] == {
        "close_price": 1.0749,
        "pips": -51.0,
        "pnl_usd": LOSER_NET,
        "pnl_real": True,
        "pnl_ccy": "NOK",
        "gross_profit": -510.0,
        "swap": -12.34,
        "commission": -1.5,
        "backfilled": True,
        "daily_loss_added": 0.0,  # megler tok tapet i går
    }
    # Åpnet for to dager siden = ett vindu, fra åpning minus margin til nå.
    assert bot.broker.calls == [(42, _ms(OPENED - timedelta(hours=1)), _ms(NOW))]


def test_orphan_line_sums_partial_and_final_close_across_windows(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Åpnet for 13 dager siden og lukket i to deler: megler gir høyst én
    uke per oppslag, så boten leser vindu for vindu bakover og bokfører
    først når åpnings-dealen er funnet. En deal på vindusgrensen telles én
    gang. Kurs, tid og årsak leses av siste closing-deal."""
    opened = NOW - timedelta(days=13)
    final_close = NOW - timedelta(days=1)
    deals = [
        _opening(10, 43, opened - timedelta(seconds=20), volume=2700, price=4136.35),
        _closing(
            11, 43, NOW - timedelta(days=6), volume=1200, price=4000.00, gross=16000.00, swap=-10.00
        ),
        _closing(
            12,
            43,
            final_close,
            volume=1500,
            price=3881.88,
            gross=38000.00,
            swap=-25.50,
            commission=-4.00,
        ),
    ]
    _write_log(
        tmp_path,
        _line(
            43,
            signal_id="gold-sell-swing",
            opened=opened,
            instrument="GOLD",
            direction="SELL",
            entry=4136.35,
            stop=4213.78,
            t1=3881.89,
        ),
    )
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile())
    bot.broker.answer()  # nyeste vindu: begge lukkingene, ingen åpning
    assert _logged(tmp_path, 43)["result"] is None
    bot.broker.answer()  # midterste vindu: grense-dealen en gang til
    assert _logged(tmp_path, 43)["result"] is None
    bot.broker.answer()  # eldste vindu: åpnings-dealen

    calls = bot.broker.calls
    assert len(calls) == 3
    assert calls[0][2] == _ms(NOW)
    assert calls[1][2] == calls[0][1]  # neste vindu slutter der forrige startet
    assert calls[2][2] == calls[1][1]
    assert calls[2][1] == _ms(opened - timedelta(hours=1))
    assert bot.broker.in_flight == []

    e = _logged(tmp_path, 43)
    assert e["result"] == "win"
    assert e["exit_reason"] == "TP"
    assert e["closed_at"] == final_close.strftime(TS)
    pnl = e["pnl"]
    assert pnl["pnl_usd"] == pytest.approx(53960.50)
    assert pnl["gross_profit"] == pytest.approx(54000.00)
    assert pnl["swap"] == pytest.approx(-35.50)
    assert pnl["commission"] == pytest.approx(-4.00)
    assert pnl["close_price"] == pytest.approx(3881.88)
    assert pnl["pips"] == pytest.approx(25447.0)  # GOLD: 2 desimaler → pip 0.01
    assert pnl["pnl_real"] is True
    assert pnl["daily_loss_added"] == 0.0


def test_orphan_win_without_t1_is_booked_as_trail(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """MAKRO har ingen T1. Lukket i pluss = stoppen var flyttet (TRAIL),
    samme regel som `_classify_server_close`."""
    _write_log(tmp_path, _line(44, signal_id="eur-buy-makro", t1=None, horizon="MAKRO"))
    deals = [
        _opening(1, 44, OPENED),
        _closing(2, 44, CLOSED_YESTERDAY, price=1.0861, gross=612.00, swap=-3.10),
    ]
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    e = _logged(tmp_path, 44)
    assert (e["result"], e["exit_reason"]) == ("win", "TRAIL")
    assert e["pnl"]["pnl_usd"] == pytest.approx(608.90)
    assert e["pnl"]["pips"] == pytest.approx(61.0)


# ─────────────────────────────────────────────────────────────
# Daglig tap telles på dagen megleren lukket
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("closed", "counted"),
    [
        (CLOSED_TODAY, 523.84),
        (datetime(2026, 12, 22, 0, 0, 0, tzinfo=timezone.utc), 523.84),
        (datetime(2026, 12, 21, 23, 59, 59, tzinfo=timezone.utc), 0.0),
        (CLOSED_YESTERDAY, 0.0),
    ],
)
def test_orphan_loss_counts_in_daily_loss_only_when_closed_today(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    closed: datetime,
    counted: float,
) -> None:
    """Et tap megleren tok i dag (UTC) hører til dagens teller. Et tap fra
    en tidligere dato skal ikke låse dagens handel."""
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser(closed=closed))

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    e = _logged(tmp_path, 42)
    assert e["result"] == "loss"
    assert e["pnl"]["pnl_usd"] == LOSER_NET
    assert e["pnl"]["daily_loss_added"] == pytest.approx(counted)
    assert safety.daily_loss == pytest.approx(counted)


def _phantom(
    tmp_path: Path, safety: SafetyMonitor, config: ReloadableConfig, *, last_bid: float
) -> Bot:
    """Posisjonen forsvinner mens prosessen lever: state i minnet, borte
    hos megler. Reconcile logger lost-close med estimat og ber om deals."""
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, states=[_in_trade(42)])
    bot.client.last_bid[EURUSD] = last_bid
    bot.ex.on_reconcile(_reconcile())
    assert _logged(tmp_path, 42)["exit_reason"] == "lost-close"
    return bot


def test_lost_close_real_deal_from_earlier_date_withdraws_estimate(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Estimatet ble lagt på dagens teller ved oppdagelse. Viser dealen at
    megler lukket i går, skal hele estimatet ut igjen — tapet er ekte, men
    det er ikke dagens."""
    bot = _phantom(tmp_path, safety, config, last_bid=1.0700)
    # Estimat: -0.0100 × 1000 enheter = -10 USD × USDNOK 10 = -100 NOK
    assert safety.daily_loss == pytest.approx(100.0)

    bot.broker.deals = [_closing(2, 42, CLOSED_YESTERDAY, price=1.0749, gross=-180.25)]
    bot.broker.run()

    e = _logged(tmp_path, 42)
    assert e["result"] == "loss"
    assert e["exit_reason"] == "SL"
    assert e["closed_at"] == "2026-12-21 19:05 timezone.utc"
    assert e["pnl"]["pnl_usd"] == pytest.approx(-180.25)
    assert e["pnl"]["lost_close_est"] == pytest.approx(-100.0)
    assert e["pnl"]["daily_loss_added"] == 0.0
    assert safety.daily_loss == 0.0


def test_lost_close_real_deal_from_today_corrects_estimate_to_real_loss(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Er dealen fra i dag, korrigeres estimatet til ekte tall som før."""
    bot = _phantom(tmp_path, safety, config, last_bid=1.0700)
    assert safety.daily_loss == pytest.approx(100.0)

    bot.broker.deals = [_closing(2, 42, CLOSED_TODAY, price=1.0749, gross=-180.25)]
    bot.broker.run()

    e = _logged(tmp_path, 42)
    assert e["pnl"]["pnl_usd"] == pytest.approx(-180.25)
    assert e["pnl"]["daily_loss_added"] == pytest.approx(180.25)
    assert safety.daily_loss == pytest.approx(180.25)


def test_lost_close_estimated_win_real_loss_from_earlier_date_not_added_today(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Estimatet sa vinn (ingenting lagt til), fasiten er tap tatt i går:
    dagens teller står urørt, men nivået går i loss-cooldown."""
    bot = _phantom(tmp_path, safety, config, last_bid=1.0900)
    assert safety.daily_loss == 0.0
    assert "eur-buy-swing" not in bot.entry._lost_signal_ids

    bot.broker.deals = [_closing(2, 42, CLOSED_YESTERDAY, price=1.0749, gross=-180.25)]
    bot.broker.run()

    e = _logged(tmp_path, 42)
    assert e["result"] == "loss"
    assert e["pnl"]["daily_loss_added"] == 0.0
    assert safety.daily_loss == 0.0
    assert len(bot.entry._lost_signal_ids["eur-buy-swing"]) == 1


# ─────────────────────────────────────────────────────────────
# Bivirkninger som ved en vanlig lukking
# ─────────────────────────────────────────────────────────────


def test_orphan_close_starts_reentry_pause_from_real_close_time(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser(closed=CLOSED_TODAY))
    assert bot.entry._last_exit_at == {}

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert bot.entry._last_exit_at == {("EURUSD", "buy"): CLOSED_TODAY}


def test_orphan_loss_registers_loss_cooldown_at_entry_level(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser())
    assert bot.entry._lost_signal_ids == {}

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    levels = bot.entry._lost_signal_ids["eur-buy-swing"]
    assert [lvl.entry_price for lvl in levels] == [1.0800]


def test_orphan_win_registers_no_loss_cooldown(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    _write_log(tmp_path, _line(42))
    deals = [
        _opening(1, 42, OPENED),
        _closing(2, 42, CLOSED_YESTERDAY, price=1.0900, gross=1000.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert _logged(tmp_path, 42)["exit_reason"] == "TP"
    assert bot.entry._lost_signal_ids == {}
    assert ("EURUSD", "buy") in bot.entry._last_exit_at
    assert safety.daily_loss == 0.0


@pytest.mark.parametrize(
    ("permanent", "closed_days_ago", "registered"),
    [
        (True, 3, True),  # nyere enn loss_level_max_age_days (5)
        (True, 8, False),  # eldre: lastes heller ikke ved neste oppstart
        (False, 2, True),  # innenfor loss_ttl_hours (72)
        (False, 4, False),
    ],
)
def test_orphan_loss_cooldown_follows_same_age_rule_as_startup_loading(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    permanent: bool,
    closed_days_ago: int,
    registered: bool,
) -> None:
    """Et tap som er for gammelt til å lastes ved oppstart skal heller ikke
    registreres når det bokføres nå."""
    config.cooldown.permanent_after_loss = permanent
    config.cooldown.loss_level_max_age_days = 5
    config.cooldown.loss_ttl_hours = 72
    opened = NOW - timedelta(days=10)
    closed = NOW - timedelta(days=closed_days_ago)
    _write_log(tmp_path, _line(42, opened=opened))
    deals = [_opening(1, 42, opened), _closing(2, 42, closed, price=1.0749, gross=-510.00)]
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert _logged(tmp_path, 42)["result"] == "loss"
    assert ("eur-buy-swing" in bot.entry._lost_signal_ids) is registered


# ─────────────────────────────────────────────────────────────
# Aldri gjett
# ─────────────────────────────────────────────────────────────


def test_orphan_without_closing_deal_stays_open_with_one_warning_and_no_new_lookup(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Megler har ingen closing-deal: linja står åpen, ingenting gjettes.
    Én advarsel med henvisning til skriptet, og megler spørres ikke om det
    samme ved neste reconcile."""
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, [_opening(1, 42, OPENED)])

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()
        assert len(bot.broker.calls) == 1

        for _ in range(3):
            bot.ex.on_reconcile(_reconcile())
            bot.broker.run()

    assert len(bot.broker.calls) == 1
    assert path.read_bytes() == before
    warnings = _orphan_warnings(caplog, 42)
    assert len(warnings) == 1
    assert f"{SCRIPT_HINT} 42" in warnings[0]
    assert safety.daily_loss == 0.0
    assert bot.entry._last_exit_at == {}
    assert bot.entry._lost_signal_ids == {}


def test_orphan_transport_failure_is_retried_at_later_reconcile_but_not_forever(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """deals=None (sendefeil, timeout, feilsvar) er ikke et svar: prøv igjen
    ved et senere reconcile, men gi opp etter taket i config."""
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, _loser())
    bot.broker.failures = 99
    max_attempts = config.orphan_close.max_lookup_attempts
    assert max_attempts >= 2

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        for attempt in range(1, max_attempts + 4):
            bot.ex.on_reconcile(_reconcile())
            bot.broker.run()
            assert len(bot.broker.calls) == min(attempt, max_attempts)

    assert path.read_bytes() == before
    warnings = _orphan_warnings(caplog, 42)
    assert len(warnings) == max_attempts
    assert f"{SCRIPT_HINT} 42" in warnings[-1]


def test_orphan_is_booked_when_retry_after_transport_failure_succeeds(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser())
    bot.broker.failures = 1

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()
    assert _logged(tmp_path, 42)["result"] is None

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()
    assert _logged(tmp_path, 42)["pnl"]["pnl_usd"] == LOSER_NET


def test_transport_failure_stops_the_round_and_other_positions_go_first_next_time(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """En transportfeil er trolig forbindelsen: resten av køen venter til
    neste reconcile. Da går posisjoner uten feil først, så én posisjon som
    alltid feiler ikke sperrer for de andre."""
    older = NOW - timedelta(days=3)
    _write_log(tmp_path, _line(42), _line(43, signal_id="eur-buy-makro", opened=older))
    deals = [
        *_loser(42),
        _opening(1, 43, older),
        _closing(2, 43, CLOSED_YESTERDAY, price=1.0850, gross=500.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)
    bot.broker.failures = 1

    bot.ex.on_reconcile(_reconcile())
    assert bot.broker.in_flight == [42]  # ferskeste først
    bot.broker.run()
    assert [c[0] for c in bot.broker.calls] == [42]  # 43 ble ikke forsøkt

    bot.ex.on_reconcile(_reconcile())
    assert bot.broker.in_flight == [43]  # 42 har én feil og står bakerst
    bot.broker.run()
    assert _logged(tmp_path, 43)["result"] == "win"
    assert _logged(tmp_path, 42)["result"] == "loss"


def test_orphan_with_partial_volume_closed_is_not_booked(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Lukket volum er mindre enn åpnet volum i deal-lista: en del av
    lukkingen mangler, og summen er ikke fasit."""
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    deals = [
        _opening(1, 42, OPENED, volume=100_000),
        _closing(2, 42, CLOSED_YESTERDAY, volume=60_000, price=1.0749, gross=-306.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()

    assert path.read_bytes() == before
    assert len(bot.broker.calls) == 1
    warnings = _orphan_warnings(caplog, 42)
    assert len(warnings) == 1
    assert "60000" in warnings[0] and "100000" in warnings[0]
    assert f"{SCRIPT_HINT} 42" in warnings[0]
    assert safety.daily_loss == 0.0


def test_orphan_with_closing_deal_but_no_opening_deal_is_not_booked(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Åpnings-dealen ligger utenfor tidsrommet som er lest: da kan en
    tidligere delvis lukking også ligge utenfor. Ikke bokfør."""
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    deals = [
        _opening(1, 42, OPENED - timedelta(hours=5)),
        _closing(2, 42, CLOSED_YESTERDAY, price=1.0749, gross=-510.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()

    assert path.read_bytes() == before
    warnings = _orphan_warnings(caplog, 42)
    assert len(warnings) == 1
    assert "åpnings-deal" in warnings[0]


def test_reconciled_line_is_searched_past_adoption_time_for_opening_deal(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Linjer boten la til ved reconcile har adopsjonstid som timestamp.
    Åpnings-dealen ligger før den, så letingen fortsetter bakover til
    volumet går opp."""
    adopted = NOW - timedelta(days=2)
    really_opened = NOW - timedelta(days=10)
    _write_log(tmp_path, _line(42, opened=adopted, reconciled=True, t1=None))
    deals = [
        _opening(1, 42, really_opened),
        _closing(2, 42, CLOSED_YESTERDAY, price=1.0749, gross=-510.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert len(bot.broker.calls) == 2  # nå-6d, så vinduet med åpnings-dealen
    assert _logged(tmp_path, 42)["pnl"]["pnl_usd"] == pytest.approx(-510.00)


def test_reconciled_line_without_opening_deal_stops_at_lookback_cap(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config.orphan_close.max_lookback_days = 30
    path = _write_log(tmp_path, _line(42, reconciled=True, t1=None))
    before = path.read_bytes()
    deals = [_closing(2, 42, CLOSED_YESTERDAY, price=1.0749, gross=-510.00)]
    bot = _boot(tmp_path, safety, config, deals)

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()

    assert len(bot.broker.calls) == 5  # 30 dager i vinduer à 6 dager
    assert bot.broker.calls[-1][1] == _ms(NOW - timedelta(days=30))
    assert path.read_bytes() == before
    assert len(_orphan_warnings(caplog, 42)) == 1


# ─────────────────────────────────────────────────────────────
# Det som ikke skal røres
# ─────────────────────────────────────────────────────────────


def test_position_still_open_at_broker_is_untouched(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser())

    bot.ex.on_reconcile(_reconcile(_position(42, label="SE-eur-buy-swing")))
    bot.broker.run()

    assert bot.broker.calls == []
    assert _logged(tmp_path, 42)["result"] is None
    assert [s.position_id for s in bot.states] == [42]


def test_position_open_at_broker_under_foreign_label_is_untouched(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Meglerens liste avgjør, også for posisjoner boten ikke tar over."""
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser())

    bot.ex.on_reconcile(_reconcile(_position(42, label="manuell")))
    bot.broker.run()

    assert bot.broker.calls == []
    assert _logged(tmp_path, 42)["result"] is None


def test_line_held_by_state_in_memory_is_not_an_orphan(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, _loser(), states=[_in_trade(42)])

    bot.ex._book_orphan_log_entries(_reconcile())
    bot.broker.run()

    assert bot.broker.calls == []
    assert path.read_bytes() == before


def test_state_missing_at_broker_goes_through_lost_close_not_orphan_routine(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Forsvinner posisjonen mens prosessen lever, gjelder lost-close-
    rutinen (estimat først, så ekte deal). Den skal ikke også bokføres som
    foreldreløs: ett oppslag, og daglig tap telles én gang."""
    bot = _phantom(tmp_path, safety, config, last_bid=1.0700)
    assert len(bot.broker.calls) == 1

    bot.broker.deals = _loser(closed=CLOSED_TODAY)
    bot.broker.run()
    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert len(bot.broker.calls) == 1
    e = _logged(tmp_path, 42)
    assert e["pnl"]["lost_close_est"] == pytest.approx(-100.0)
    assert e["pnl"]["pnl_usd"] == LOSER_NET
    assert safety.daily_loss == pytest.approx(523.84)


@pytest.mark.parametrize("position_id", [None, "42", True])
def test_line_without_usable_position_id_is_untouched(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path, position_id: Any
) -> None:
    path = _write_log(tmp_path, _line(position_id))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, _loser())

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert bot.broker.calls == []
    assert path.read_bytes() == before


def test_missing_or_unreadable_log_makes_no_lookups_and_does_not_raise(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    bot = _boot(tmp_path, safety, config, _loser())
    bot.ex.on_reconcile(_reconcile())  # ingen logg-fil

    (tmp_path / "signal_log.json").write_text("{ikke json", encoding="utf-8")
    bot.ex.on_reconcile(_reconcile())

    (tmp_path / "signal_log.json").write_text(
        json.dumps({"entries": ["tekst", {"result": None, "signal": "tekst"}, {"result": None}]}),
        encoding="utf-8",
    )
    bot.ex.on_reconcile(_reconcile())

    assert bot.broker.calls == []
    assert bot.ex._orphan_pending is None


# ─────────────────────────────────────────────────────────────
# Idempotens
# ─────────────────────────────────────────────────────────────


def test_reconcile_after_booking_changes_nothing(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    path = _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser(closed=CLOSED_TODAY))
    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()
    booked = path.read_bytes()
    assert safety.daily_loss == pytest.approx(523.84)

    for _ in range(2):
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()

    assert path.read_bytes() == booked
    assert len(bot.broker.calls) == 1
    assert safety.daily_loss == pytest.approx(523.84)
    assert len(bot.entry._lost_signal_ids["eur-buy-swing"]) == 1


def test_next_process_after_booking_changes_nothing(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    path = _write_log(tmp_path, _line(42))
    first = _boot(tmp_path, safety, config, _loser(closed=CLOSED_TODAY))
    first.ex.on_reconcile(_reconcile())
    first.broker.run()
    booked = path.read_bytes()

    second = _boot(tmp_path, safety, config, _loser(closed=CLOSED_TODAY))
    second.ex.on_reconcile(_reconcile())
    second.broker.run()

    assert second.broker.calls == []
    assert path.read_bytes() == booked
    assert safety.daily_loss == pytest.approx(523.84)


# ─────────────────────────────────────────────────────────────
# Kø, tak og feil underveis
# ─────────────────────────────────────────────────────────────


def test_one_lookup_at_a_time_most_recently_opened_first(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Send-køen mot megler deles med ordre og stoppendringer, så det går
    ett oppslag om gangen. Ferskeste posisjon først: den har færrest vinduer,
    og pause/cooldown for den haster mest."""
    opened = {
        51: NOW - timedelta(days=20),
        52: NOW - timedelta(days=1),
        53: NOW - timedelta(days=4),
    }
    _write_log(
        tmp_path, *(_line(pid, signal_id=f"sig-{pid}", opened=ts) for pid, ts in opened.items())
    )
    deals: list[Any] = []
    for pid, ts in opened.items():
        deals += [
            _opening(pid * 10, pid, ts),
            _closing(pid * 10 + 1, pid, NOW - timedelta(hours=2), price=1.0850, gross=500.00),
        ]
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile())
    assert bot.broker.in_flight == [52]
    bot.ex.on_reconcile(_reconcile())  # nytt reconcile mens køen går
    assert bot.broker.in_flight == [52]

    bot.broker.answer()
    assert _logged(tmp_path, 52)["result"] == "win"
    assert bot.broker.in_flight == [53]
    bot.broker.answer()
    assert _logged(tmp_path, 53)["result"] == "win"
    assert bot.broker.in_flight == [51]
    assert _logged(tmp_path, 51)["result"] is None

    bot.broker.run()
    assert _logged(tmp_path, 51)["result"] == "win"
    assert [c[0] for c in bot.broker.calls] == [52, 53, 51, 51, 51, 51]
    assert bot.ex._orphan_pending is None


def test_line_older_than_lookback_cap_is_not_looked_up(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """En gammel linje skal ikke gi titalls kall ved hver oppstart."""
    config.orphan_close.max_lookback_days = 30
    path = _write_log(tmp_path, _line(42, opened=NOW - timedelta(days=31)))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, _loser())

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile())
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()

    assert bot.broker.calls == []
    assert path.read_bytes() == before
    warnings = _orphan_warnings(caplog, 42)
    assert len(warnings) == 1
    assert f"{SCRIPT_HINT} 42" in warnings[0]


def test_line_just_inside_lookback_cap_is_looked_up(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    config.orphan_close.max_lookback_days = 30
    opened = NOW - timedelta(days=29, hours=23, minutes=30)
    _write_log(tmp_path, _line(42, opened=opened))
    deals = [_opening(1, 42, opened), _closing(2, 42, CLOSED_YESTERDAY, price=1.09, gross=10.0)]
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert bot.broker.calls[-1][1] == _ms(NOW - timedelta(days=30))  # aldri bak taket
    assert _logged(tmp_path, 42)["result"] == "win"


def test_disabled_in_config_makes_no_lookups(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    config.orphan_close.enabled = False
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, _loser())

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert bot.broker.calls == []
    assert path.read_bytes() == before


def test_two_open_lines_for_same_position_are_not_booked(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """To åpne linjer for samme posisjon ville gitt samme beløp to ganger."""
    path = _write_log(tmp_path, _line(42), _line(42))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, _loser())

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile())
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()

    assert bot.broker.calls == []
    assert path.read_bytes() == before
    assert len(_orphan_warnings(caplog, 42)) == 1


def test_position_with_a_closed_line_and_an_open_line_is_not_booked(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Posisjonen står alt på en lukket linje (f.eks. ført som lost-close
    med estimat, så tatt over på nytt). Meglerens sum på den åpne linja
    ville kommet i tillegg til det som er ført — samme kontroll som
    backfill-skriptet («flere logg-entries»)."""
    closed_line = _line(42)
    closed_line.update(
        closed_at="2026-12-20 10:00 timezone.utc",
        result="loss",
        exit_reason="lost-close",
        pnl={"pnl_usd": -100.0, "daily_loss_added": 100.0},
    )
    path = _write_log(tmp_path, _line(42, reconciled=True, t1=None), closed_line)
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, _loser(closed=CLOSED_TODAY))

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile())
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()

    assert bot.broker.calls == []
    assert path.read_bytes() == before
    assert safety.daily_loss == 0.0
    warnings = _orphan_warnings(caplog, 42)
    assert len(warnings) == 1
    assert "2 linjer" in warnings[0]
    assert "merge_duplicate_log_entries.py" in warnings[0]


def test_line_closed_by_someone_else_while_lookup_was_in_flight_is_left_alone(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Loggen leses på nytt før bokføring. Er linja lukket i mellomtiden,
    føres ingenting — verken i loggen eller i sikkerhetsnettene."""
    path = _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser(closed=CLOSED_TODAY))

    bot.ex.on_reconcile(_reconcile())
    assert bot.broker.in_flight == [42]
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"][0].update(result="loss", exit_reason="SL", closed_at="2026-12-22 18:32 x")
    path.write_text(json.dumps(data), encoding="utf-8")
    changed = path.read_bytes()
    bot.broker.run()

    assert path.read_bytes() == changed
    assert safety.daily_loss == 0.0
    assert bot.entry._last_exit_at == {}
    assert bot.entry._lost_signal_ids == {}
    assert bot.ex._orphan_pending is None


def test_deal_for_another_position_in_the_answer_never_enters_the_sum(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Megler skal bare svare med posisjonens egne deals. Kommer det likevel
    en fremmed deal i svaret, skal den ikke inn i sum eller volumkontroll."""
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config)
    foreign = _closing(7, 4711, CLOSED_YESTERDAY, price=1.0600, gross=-9999.00)

    bot.ex.on_reconcile(_reconcile())
    position_id, _from_ms, _to_ms, on_result = bot.broker._pending.popleft()
    on_result(position_id, [*_loser(), foreign])

    e = _logged(tmp_path, 42)
    assert e["pnl"]["pnl_usd"] == LOSER_NET
    assert e["pnl"]["close_price"] == pytest.approx(1.0749)


def test_unknown_symbol_books_money_but_no_pips(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Uten symbolets desimaler er pip-størrelsen ukjent. Beløpene er
    meglerens og føres uansett; pips utelates heller enn å gjettes."""
    _write_log(tmp_path, _line(42, instrument="DELISTET"))
    bot = _boot(tmp_path, safety, config, _loser())

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    e = _logged(tmp_path, 42)
    assert e["pnl"]["pnl_usd"] == LOSER_NET
    assert e["pnl"]["close_price"] == pytest.approx(1.0749)
    assert "pips" not in e["pnl"]
    assert e["exit_reason"] == "SL"
    assert ("DELISTET", "buy") in bot.entry._last_exit_at


def test_write_failure_when_booking_still_applies_safety_nets_exactly_once(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Full disk: linja blir stående åpen, men pause, cooldown og daglig
    tap gjelder — og de føres ikke én gang til ved neste reconcile."""
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config, _loser(closed=CLOSED_TODAY))

    def _disk_full(_data: dict[str, object]) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m, caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        m.setattr(bot.ex, "_atomic_write_json", _disk_full)
        bot.ex.on_reconcile(_reconcile())
        bot.broker.run()

    assert path.read_bytes() == before
    assert safety.daily_loss == pytest.approx(523.84)
    assert bot.entry._last_exit_at == {("EURUSD", "buy"): CLOSED_TODAY}
    assert len(bot.entry._lost_signal_ids["eur-buy-swing"]) == 1
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and f"{SCRIPT_HINT} 42" in errors[0]

    # Disken virker igjen, men prosessen har alt ført sikkerhetsnettene.
    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()
    assert len(bot.broker.calls) == 1
    assert safety.daily_loss == pytest.approx(523.84)
    assert len(bot.entry._lost_signal_ids["eur-buy-swing"]) == 1


def test_write_failure_at_ordinary_close_is_not_booked_again_as_orphan(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """En lukking prosessen selv har ført (cooldown og daglig tap er
    registrert) blir stående åpen i loggen når skrivingen feiler. Den skal
    ikke bokføres som foreldreløs i samme prosess — da telles tapet to
    ganger."""
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    state = _in_trade(42)
    bot = _boot(tmp_path, safety, config, _loser(closed=CLOSED_TODAY), states=[state])
    bot.client.last_bid[EURUSD] = 1.0700

    def _disk_full(_data: dict[str, object]) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(bot.ex, "_atomic_write_json", _disk_full)
        bot.ex._log_trade_closed(state, "SL-BREACH", 1.0700)
    bot.states.remove(state)
    assert path.read_bytes() == before
    counted = safety.daily_loss
    assert counted == pytest.approx(100.0)

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert bot.broker.calls == []
    assert path.read_bytes() == before
    assert safety.daily_loss == pytest.approx(counted)
    assert len(bot.entry._lost_signal_ids["eur-buy-swing"]) == 1


def test_error_while_booking_one_position_does_not_stall_the_rest(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Et uventet unntak for én posisjon skal ikke stoppe køen, og ikke
    slippe ut i reactor-callbacken."""
    older = NOW - timedelta(days=3)
    _write_log(tmp_path, _line(42), _line(43, signal_id="eur-buy-makro", opened=older))
    deals = [
        *_loser(42),
        _opening(1, 43, older),
        _closing(2, 43, CLOSED_YESTERDAY, price=1.0850, gross=500.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)
    real_classify = bot.ex._classify_server_close

    def _boom(state: TradeState, exec_price: float) -> str:
        if state.position_id == 42:
            raise RuntimeError("uventet")
        return real_classify(state, exec_price)

    monkeypatch.setattr(bot.ex, "_classify_server_close", _boom)
    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert _logged(tmp_path, 42)["result"] is None
    assert _logged(tmp_path, 43)["result"] == "win"
    assert bot.ex._orphan_pending is None

    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()
    assert [c[0] for c in bot.broker.calls] == [42, 43]  # 42 prøves ikke igjen


@pytest.mark.parametrize("garbage", ["object", "no_timestamp", "log_gone"])
def test_unusable_answer_never_raises_into_the_reactor_and_books_nothing(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    garbage: str,
) -> None:
    """Svaret behandles i en reactor-callback. Uansett hva som kommer —
    noe som ikke er en deal, en closing-deal uten tidspunkt, eller at
    loggen er borte når svaret kommer — skal ingenting kastes videre,
    ingenting bokføres, og køen skal frigis."""
    path = _write_log(tmp_path, _line(42))
    before = path.read_bytes()
    bot = _boot(tmp_path, safety, config)
    bot.ex.on_reconcile(_reconcile())
    position_id, _from_ms, _to_ms, on_result = bot.broker._pending.popleft()

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        if garbage == "object":
            on_result(position_id, [object()])
        elif garbage == "no_timestamp":
            closing = _closing(2, 42, CLOSED_TODAY, price=1.0749, gross=-510.00)
            closing.executionTimestamp = 0
            on_result(position_id, [_opening(1, 42, OPENED), closing])
        else:
            path.unlink()
            on_result(position_id, _loser(closed=CLOSED_TODAY))

    if garbage != "log_gone":
        assert path.read_bytes() == before
    assert not path.exists() or _logged(tmp_path, 42)["result"] is None
    assert safety.daily_loss == 0.0
    assert bot.entry._last_exit_at == {}
    assert bot.entry._lost_signal_ids == {}
    assert bot.ex._orphan_pending is None
    assert len(_orphan_warnings(caplog, 42)) == 1
    # Ikke nytt forsøk i samme prosess.
    if garbage == "log_gone":
        _write_log(tmp_path, _line(42))
    bot.ex.on_reconcile(_reconcile())
    assert len(bot.broker.calls) == 1


def test_broker_request_raising_releases_the_queue(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser())
    bot.client.request_position_deals = MagicMock(side_effect=RuntimeError("ikke tilkoblet"))

    bot.ex.on_reconcile(_reconcile())

    assert bot.ex._orphan_pending is None
    assert _logged(tmp_path, 42)["result"] is None

    bot.client.request_position_deals = bot.broker.request
    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()
    assert _logged(tmp_path, 42)["result"] == "loss"


def test_client_that_answers_before_the_request_returns_is_handled(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Uten forbindelse svarer klienten None med det samme, inne i selve
    kallet. Det skal telle som ett mislykket forsøk og frigi køen. Et svar
    med deals inne i kallet skal bokføres som ellers."""
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser())

    def _not_connected(position_id: int, _from_ms: int, _to_ms: int, on_result: Any) -> None:
        on_result(position_id, None)

    bot.client.request_position_deals = _not_connected
    bot.ex.on_reconcile(_reconcile())
    assert bot.ex._orphan_pending is None
    assert bot.ex._orphan_failures == {42: 1}
    assert _logged(tmp_path, 42)["result"] is None

    def _at_once(position_id: int, from_ms: int, to_ms: int, on_result: Any) -> None:
        bot.broker.request(position_id, from_ms, to_ms, on_result)
        bot.broker.answer()

    bot.client.request_position_deals = _at_once
    bot.ex.on_reconcile(_reconcile())
    assert bot.ex._orphan_pending is None
    assert _logged(tmp_path, 42)["pnl"]["pnl_usd"] == LOSER_NET


def test_switching_the_routine_off_mid_round_stops_it_until_it_is_switched_on_again(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """`orphan_close.enabled: false` + SIGHUP er nødbremsen. Den skal virke
    med det samme, også når en runde er i gang: svaret som er underveis
    brukes ikke, og resten av køen droppes."""
    older = NOW - timedelta(days=3)
    path = _write_log(tmp_path, _line(42), _line(43, signal_id="eur-buy-makro", opened=older))
    before = path.read_bytes()
    deals = [
        *_loser(42, closed=CLOSED_TODAY),
        _opening(1, 43, older),
        _closing(2, 43, CLOSED_YESTERDAY, price=1.0850, gross=500.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile())
    assert bot.broker.in_flight == [42]
    config.orphan_close.enabled = False
    bot.broker.run()
    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()

    assert [c[0] for c in bot.broker.calls] == [42]
    assert path.read_bytes() == before
    assert safety.daily_loss == 0.0
    assert bot.ex._orphan_pending is None

    config.orphan_close.enabled = True
    bot.ex.on_reconcile(_reconcile())
    bot.broker.run()
    assert _logged(tmp_path, 42)["result"] == "loss"
    assert _logged(tmp_path, 43)["result"] == "win"


def test_lookup_that_never_gets_an_answer_does_not_block_the_routine_forever(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Klienten skal alltid svare, med deals eller None. Kommer det likevel
    aldri noe svar, regnes oppslaget som tapt ved et senere reconcile og
    prøves på nytt. Et svar som kommer for sent blir ikke behandlet."""
    _write_log(tmp_path, _line(42))
    bot = _boot(tmp_path, safety, config, _loser())
    timeout = config.orphan_close.reply_timeout_seconds

    bot.ex.on_reconcile(_reconcile())
    assert bot.broker.in_flight == [42]

    clock.advance(seconds=timeout - 1)
    bot.ex.on_reconcile(_reconcile())
    assert len(bot.broker.calls) == 1  # venter fortsatt på svaret

    clock.advance(seconds=2)
    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile())
    assert len(bot.broker.calls) == 2
    assert bot.ex._orphan_failures == {42: 1}
    assert any("uten svar" in w for w in _orphan_warnings(caplog, 42))

    bot.broker.answer()  # det gamle svaret kommer til slutt: forkastes
    assert _logged(tmp_path, 42)["result"] is None
    assert bot.broker.in_flight == [42]
    bot.broker.answer()  # svaret på det nye oppslaget
    assert _logged(tmp_path, 42)["pnl"]["pnl_usd"] == LOSER_NET
    assert bot.ex._orphan_pending is None
    assert safety.daily_loss == 0.0


def test_duplicate_answer_to_same_lookup_is_ignored(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Samme svar to ganger skal ikke starte to oppslag for neste posisjon."""
    older = NOW - timedelta(days=3)
    _write_log(tmp_path, _line(42), _line(43, signal_id="eur-buy-makro", opened=older))
    deals = [
        *_loser(42, closed=CLOSED_TODAY),
        _opening(1, 43, older),
        _closing(2, 43, CLOSED_YESTERDAY, price=1.0850, gross=500.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)
    seen: list[Any] = []
    real_request = bot.broker.request

    def _capture(position_id: int, from_ms: int, to_ms: int, on_result: Any) -> None:
        seen.append(on_result)
        real_request(position_id, from_ms, to_ms, on_result)

    bot.client.request_position_deals = _capture
    bot.ex.on_reconcile(_reconcile())
    bot.broker.answer()  # 42 bokført, oppslag for 43 sendt
    assert bot.broker.in_flight == [43]

    seen[0](42, _loser(42, closed=CLOSED_TODAY))  # megler svarer én gang til for 42

    assert bot.broker.in_flight == [43]
    assert [c[0] for c in bot.broker.calls] == [42, 43]
    assert safety.daily_loss == pytest.approx(523.84)  # tapet er telt én gang
    bot.broker.run()
    assert _logged(tmp_path, 43)["result"] == "win"


# ─────────────────────────────────────────────────────────────
# Treff på position_id foran signal-id
# ─────────────────────────────────────────────────────────────


def test_close_never_lands_on_open_line_with_another_position_id(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Signal-id gjenbrukes i måneder. En posisjon uten egen åpningslinje
    skal ikke lukke en annen posisjons linje med samme signal-id. At
    lukkingen da ikke står i loggen, skal sies i klartekst."""
    path = _write_log(tmp_path, _line(100, opened=NOW - timedelta(days=40)))
    before = path.read_bytes()
    state = _in_trade(200)
    bot = _boot(tmp_path, safety, config, states=[state])

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex._log_trade_closed(state, "SL", 1.0750)

    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    assert json.loads(before)["entries"] == entries
    # Sikkerhetsnettene gjelder selv om lukkingen ikke fant sin linje.
    assert safety.daily_loss > 0
    assert "eur-buy-swing" in bot.entry._lost_signal_ids
    not_logged = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "ingen åpen linje" in r.getMessage()
    ]
    assert len(not_logged) == 1
    assert "#200" in not_logged[0]


def test_close_on_own_line_gives_no_missing_line_warning(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _write_log(tmp_path, _line(100, opened=NOW - timedelta(days=40)), _line(200))
    state = _in_trade(200)
    bot = _boot(tmp_path, safety, config, states=[state])

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex._log_trade_closed(state, "SL", 1.0750)

    assert _logged(tmp_path, 200)["result"] == "loss"
    assert _logged(tmp_path, 100)["result"] is None
    assert not [r for r in caplog.records if "ingen åpen linje" in r.getMessage()]


def test_close_falls_back_to_signal_id_for_line_without_position_id(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    path = _write_log(tmp_path, _line(100), _line(None))
    state = _in_trade(200)
    bot = _boot(tmp_path, safety, config, states=[state])

    bot.ex._log_trade_closed(state, "SL", 1.0750)

    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    assert entries[0]["result"] is None  # annen posisjon
    assert entries[1]["result"] == "loss"  # linja uten position_id


def test_reused_signal_id_new_position_gets_own_line_and_own_close(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Foreldreløs linje og en ny posisjon med samme signal-id: reconcile
    lager en egen linje for den nye posisjonen, den foreldreløse bokføres
    fra sine egne deals, og når den nye posisjonen lukkes føres det på
    dens egen linje."""
    old_opened = NOW - timedelta(days=40)
    old_closed = NOW - timedelta(days=30)
    _write_log(tmp_path, _line(100, opened=old_opened, entry=1.0500, stop=1.0450, t1=1.0700))
    deals = [
        _opening(1, 100, old_opened, price=1.0500),
        _closing(2, 100, old_closed, price=1.0700, gross=2000.00, swap=-40.00),
    ]
    bot = _boot(tmp_path, safety, config, deals)

    bot.ex.on_reconcile(_reconcile(_position(200, label="SE-eur-buy-swing")))
    new_line = _logged(tmp_path, 200)
    assert new_line["result"] is None
    assert new_line["signal"]["reconciled"] is True
    assert new_line["signal"]["id"] == "eur-buy-swing"
    assert new_line["signal"]["entry"] == 1.08

    bot.broker.run()
    orphan = _logged(tmp_path, 100)
    assert (orphan["result"], orphan["exit_reason"]) == ("win", "TP")
    assert orphan["pnl"]["pnl_usd"] == pytest.approx(1960.00)
    assert orphan["closed_at"] == old_closed.strftime(TS)
    assert _logged(tmp_path, 200)["result"] is None

    # Megler stenger den nye posisjonen på stoppen.
    state = bot.states[0]
    assert state.position_id == 200
    state._real_pnl = -412.50  # type: ignore[attr-defined]
    state.booked_volume = state.full_volume
    bot.ex._on_server_close(state, 1.0750)

    closed = _logged(tmp_path, 200)
    assert (closed["result"], closed["exit_reason"]) == ("loss", "SL")
    assert closed["pnl"]["pnl_usd"] == pytest.approx(-412.50)
    assert _logged(tmp_path, 100) == orphan  # den gamle linja er urørt
    assert bot.states == []


def test_reconcile_does_not_duplicate_line_for_same_position_id(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    path = _write_log(tmp_path, _line(200))
    bot = _boot(tmp_path, safety, config)

    bot.ex.on_reconcile(_reconcile(_position(200, label="SE-eur-buy-swing")))

    assert len(json.loads(path.read_text(encoding="utf-8"))["entries"]) == 1


def test_reconcile_line_keeps_horizon_across_restart(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Den nye reconcile-linja får horisonten staten ble tatt over med.
    Uten den ville neste oppstart funnet linja på position_id, uten
    horisont, og styrt en MAKRO-posisjon som SWING."""
    _write_log(
        tmp_path,
        _line(100, signal_id="eur-buy-makro", opened=NOW - timedelta(days=40), horizon="MAKRO"),
    )
    live = _position(200, label="SE-eur-buy-makro", take_profit=0.0)
    first = _boot(tmp_path, safety, config)
    first.ex.on_reconcile(_reconcile(live))
    assert first.states[0].horizon == "MAKRO"
    assert _logged(tmp_path, 200)["signal"]["horizon"] == "MAKRO"

    second = _boot(tmp_path, safety, config)
    second.ex.on_reconcile(_reconcile(live))
    assert second.states[0].horizon == "MAKRO"
    assert second.states[0].trail_active is True
    assert len(json.loads((tmp_path / "signal_log.json").read_text())["entries"]) == 2


def test_reconcile_line_does_not_record_a_guessed_horizon(
    safety: SafetyMonitor, config: ReloadableConfig, tmp_path: Path
) -> None:
    """Finnes ingen linje å lese horisonten fra, styres posisjonen med
    SWING-defaulten som før — men defaulten skrives ikke i loggen som om
    den var kjent."""
    _write_log(tmp_path, _line(100, signal_id="noe-annet"))
    bot = _boot(tmp_path, safety, config)

    bot.ex.on_reconcile(
        _reconcile(_position(100, label="SE-noe-annet"), _position(200, label="SE-ukjent"))
    )

    assert {s.position_id: s.horizon for s in bot.states} == {100: "SWING", 200: "SWING"}
    new_line = _logged(tmp_path, 200)
    assert new_line["signal"]["reconciled"] is True
    assert new_line["signal"]["horizon"] is None


# ─────────────────────────────────────────────────────────────
# [RECONCILE-AVVIK]: megler og bot er uenige om SL/TP
# ─────────────────────────────────────────────────────────────


def _divergence_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "[RECONCILE-AVVIK]" in r.getMessage()]


def _silver_after_t1() -> TradeState:
    """22. des 2026, SILVER #17806440: boten flyttet stoppen til 42,218
    etter T1, megleren sto fortsatt på 42,329."""
    return _in_trade(
        17806440,
        "e6eef3d6b12f",
        symbol_id=SILVER,
        instrument="SILVER",
        direction="sell",
        entry_price=42.600,
        stop_price=42.218,
        t1_price=41.729,
        t1_price_reached=True,
        t1_hit=True,
        horizon="SCALP",
    )


def _silver_position(stop_loss: float, take_profit: float = 41.729) -> Any:
    return _position(
        17806440,
        label="SE-e6eef3d6b12f",
        symbol_id=SILVER,
        side=SELL,
        price=42.600,
        stop_loss=stop_loss,
        take_profit=take_profit,
    )


def test_reconcile_reports_broker_stop_that_differs_from_bot_state(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """En stoppendring som ikke slo inn hos megler skal synes i loggen:
    én linje per posisjon, felt og megler-verdi. Ingen amend og ingen
    endring av tilstand."""
    state = _silver_after_t1()
    bot = _boot(tmp_path, safety, config, states=[state])

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile(_silver_position(42.329)))
        bot.ex.on_reconcile(_reconcile(_silver_position(42.329)))
        lines = _divergence_lines(caplog)
        assert len(lines) == 1
        assert "#17806440" in lines[0]
        assert "stopLoss" in lines[0]
        assert "42.329" in lines[0] and "42.218" in lines[0]

        bot.ex.on_reconcile(_reconcile(_silver_position(42.300)))  # ny megler-verdi
        assert len(_divergence_lines(caplog)) == 2

    bot.client.amend_sl_tp.assert_not_called()
    assert state.stop_price == 42.218
    assert bot.states == [state]


@pytest.mark.parametrize("broker_stop", [42.218, 42.219, 42.217])
def test_reconcile_is_silent_when_broker_stop_is_within_one_price_step(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    broker_stop: float,
) -> None:
    bot = _boot(tmp_path, safety, config, states=[_silver_after_t1()])

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile(_silver_position(broker_stop)))

    assert _divergence_lines(caplog) == []


def test_reconcile_reports_missing_take_profit_before_t1_only(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Før T1 skal megleren ha TP på T1. Etter T1 går resten uten TP, og
    da sammenlignes bare stoppen."""
    before_t1 = _in_trade(300, "gbp-sell-swing", direction="sell", stop_price=1.0850, t1_price=1.07)
    after_t1 = _in_trade(
        301,
        "eur-sell-scalp",
        direction="sell",
        stop_price=1.0850,
        t1_price=1.07,
        t1_price_reached=True,
    )
    bot = _boot(tmp_path, safety, config, states=[before_t1, after_t1])
    positions = [
        _position(pid, label=f"SE-{sig}", side=SELL, stop_loss=1.0850, take_profit=0.0)
        for pid, sig in ((300, "gbp-sell-swing"), (301, "eur-sell-scalp"))
    ]

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile(*positions))

    lines = _divergence_lines(caplog)
    assert len(lines) == 1
    assert "#300" in lines[0] and "takeProfit" in lines[0]
    bot.client.amend_sl_tp.assert_not_called()


def test_reconcile_compares_broker_stop_with_bot_trail_when_it_is_tighter(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Etter T1 sender boten den strammeste av trail og stop_price. Det er
    den megleren skal ha."""
    state = _in_trade(302, stop_price=1.0800, t1_price_reached=True, trail_level=1.0850)
    bot = _boot(tmp_path, safety, config, states=[state])

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile(_position(302, label="SE-x", stop_loss=1.0850)))
        assert _divergence_lines(caplog) == []

        bot.ex.on_reconcile(_reconcile(_position(302, label="SE-x", stop_loss=1.0800)))
        lines = _divergence_lines(caplog)

    assert len(lines) == 1
    assert "1.08000" in lines[0] and "1.08500" in lines[0]


@pytest.mark.parametrize(
    ("broker_stop", "level"),
    [
        (42.329, logging.WARNING),  # løsere enn boten tror: stoppendringen slo ikke inn
        (0.0, logging.WARNING),  # megleren har ingen stopp
        (42.100, logging.INFO),  # strammere: megleren har trailet videre
    ],
)
def test_divergence_is_warning_when_broker_protection_is_weaker_than_bot_believes(
    safety: SafetyMonitor,
    config: ReloadableConfig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    broker_stop: float,
    level: int,
) -> None:
    bot = _boot(tmp_path, safety, config, states=[_silver_after_t1()])

    with caplog.at_level(logging.INFO, logger="bedrock.bot.exit"):
        bot.ex.on_reconcile(_reconcile(_silver_position(broker_stop)))

    records = [r for r in caplog.records if "[RECONCILE-AVVIK]" in r.getMessage()]
    assert [r.levelno for r in records] == [level]
    assert ("strammere" in records[0].getMessage()) is (level == logging.INFO)


# ─────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────


def test_orphan_close_config_has_safe_defaults_without_yaml_block() -> None:
    """En bot.yaml fra før nøklene fantes skal laste med defaults."""
    cfg = load_bot_config_from_yaml_string("reloadable:\n  weekend:\n    sl_atr_mult: 1.5\n")
    oc = cfg.reloadable.orphan_close
    assert oc == BotConfig().reloadable.orphan_close
    assert oc.enabled is True
    assert oc.max_lookback_days >= 90  # dekker MAKRO-horisonten (30-90 dager)
    assert oc.max_lookup_attempts >= 2
    assert oc.reply_timeout_seconds > 30  # klienten gir selv opp et kall etter 30 s


def test_orphan_close_config_rejects_values_that_would_disable_limits() -> None:
    for block in (
        "max_lookback_days: 0",
        "max_lookup_attempts: 0",
        "reply_timeout_seconds: 0",
        "ukjent_nokkel: 1",
    ):
        with pytest.raises(ValueError):
            load_bot_config_from_yaml_string(f"reloadable:\n  orphan_close:\n    {block}\n")


def test_bundled_bot_yaml_sets_every_orphan_close_key_to_the_default() -> None:
    """config/bot.yaml skal vise alle nøklene, med samme verdi som koden."""
    import yaml

    bundled = Path(__file__).resolve().parents[3] / "config" / "bot.yaml"
    block = yaml.safe_load(bundled.read_text(encoding="utf-8"))["reloadable"]["orphan_close"]
    assert block == BotConfig().reloadable.orphan_close.model_dump()
