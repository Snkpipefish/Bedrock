"""Tester for `scripts/backfill_lost_close_pnl.py`.

Ingen nettverk: megleren er byttet ut med oppdiktede deals. Dealene er
ekte protobuf-objekter, så feltnavnene er de cTrader bruker.

Dekker:
- alle closing-deals summeres per posisjon (partial closes), uansett
  hvilken rekkefølge megler gir dem i
- pnl-blokka får samme felt som boten skriver (pnl_real, pips, pnl_ccy …)
- åpne foreldreløse entries lukkes, lost-close-estimater erstattes
- ingenting gjettes: uten closing-deal, åpen hos megler, eller volum som
  ikke lar seg kontrollere (åpnings-deal ikke funnet, lukket ulikt
  åpnet) → entryen står urørt uten overstyring per posisjon
- --expect-sum stopper skriving når en gruppe bommer
- --apply: backup, atomisk skriving, idempotent, daglig tap urørt
- vern mot kjørende bot: systemd, prosessliste, ukjent status, ny sjekk
  før skriving
- megler-økten: hasMore-paging, feilsvar, feilhendelser, frakobling,
  avbrutt økt
"""
# pyright: reportAttributeAccessIssue=false

from __future__ import annotations

import errno
import importlib.util
import json
import os
import subprocess
import sys
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoErrorRes, ProtoMessage
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthRes,
    ProtoOAAccountDisconnectEvent,
    ProtoOAAccountsTokenInvalidatedEvent,
    ProtoOAApplicationAuthRes,
    ProtoOAClientDisconnectEvent,
    ProtoOADealListRes,
    ProtoOAErrorRes,
    ProtoOAReconcileRes,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOADeal
from twisted.internet.defer import Deferred
from twisted.internet.error import ConnectionDone
from twisted.python.failure import Failure

from bedrock.bot.config import load_bot_config
from bedrock.bot.ctrader_client import CtraderCredentials
from bedrock.bot.exit import ExitEngine
from bedrock.bot.state import TradeState

# scripts/ er ikke et package — last modulen direkte fra fil-stien.
REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = REPO_ROOT / "scripts" / "backfill_lost_close_pnl.py"
_spec = importlib.util.spec_from_file_location("backfill_lost_close_pnl", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
script = importlib.util.module_from_spec(_spec)
sys.modules["backfill_lost_close_pnl"] = script
_spec.loader.exec_module(script)

_REAL_BOT_IS_RUNNING = script.bot_is_running
_REAL_ACCOUNT_CURRENCY = script.account_currency
_REAL_FETCH_FROM_BROKER = script.fetch_from_broker

NOW = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
BACKUP_NAME = "signal_log.json.bak-20261222T180000"
CREDS = CtraderCredentials(client_id="id", client_secret="secret", access_token="tok", account_id=7)
BUY, SELL = 1, 2
DAY_MS = 24 * 3600 * 1000


@pytest.fixture(autouse=True)
def _no_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ingen test skal kunne nå megler, secrets-fila, systemd eller den
    ekte prosesslista (boten kjører gjerne på maskinen testene kjøres på)."""

    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("megler-kontakt i test")

    monkeypatch.setattr(script, "fetch_from_broker", _forbidden)
    monkeypatch.setattr(script, "_load_credentials", _forbidden)
    monkeypatch.setattr(script, "bot_is_running", lambda: False)
    monkeypatch.setattr(script, "account_currency", lambda: "NOK")


# ─────────────────────────────────────────────────────────────
# Hjelpere: logg
# ─────────────────────────────────────────────────────────────


def _entry(
    position_id: int,
    *,
    opened: str = "2026-11-05 15:45",
    instrument: str = "OIL WTI",
    direction: str = "SELL",
    entry: float = 89.38,
    stop: float = 93.155,
    t1: float | None = 79.697,
    **top: Any,
) -> dict[str, Any]:
    """Logg-entry slik boten skriver den ved åpning. `top` overstyrer."""
    e: dict[str, Any] = {
        "timestamp": f"{opened} timezone.utc",
        "closed_at": None,
        "result": None,
        "exit_reason": None,
        "signal": {
            "id": f"sig-{position_id}",
            "instrument": instrument,
            "direction": direction,
            "entry": entry,
            "stop": stop,
            "t1": t1,
            "position_id": position_id,
            "lots": 0.11,
            "risk_pct": 1.0,
            "horizon": "SWING" if t1 else "MAKRO",
            "grade": "A",
        },
    }
    e.update(top)
    return e


def _lost_close(position_id: int, **kw: Any) -> dict[str, Any]:
    """SILVER SELL logget som lost-close med estimat (slik boten gjør det)."""
    return _entry(
        position_id,
        opened=kw.pop("opened", "2026-11-04 01:30"),
        instrument="SILVER",
        direction="SELL",
        entry=49.926,
        stop=50.99786,
        t1=47.0,
        closed_at="2026-11-04 11:51 timezone.utc",
        result="loss",
        exit_reason="lost-close",
        pnl={
            "close_price": 51.958,
            "pips": -203.2,
            "pnl_usd": -7789.82,
            "pnl_est_usd": -844.8,
            "pnl_ccy": "NOK",
            "daily_loss_added": 7789.82,
        },
        **kw,
    )


def _history(
    instrument: str, entry: float, close: float, pips: float, *, base: int
) -> list[dict[str, Any]]:
    """To eldre, ferdig bokførte entries — gir pip-størrelsen for instrumentet."""
    return [
        _entry(
            base + i,
            opened=f"2026-08-0{i + 1} 10:00",
            instrument=instrument,
            direction="BUY",
            entry=entry,
            stop=entry * 0.98,
            t1=close,
            closed_at=f"2026-08-0{i + 2} 10:00 timezone.utc",
            result="win",
            exit_reason="TP",
            pnl={"close_price": close, "pips": pips, "pnl_usd": 1000.0, "pnl_real": True},
        )
        for i in range(2)
    ]


OIL_HISTORY = _history("OIL WTI", 90.0, 91.5, 150.0, base=9000)
SILVER_HISTORY = _history("SILVER", 50.0, 51.0, 100.0, base=9100)


def _write_log(tmp_path: Path, entries: list[dict[str, Any]]) -> Path:
    path = tmp_path / "signal_log.json"
    data = {"entries": entries, "last_updated": "2026-12-22 04:05 timezone.utc"}
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _logged(path: Path, position_id: int) -> dict[str, Any]:
    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    return next(e for e in entries if e["signal"]["position_id"] == position_id)


# ─────────────────────────────────────────────────────────────
# Hjelpere: deals og megler
# ─────────────────────────────────────────────────────────────


def _ms(text: str) -> int:
    dt = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _deal(deal_id: int, position_id: int, when: str | int, *, price: float, volume: int) -> Any:
    ts = when if isinstance(when, int) else _ms(when)
    d = ProtoOADeal()
    d.dealId = deal_id
    d.orderId = deal_id
    d.positionId = position_id
    d.volume = volume
    d.filledVolume = volume
    d.symbolId = 1
    d.createTimestamp = ts
    d.executionTimestamp = ts
    d.executionPrice = price
    d.tradeSide = SELL
    d.dealStatus = 2  # FILLED
    return d


def _open_deal(
    deal_id: int, position_id: int, when: str | int, *, price: float, volume: int
) -> Any:
    return _deal(deal_id, position_id, when, price=price, volume=volume)


def _close_deal(
    deal_id: int,
    position_id: int,
    when: str | int,
    *,
    price: float,
    volume: int,
    gross: float,
    swap: float = 0.0,
    commission: float = 0.0,
) -> Any:
    """Closing-deal med beløp i kontovaluta (moneyDigits=2 som hos megler)."""
    d = _deal(deal_id, position_id, when, price=price, volume=volume)
    d.tradeSide = BUY
    cpd = d.closePositionDetail
    cpd.entryPrice = price
    cpd.grossProfit = round(gross * 100)
    cpd.swap = round(swap * 100)
    cpd.commission = round(commission * 100)
    cpd.balance = 40_000_000
    cpd.closedVolume = volume
    cpd.moneyDigits = 2
    return d


class FakeBroker:
    """Erstatter megler-økten i `main`: gir deals i det spurte tidsrommet."""

    def __init__(self, deals: list[Any] | None = None, open_ids: tuple[int, ...] = ()) -> None:
        self.deals = list(deals or [])
        self.open_ids = frozenset(open_ids)
        self.calls: list[tuple[int, int]] = []

    def __call__(self, from_ms: int, to_ms: int) -> Any:
        self.calls.append((from_ms, to_ms))
        hits = [d for d in self.deals if from_ms <= d.executionTimestamp <= to_ms]
        return script.BrokerSnapshot(hits, self.open_ids)


def _run(log_path: Path, *args: str, broker: Any) -> int:
    return script.main(["--log-path", str(log_path), *args], fetch=broker, now=NOW)


# Foreldreløs OIL WTI SELL (pos 101) lukket i to deler: 4000 @ 84.00 og 7000 @ 79.70.
ORPHAN = 101
ORPHAN_DEALS = [
    _open_deal(1, ORPHAN, "2026-11-05 15:45", price=89.38, volume=11_000),
    _close_deal(
        2, ORPHAN, "2026-11-12 08:00", price=84.00, volume=4_000, gross=2000.00, swap=-30.00
    ),
    _close_deal(
        3,
        ORPHAN,
        "2026-11-20 09:30",
        price=79.70,
        volume=7_000,
        gross=6000.00,
        swap=-70.50,
        commission=-10.00,
    ),
]
ORPHAN_NET = 7889.50  # 8000.00 − 100.50 − 10.00


def _orphan_log(tmp_path: Path) -> Path:
    return _write_log(tmp_path, [_entry(ORPHAN), *OIL_HISTORY])


# Lost-close SILVER SELL (pos 303, se `_lost_close`): åpnet og stoppet ut samme natt.
LOST = 303
LOST_DEALS = [
    _open_deal(10, LOST, "2026-11-04 01:30", price=49.926, volume=80_000),
    _close_deal(11, LOST, "2026-11-04 05:17", price=51.00, volume=80_000, gross=-8600.00),
]

# Posisjon boten tok over ved reconcile (pos 777): åpnet 5. nov, T1-partial
# 7. nov, lagt i loggen 10. nov og lukket 12. nov. Fasit er +3000.
RECON = 777
RECON_DEALS = [
    _open_deal(70, RECON, "2026-11-05 10:00", price=89.38, volume=10_000),
    _close_deal(71, RECON, "2026-11-07 10:00", price=85.00, volume=5_000, gross=2000.00),
    _close_deal(72, RECON, "2026-11-12 10:00", price=87.00, volume=5_000, gross=1000.00),
]


def _reconciled_entry() -> dict[str, Any]:
    """Entry slik botens reconcile legger den til: tidsstempelet er
    adopsjonstiden, ikke åpningstiden."""
    e = _entry(RECON, opened="2026-11-10 09:00", t1=None)
    e["signal"]["reconciled"] = True
    return e


# ─────────────────────────────────────────────────────────────
# Summering og bokføring
# ─────────────────────────────────────────────────────────────


def test_partial_closes_summed_over_all_closing_deals(tmp_path: Path) -> None:
    """Gitt en posisjon lukket i to deler skal netto være summen av begge
    closing-deals, lukkekursen volumvektet og lukketiden den siste dealen."""
    log_path = _orphan_log(tmp_path)

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(ORPHAN_DEALS))

    assert rc == script.EXIT_OK
    e = _logged(log_path, ORPHAN)
    assert e["pnl"]["pnl_usd"] == pytest.approx(ORPHAN_NET)
    assert e["pnl"]["gross_profit"] == pytest.approx(8000.00)
    assert e["pnl"]["swap"] == pytest.approx(-100.50)
    assert e["pnl"]["commission"] == pytest.approx(-10.00)
    # (4000 × 84.00 + 7000 × 79.70) / 11000
    assert e["pnl"]["close_price"] == pytest.approx(81.26364)
    assert e["closed_at"] == "2026-11-20 09:30 timezone.utc"


def test_summarize_deals_counts_same_deal_once() -> None:
    """Samme deal i to overlappende vinduer skal ikke dobles — verken
    closing-deals (beløp) eller åpnings-dealen (volumkontrollen)."""
    summary = script.summarize_deals(ORPHAN_DEALS + ORPHAN_DEALS)[ORPHAN]

    assert summary.n_deals == 2
    assert summary.net == pytest.approx(ORPHAN_NET)
    assert summary.closed_volume == 11_000
    assert summary.opened_volume == 11_000
    assert summary.last_price == pytest.approx(79.70)


@pytest.mark.parametrize("order", [(2, 1, 0), (2, 0, 1), (0, 2, 1), (1, 2, 0)])
def test_last_closing_deal_decides_whatever_order_broker_gives(
    tmp_path: Path, order: tuple[int, int, int]
) -> None:
    """Megler kan gi deals nyeste først eller blandet. Lukketid, årsak og
    siste kurs skal komme fra den siste closing-dealen i tid — ikke fra
    den som tilfeldigvis står sist i lista."""
    deals = [
        _open_deal(1, ORPHAN, "2026-11-05 15:45", price=89.38, volume=11_000),
        _close_deal(2, ORPHAN, "2026-11-12 08:00", price=80.00, volume=9_000, gross=7000.0),
        _close_deal(3, ORPHAN, "2026-11-13 08:00", price=89.50, volume=2_000, gross=-20.0),
    ]
    fed = [deals[i] for i in order]
    log_path = _orphan_log(tmp_path)

    summary = script.summarize_deals(fed)[ORPHAN]
    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(fed))

    assert summary.last_price == pytest.approx(89.50)
    assert summary.closed_at == datetime(2026, 11, 13, 8, 0, tzinfo=timezone.utc)
    assert rc == script.EXIT_OK
    e = _logged(log_path, ORPHAN)
    assert e["closed_at"] == "2026-11-13 08:00 timezone.utc"
    assert e["exit_reason"] == "SL"  # siste deal ble stoppet ut; den første lå ved T1
    assert e["pnl"]["pnl_usd"] == pytest.approx(6980.0)
    assert e["pnl"]["close_price"] == pytest.approx(81.72727)


def test_closing_deals_in_same_millisecond_ordered_by_deal_id() -> None:
    """To closing-deals med samme tidsstempel: høyeste deal-id er den siste."""
    same = _ms("2026-11-12 08:00")
    deals = [
        _close_deal(9, ORPHAN, same, price=89.50, volume=2_000, gross=-20.0),
        _close_deal(8, ORPHAN, same, price=80.00, volume=9_000, gross=7000.0),
    ]

    assert script.summarize_deals(deals)[ORPHAN].last_price == pytest.approx(89.50)
    assert script.summarize_deals(deals[::-1])[ORPHAN].last_price == pytest.approx(89.50)


def test_closed_volume_measured_with_same_field_as_opened_volume() -> None:
    """Åpnet og lukket volum sammenlignes, så de må måles likt: dealens
    eget fylte volum. Skulle megler oppgi `closedVolume` akkumulert over
    posisjonen, skal ikke det gi falskt volumavvik eller skjev snittkurs."""
    deals = [
        _open_deal(1, ORPHAN, "2026-11-05 15:45", price=89.38, volume=11_000),
        _close_deal(2, ORPHAN, "2026-11-12 08:00", price=84.00, volume=4_000, gross=2000.0),
        _close_deal(3, ORPHAN, "2026-11-20 09:30", price=79.70, volume=7_000, gross=6000.0),
    ]
    deals[2].closePositionDetail.closedVolume = 11_000  # akkumulert, ikke per deal

    summary = script.summarize_deals(deals)[ORPHAN]

    assert summary.closed_volume == summary.opened_volume == 11_000
    assert script.volume_problem(summary) is None
    assert summary.close_price == pytest.approx(81.26364)

    # Mangler det fylte volumet, brukes detaljenes closedVolume.
    unfilled = _close_deal(4, 202, "2026-11-12 08:00", price=84.00, volume=4_000, gross=1.0)
    unfilled.filledVolume = 0
    assert script.summarize_deals([unfilled])[202].closed_volume == 4_000


def test_rejected_opening_deal_does_not_count_as_opened() -> None:
    """En avvist åpnings-deal (fylt volum 0) åpnet ingenting. Den skal
    ikke få volumkontrollen til å tro at åpningen er funnet."""
    rejected = _open_deal(1, ORPHAN, "2026-11-05 15:45", price=89.38, volume=11_000)
    rejected.filledVolume = 0
    rejected.dealStatus = 4  # REJECTED

    summary = script.summarize_deals([rejected, *ORPHAN_DEALS[1:]])[ORPHAN]

    assert summary.opened_volume is None
    assert summary.closed_volume == 11_000


def test_open_orphan_entry_gets_closed(tmp_path: Path) -> None:
    """En entry som står åpen i loggen (closed_at=null) fordi posisjonen
    forsvant mens boten var nede, skal få lukketid, resultat, årsak og pnl."""
    makro = _entry(202, stop=94.654, t1=None)
    log_path = _write_log(tmp_path, [makro, *OIL_HISTORY])
    deals = [
        _open_deal(1, 202, "2026-11-05 15:45", price=89.38, volume=8_000),
        _close_deal(2, 202, "2026-11-13 09:12", price=85.12, volume=8_000, gross=4012.03),
    ]

    rc = _run(log_path, "--position-ids", "202", "--apply", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    e = _logged(log_path, 202)
    assert e["closed_at"] == "2026-11-13 09:12 timezone.utc"
    assert e["result"] == "win"
    assert e["exit_reason"] == "TRAIL"  # i pluss uten T1 → flyttet stopp, som i boten
    assert e["pnl"] == {
        "close_price": 85.12,
        "pips": 426.0,
        "pnl_usd": 4012.03,
        "pnl_real": True,
        "pnl_ccy": "NOK",
        "gross_profit": 4012.03,
        "swap": 0.0,
        "commission": 0.0,
        "backfilled": True,
    }
    assert e["signal"] == makro["signal"]
    assert e["timestamp"] == makro["timestamp"]


def test_pnl_block_real_fields_set_like_bot(tmp_path: Path) -> None:
    """En lost-close-entry skal få samme pnl-blokk som botens egen
    lost-close-patch: pnl_real, pnl_ccy, pips og ekte beløp, med
    estimatet bevart i lost_close_est."""
    log_path = _write_log(tmp_path, [_lost_close(303), *SILVER_HISTORY])
    deals = [
        _open_deal(10, 303, "2026-11-04 01:30", price=49.926, volume=80_000),
        _close_deal(11, 303, "2026-11-04 05:17", price=51.00, volume=80_000, gross=-8600.00),
    ]

    rc = _run(log_path, "--apply", broker=FakeBroker(deals))  # default: lost-close-gruppa

    assert rc == script.EXIT_OK
    e = _logged(log_path, 303)
    assert e["pnl"] == {
        "close_price": 51.0,
        "pips": -107.4,
        "pnl_usd": -8600.0,
        "pnl_est_usd": -844.8,
        "pnl_ccy": "NOK",
        "daily_loss_added": 7789.82,
        "lost_close_est": -7789.82,
        "pnl_real": True,
        "gross_profit": -8600.0,
        "swap": 0.0,
        "commission": 0.0,
        "backfilled": True,
    }
    # Samme feltrekkefølge som `ExitEngine._patch_log_lost_close` skriver.
    assert list(e["pnl"]) == [
        "close_price",
        "pips",
        "pnl_usd",
        "pnl_est_usd",
        "pnl_ccy",
        "daily_loss_added",
        "lost_close_est",
        "pnl_real",
        "gross_profit",
        "swap",
        "commission",
        "backfilled",
    ]
    assert e["exit_reason"] == "SL"
    assert e["result"] == "loss"
    assert e["closed_at"] == "2026-11-04 05:17 timezone.utc"


@pytest.mark.parametrize(
    ("estimate", "old_result", "price", "gross", "new_result", "new_reason"),
    [
        (5000.00, "win", 50.20, -900.00, "loss", "SL"),  # estimatet sa vinn, fasit er tap
        (-7789.82, "loss", 49.50, 1200.00, "win", "TRAIL"),  # og motsatt vei
        (-7789.82, "loss", 49.926, 0.00, "managed", "SL"),  # netto null, som i boten
    ],
)
def test_lost_close_result_follows_real_pnl_not_estimate(
    tmp_path: Path,
    estimate: float,
    old_result: str,
    price: float,
    gross: float,
    new_result: str,
    new_reason: str,
) -> None:
    """Resultatet på en lost-close-entry kom fra estimatet. Når megler
    sier noe annet, skal resultat og årsak følge de ekte tallene."""
    entry = _lost_close(LOST)
    entry["result"] = old_result
    entry["pnl"]["pnl_usd"] = estimate
    log_path = _write_log(tmp_path, [entry, *SILVER_HISTORY])
    deals = [
        LOST_DEALS[0],
        _close_deal(11, LOST, "2026-11-04 05:17", price=price, volume=80_000, gross=gross),
    ]

    rc = _run(log_path, "--apply", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    e = _logged(log_path, LOST)
    assert e["result"] == new_result
    assert e["exit_reason"] == new_reason
    assert e["pnl"]["pnl_usd"] == pytest.approx(gross)
    assert e["pnl"]["lost_close_est"] == pytest.approx(estimate)
    assert e["pnl"]["pnl_real"] is True


def test_partial_real_marker_removed_when_whole_position_booked(tmp_path: Path) -> None:
    """Boten lukket selv og førte ekte T1-partial pluss estimat for resten
    (`pnl_real_partial`). Closing-dealene dekker hele posisjonen, så
    delsummen skal ikke bli stående ved siden av det ekte tallet."""
    closed = _entry(
        404,
        closed_at="2026-11-13 08:05 timezone.utc",
        result="win",
        exit_reason="SL-BREACH",
        pnl={
            "close_price": 88.0,
            "pips": 138.0,
            "pnl_usd": 1500.0,
            "pnl_est_usd": 50.0,
            "pnl_ccy": "NOK",
            "pnl_real_partial": 1000.0,
            "daily_loss_added": 0.0,
        },
    )
    log_path = _write_log(tmp_path, [closed, *OIL_HISTORY])
    deals = [
        _open_deal(1, 404, "2026-11-05 15:45", price=89.38, volume=11_000),
        _close_deal(2, 404, "2026-11-12 08:00", price=84.00, volume=5_500, gross=1000.0),
        _close_deal(3, 404, "2026-11-13 08:00", price=88.50, volume=5_500, gross=420.0),
    ]

    rc = _run(log_path, "--position-ids", "404", "--apply", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    e = _logged(log_path, 404)
    assert "pnl_real_partial" not in e["pnl"]
    assert e["pnl"]["pnl_usd"] == pytest.approx(1420.0)
    assert e["pnl"]["pnl_real"] is True
    assert e["pnl"]["daily_loss_added"] == pytest.approx(0.0)
    assert e["exit_reason"] == "SL-BREACH"
    assert e["result"] == "win"


def test_pips_follow_volume_weighted_close(tmp_path: Path) -> None:
    """Pips regnes som i boten: (close − entry) i handelsretningen delt på
    instrumentets pip-størrelse, her fra den volumvektede lukkekursen."""
    log_path = _orphan_log(tmp_path)

    _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(ORPHAN_DEALS))

    # SELL: (89.38 − 81.26364) / 0.01
    assert _logged(log_path, ORPHAN)["pnl"]["pips"] == pytest.approx(811.6)


def test_pips_left_out_when_pip_size_unknown(tmp_path: Path) -> None:
    """Uten tidligere pips for instrumentet i loggen skal pips utelates,
    ikke gjettes. Et gammelt pips-estimat fjernes også — det hører til
    en annen kurs. Beløp og kurs bokføres likevel."""
    log_path = _write_log(tmp_path, [_entry(ORPHAN), _lost_close(LOST)])
    assert _logged(log_path, LOST)["pnl"]["pips"] == pytest.approx(-203.2)

    rc = _run(
        log_path,
        "--position-ids",
        f"{ORPHAN},{LOST}",
        "--apply",
        broker=FakeBroker([*ORPHAN_DEALS, *LOST_DEALS]),
    )

    assert rc == script.EXIT_OK
    for position_id, net, close in ((ORPHAN, ORPHAN_NET, 81.26364), (LOST, -8600.0, 51.0)):
        pnl = _logged(log_path, position_id)["pnl"]
        assert "pips" not in pnl
        assert pnl["close_price"] == pytest.approx(close)
        assert pnl["pnl_usd"] == pytest.approx(net)
        assert pnl["pnl_real"] is True


def test_infer_pip_sizes_majority_from_logged_pips() -> None:
    """Pip-størrelsen leses ut av pips boten har logget; ett enkelt avvik
    eller ett enkelt datapunkt skal ikke avgjøre."""
    odd = _history("OIL WTI", 90.0, 91.5, 37.0, base=9200)[:1]  # tull-forhold, forkastes
    single = _history("GOLD", 4000.0, 4010.0, 1000.0, base=9300)[:1]  # bare én observasjon
    fx = _history("GBPUSD", 1.3100, 1.3150, 50.0, base=9400)

    sizes = script.infer_pip_sizes([*OIL_HISTORY, *odd, *single, *fx, _entry(1)])

    assert sizes == {"OIL WTI": 0.01, "GBPUSD": 0.0001}


# ─────────────────────────────────────────────────────────────
# Exit-årsak
# ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_classify_close_matches_bot_classifier(direction: str) -> None:
    """Skriptets klassifisering skal være identisk med botens
    `_classify_server_close` for alle kombinasjoner av nivåer. Bot-trailen er
    ikke med: den står bare i minnet, så skriptet kan ikke kjenne den."""
    levels = [0.0, 90.0, 95.0, 100.0, 105.0, 110.0]
    bot_classify = cast(Any, ExitEngine)._classify_server_close
    seen: set[str] = set()
    for entry in (0.0, 100.0):
        for stop in levels:
            for t1 in levels:
                for price in [*levels, 97.4, 102.6]:
                    state = TradeState(
                        signal_id="",
                        direction=direction,
                        entry_price=entry,
                        stop_price=stop,
                        t1_price=t1,
                    )
                    expected = bot_classify(None, state, price)
                    seen.add(expected)
                    assert (
                        script.classify_close(direction.upper(), entry, stop, t1, price) == expected
                    ), (entry, stop, t1, price)
    assert seen == {"TP", "TRAIL", "SL"}


def test_exit_reason_from_last_closing_deal(tmp_path: Path) -> None:
    """Årsaken leses av siste closing-deal, som i boten — ikke av
    snittkursen. Her: det meste tatt nær T1, resten stoppet ut rett over
    entry. Snittkursen ligger nær T1, men posisjonen endte på stoppen."""
    log_path = _orphan_log(tmp_path)
    deals = [
        _open_deal(1, ORPHAN, "2026-11-05 15:45", price=89.38, volume=11_000),
        _close_deal(2, ORPHAN, "2026-11-12 08:00", price=80.00, volume=9_000, gross=7000.0),
        _close_deal(3, ORPHAN, "2026-11-13 08:00", price=89.50, volume=2_000, gross=-20.0),
    ]

    _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(deals))

    e = _logged(log_path, ORPHAN)
    assert e["pnl"]["close_price"] == pytest.approx(81.72727)
    assert e["exit_reason"] == "SL"
    assert e["result"] == "win"  # resultatet følger netto, ikke årsaken


def test_exit_reason_take_profit_when_last_deal_at_target(tmp_path: Path) -> None:
    log_path = _orphan_log(tmp_path)

    _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(ORPHAN_DEALS))

    e = _logged(log_path, ORPHAN)
    assert e["exit_reason"] == "TP"
    assert e["result"] == "win"


def test_existing_specific_exit_reason_kept(tmp_path: Path) -> None:
    """En entry boten selv lukket med en spesifikk årsak (men bare estimert
    PnL) beholder årsaken; bare tallene byttes til megler-fasit."""
    closed = _entry(
        404,
        closed_at="2026-11-06 07:15 timezone.utc",
        result="loss",
        exit_reason="8-CANDLE-LOSS",
        pnl={"close_price": 90.1, "pips": -72.0, "pnl_usd": -3500.0, "pnl_ccy": "NOK"},
    )
    log_path = _write_log(tmp_path, [closed, *OIL_HISTORY])
    deals = [
        _open_deal(1, 404, "2026-11-05 15:45", price=89.38, volume=11_000),
        _close_deal(2, 404, "2026-11-06 06:15", price=90.05, volume=11_000, gross=-3932.97),
    ]

    rc = _run(log_path, "--position-ids", "404", "--apply", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    e = _logged(log_path, 404)
    assert e["exit_reason"] == "8-CANDLE-LOSS"
    assert e["result"] == "loss"
    assert e["pnl"]["pnl_usd"] == pytest.approx(-3932.97)
    assert e["pnl"]["pnl_real"] is True
    assert "lost_close_est" not in e["pnl"]  # var ikke et lost-close-estimat


def test_guessed_exit_reason_from_old_script_replaced(tmp_path: Path) -> None:
    """«MANUAL_OR_TRAIL» var den gamle heuristikkens gjetning — den byttes
    ut med botens klassifisering når posisjonen bokføres på nytt."""
    old = _entry(
        505,
        closed_at="2026-11-06 07:15 timezone.utc",
        result="win",
        exit_reason="MANUAL_OR_TRAIL",
        pnl={"close_price": 88.0, "pnl_usd": 100.0, "backfilled": True},
    )
    log_path = _write_log(tmp_path, [old, *OIL_HISTORY])
    deals = [
        _open_deal(1, 505, "2026-11-05 15:45", price=89.38, volume=11_000),
        _close_deal(2, 505, "2026-11-06 06:15", price=93.2, volume=11_000, gross=-4100.0),
    ]

    _run(log_path, "--position-ids", "505", "--apply", broker=FakeBroker(deals))

    e = _logged(log_path, 505)
    assert e["exit_reason"] == "SL"
    assert e["result"] == "loss"


def test_geo_spike_result_stays_loss_like_bot(tmp_path: Path) -> None:
    """Boten lar GEO-SPIKE og KILL stå som «loss» uansett fortegn når den
    selv patcher inn ekte tall. Skriptet gjør det samme."""
    spike = _entry(
        606,
        closed_at="2026-11-06 07:15 timezone.utc",
        result="loss",
        exit_reason="GEO-SPIKE",
        pnl={"close_price": 89.5, "pips": -12.0, "pnl_usd": -150.0, "pnl_ccy": "NOK"},
    )
    log_path = _write_log(tmp_path, [spike, *OIL_HISTORY])
    deals = [
        _open_deal(1, 606, "2026-11-05 15:45", price=89.38, volume=11_000),
        _close_deal(2, 606, "2026-11-06 07:14", price=89.30, volume=11_000, gross=88.0),
    ]

    _run(log_path, "--position-ids", "606", "--apply", broker=FakeBroker(deals))

    e = _logged(log_path, 606)
    assert e["exit_reason"] == "GEO-SPIKE"
    assert e["result"] == "loss"
    assert e["pnl"]["pnl_usd"] == pytest.approx(88.0)


# ─────────────────────────────────────────────────────────────
# Ingenting gjettes
# ─────────────────────────────────────────────────────────────


def test_position_without_closing_deal_left_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Posisjoner megleren ikke har closing-deal for rapporteres og står
    urørt; de andre bokføres."""
    only_open = _entry(606)
    nothing = _entry(707)
    log_path = _write_log(tmp_path, [_entry(ORPHAN), only_open, nothing, *OIL_HISTORY])
    deals = [*ORPHAN_DEALS, _open_deal(50, 606, "2026-11-05 15:45", price=89.38, volume=1_000)]

    rc = _run(log_path, "--position-ids", f"{ORPHAN},606,707", "--apply", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    assert _logged(log_path, 606) == only_open
    assert _logged(log_path, 707) == nothing
    assert _logged(log_path, ORPHAN)["pnl"]["pnl_real"] is True
    out = capsys.readouterr().out
    assert "Uten bokføring: 606 (ingen closing-deal), 707 (ingen closing-deal)" in out


def test_position_still_open_at_broker_left_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """En posisjon som fortsatt er åpen hos megler skal ikke lukkes i
    loggen, selv om den har en closing-deal (T1-partial)."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()

    rc = _run(
        log_path,
        "--position-ids",
        str(ORPHAN),
        "--apply",
        broker=FakeBroker(ORPHAN_DEALS[:2], open_ids=(ORPHAN,)),
    )

    assert rc == script.EXIT_OK
    assert log_path.read_bytes() == before
    assert "åpen hos megler" in capsys.readouterr().out


def test_closing_deal_without_execution_time_not_booked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """En closing-deal uten tidspunkt gir ingen lukketid å føre. Entryen
    rapporteres og står urørt — skriptet finner ikke på et tidspunkt."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()
    timeless = _close_deal(2, ORPHAN, 0, price=84.00, volume=11_000, gross=2000.00)
    snapshot = script.BrokerSnapshot([ORPHAN_DEALS[0], timeless], frozenset())

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=lambda _a, _b: snapshot)

    assert rc == script.EXIT_OK
    assert log_path.read_bytes() == before
    assert f"Uten bokføring: {ORPHAN} (ingen closing-deal)" in capsys.readouterr().out


def test_closed_volume_below_opened_not_booked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Når deal-lista viser mindre lukket enn åpnet volum mangler det en
    closing-deal — da bokføres ingenting uten uttrykkelig overstyring."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()
    partial = ORPHAN_DEALS[:2]  # åpnet 11000, lukket 4000

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(partial))

    assert rc == script.EXIT_OK
    assert log_path.read_bytes() == before
    out = capsys.readouterr().out
    assert "delvis lukket (lukket volum 4000 av 11000)" in out
    assert "Uten bokføring: 101 (delvis lukket)" in out
    assert "Volum ikke kontrollert: 101" in out


def test_volume_override_applies_per_position(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Overstyringen gjelder bare posisjonene som er navngitt, ikke hele
    kjøringen: to posisjoner med volumavvik, én overstyrt, én står urørt."""
    other = _entry(202)
    log_path = _write_log(tmp_path, [_entry(ORPHAN), other, *OIL_HISTORY])
    deals = [
        *ORPHAN_DEALS[:2],  # åpnet 11000, lukket 4000
        _open_deal(20, 202, "2026-11-05 15:45", price=89.38, volume=8_000),
        _close_deal(21, 202, "2026-11-12 08:00", price=84.00, volume=3_000, gross=1500.00),
    ]

    rc = _run(
        log_path,
        "--position-ids",
        f"{ORPHAN},202",
        "--apply",
        "--allow-volume-mismatch",
        str(ORPHAN),
        broker=FakeBroker(deals),
    )

    assert rc == script.EXIT_OK
    assert _logged(log_path, ORPHAN)["pnl"]["pnl_usd"] == pytest.approx(1970.00)
    assert _logged(log_path, ORPHAN)["pnl"]["pnl_real"] is True
    assert _logged(log_path, 202) == other
    out = capsys.readouterr().out
    assert (
        "bokføres (volum ikke kontrollert, overstyrt: delvis lukket, "
        "lukket volum 4000 av 11000)" in out
    )
    assert "Uten bokføring: 202 (delvis lukket)" in out


def test_volume_override_must_name_selected_position(tmp_path: Path) -> None:
    """En overstyring for en posisjon som ikke er valgt er en skrivefeil —
    megler kontaktes ikke."""
    log_path = _orphan_log(tmp_path)
    broker = FakeBroker(ORPHAN_DEALS)

    rc = _run(
        log_path, "--position-ids", str(ORPHAN), "--allow-volume-mismatch", "110", broker=broker
    )

    assert rc == script.EXIT_ERROR
    assert broker.calls == []


def test_opening_deal_outside_scan_not_booked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reconcile-entry: loggens tid er adopsjonstiden, så skannet starter
    etter åpningen og etter T1-partialen. Deal-lista viser bare siste
    lukking (+1000, fasit +3000). Uten åpnings-deal er volumet ikke
    kontrollert, og da skal ingenting bokføres som ekte."""
    log_path = _write_log(tmp_path, [_reconciled_entry(), *OIL_HISTORY])
    before = log_path.read_bytes()
    broker = FakeBroker(RECON_DEALS)

    rc = _run(log_path, "--position-ids", str(RECON), "--apply", broker=broker)

    assert rc == script.EXIT_OK
    assert broker.calls == [(_ms("2026-11-09 21:00"), _ms("2026-12-22 19:00"))]
    assert log_path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json"]
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.strip().startswith(f"{RECON} "))
    assert "+1000.00" in line  # det megler-lista viste, til opplysning
    assert line.rstrip().endswith(
        "åpnings-deal ikke funnet (reconcile-entry: loggens tid er adopsjonstiden)"
    )
    assert "0 bokføres, 0 allerede ekte, 1 uten bokføring" in out
    assert f"Volum ikke kontrollert: {RECON}" in out
    assert "--scan-from" in out
    assert "Ingen entries å endre" in out


def test_scan_from_reaches_opening_deal_and_books_whole_position(tmp_path: Path) -> None:
    """Med --scan-from før åpningen kommer åpnings-dealen og T1-partialen
    med. Da stemmer volumet, og hele summen bokføres."""
    log_path = _write_log(tmp_path, [_reconciled_entry(), *OIL_HISTORY])
    broker = FakeBroker(RECON_DEALS)

    rc = _run(
        log_path,
        "--position-ids",
        str(RECON),
        "--scan-from",
        "2026-11-01",
        "--apply",
        "--expect-sum",
        f"{RECON}=3000.00",
        broker=broker,
    )

    assert rc == script.EXIT_OK
    assert broker.calls == [(_ms("2026-11-01 00:00"), _ms("2026-12-22 19:00"))]
    e = _logged(log_path, RECON)
    assert e["pnl"]["pnl_usd"] == pytest.approx(3000.00)
    assert e["pnl"]["pnl_real"] is True
    assert e["closed_at"] == "2026-11-12 10:00 timezone.utc"
    assert e["signal"]["reconciled"] is True


def test_scan_from_never_moves_scan_start_forward(tmp_path: Path) -> None:
    """En --scan-from senere enn eldste åpning i loggen har ingen virkning:
    en senere start ville bare skjult åpnings-deals."""
    log_path = _orphan_log(tmp_path)
    broker = FakeBroker(ORPHAN_DEALS)

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--scan-from", "2026-12-01", broker=broker)

    assert rc == script.EXIT_OK
    assert broker.calls == [(_ms("2026-11-05 03:45"), _ms("2026-12-22 19:00"))]


def test_expect_sum_cannot_bless_unverified_volume(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Selv om operatøren forventer nettopp beløpet deal-lista viser, er
    posisjonen uten bokføring når volumet ikke er kontrollert — gruppa
    er ufullstendig, og ingenting skrives."""
    log_path = _write_log(tmp_path, [_reconciled_entry(), *OIL_HISTORY])
    before = log_path.read_bytes()

    rc = _run(
        log_path,
        "--position-ids",
        str(RECON),
        "--apply",
        "--expect-sum",
        f"{RECON}=1000.00",
        broker=FakeBroker(RECON_DEALS),
    )

    assert rc == script.EXIT_EXPECT
    assert log_path.read_bytes() == before
    assert f"uten bokføring: {RECON}" in capsys.readouterr().out


def test_missing_opening_deal_booked_only_with_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finnes ikke åpnings-dealen hos megler lenger, kan operatøren ta
    ansvaret for én navngitt posisjon. Merknaden følger linja."""
    log_path = _write_log(tmp_path, [_reconciled_entry(), *OIL_HISTORY])

    rc = _run(
        log_path,
        "--position-ids",
        str(RECON),
        "--apply",
        "--allow-volume-mismatch",
        str(RECON),
        broker=FakeBroker(RECON_DEALS),
    )

    assert rc == script.EXIT_OK
    assert _logged(log_path, RECON)["pnl"]["pnl_usd"] == pytest.approx(1000.00)
    out = capsys.readouterr().out
    assert "bokføres (volum ikke kontrollert, overstyrt: åpnings-deal ikke funnet)" in out


def test_lost_close_without_opening_deal_not_booked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Også i lost-close-gruppa: en closing-deal alene er ikke nok. Resten
    av gruppa bokføres, den ukontrollerte står med estimatet sitt."""
    unverified = _lost_close(304)
    log_path = _write_log(tmp_path, [_lost_close(LOST), unverified, *SILVER_HISTORY])
    deals = [
        *LOST_DEALS,
        _close_deal(13, 304, "2026-11-04 05:17", price=51.00, volume=80_000, gross=-8600.00),
    ]

    rc = _run(log_path, "--apply", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    assert _logged(log_path, LOST)["pnl"]["pnl_real"] is True
    assert _logged(log_path, 304) == unverified
    out = capsys.readouterr().out
    assert "Uten bokføring: 304 (åpnings-deal ikke funnet)" in out
    assert "1 bokføres, 0 allerede ekte, 1 uten bokføring" in out


def test_closed_volume_above_opened_not_booked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Mer lukket enn åpnet betyr at deal-lista mangler en åpnings-deal i
    starten. Da kan også en lukking mangle — ingenting bokføres."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()
    deals = [
        _open_deal(1, ORPHAN, "2026-11-05 15:45", price=89.38, volume=4_000),
        *ORPHAN_DEALS[1:],  # lukket 4000 + 7000
    ]

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    assert log_path.read_bytes() == before
    out = capsys.readouterr().out
    assert "lukket mer enn åpnet (lukket volum 11000, åpnet 4000)" in out
    assert "Uten bokføring: 101 (lukket mer enn åpnet)" in out


def test_duplicate_log_entries_for_position_not_touched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """To logg-entries for samme posisjon: skriptet velger ikke selv."""
    log_path = _write_log(tmp_path, [_entry(ORPHAN), _entry(ORPHAN), *OIL_HISTORY])
    before = log_path.read_bytes()
    broker = FakeBroker(ORPHAN_DEALS)

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=broker)

    assert rc == script.EXIT_OK
    assert log_path.read_bytes() == before
    assert broker.calls == []  # ingenting å spørre megler om
    assert "flere logg-entries" in capsys.readouterr().out


def test_unknown_position_id_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()

    rc = _run(log_path, "--position-ids", "999", "--apply", broker=FakeBroker(ORPHAN_DEALS))

    assert rc == script.EXIT_OK
    assert log_path.read_bytes() == before
    assert "ikke i loggen" in capsys.readouterr().out


def test_unreadable_open_time_reported_not_booked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Uten lesbar åpningstid vet ikke skriptet hvor skannet må starte.
    Entryen rapporteres og står urørt; de andre bokføres som vanlig."""
    unreadable = _entry(202, timestamp="ukjent")
    log_path = _write_log(tmp_path, [_entry(ORPHAN), unreadable, *OIL_HISTORY])
    broker = FakeBroker(
        [
            *ORPHAN_DEALS,
            _open_deal(20, 202, "2026-11-05 15:45", price=89.38, volume=8_000),
            _close_deal(21, 202, "2026-11-12 08:00", price=84.00, volume=8_000, gross=1500.00),
        ]
    )

    rc = _run(log_path, "--position-ids", f"{ORPHAN},202", "--apply", broker=broker)

    assert rc == script.EXIT_OK
    assert _logged(log_path, 202) == unreadable
    assert _logged(log_path, ORPHAN)["pnl"]["pnl_real"] is True
    assert broker.calls == [(_ms("2026-11-05 03:45"), _ms("2026-12-22 19:00"))]
    out = capsys.readouterr().out
    assert "Uten bokføring: 202 (ugyldig åpningstid)" in out


# ─────────────────────────────────────────────────────────────
# Utvalg
# ─────────────────────────────────────────────────────────────


def test_default_selection_is_lost_close_without_real_pnl(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Uten --position-ids tas bare lost-close-entries uten pnl_real.
    Åpne entries og entries med ekte tall er ikke med, verken i
    bokføringen eller i gruppesummen."""
    real = _lost_close(808)
    real["pnl"]["pnl_real"] = True
    orphan = _entry(ORPHAN)
    log_path = _write_log(tmp_path, [_lost_close(303), real, orphan, *SILVER_HISTORY])
    deals = [
        *ORPHAN_DEALS,
        *LOST_DEALS,
        _close_deal(12, 808, "2026-11-04 05:17", price=51.00, volume=80_000, gross=-1.00),
    ]

    rc = _run(log_path, "--apply", "--expect-sum", "lost-close=-8600.00", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    assert _logged(log_path, 303)["pnl"]["pnl_usd"] == pytest.approx(-8600.0)
    assert _logged(log_path, 808) == real
    assert _logged(log_path, ORPHAN) == orphan
    out = capsys.readouterr().out
    assert "Gruppe lost-close — 1 posisjoner" in out
    assert "position_ids i gruppa: 303\n" in out


def test_position_ids_and_lost_close_in_same_run(tmp_path: Path) -> None:
    """--position-ids alene velger bare de navngitte; --lost-close tar med
    lost-close-gruppa i samme kjøring."""
    entries = [_entry(ORPHAN), _lost_close(303), *OIL_HISTORY, *SILVER_HISTORY]
    deals = [*ORPHAN_DEALS, *LOST_DEALS]
    only_ids = _write_log(tmp_path, entries)
    _run(only_ids, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(deals))
    assert _logged(only_ids, ORPHAN)["result"] == "win"
    assert _logged(only_ids, 303)["exit_reason"] == "lost-close"

    both_dir = tmp_path / "begge"
    both_dir.mkdir()
    both = _write_log(both_dir, entries)
    _run(both, "--position-ids", str(ORPHAN), "--lost-close", "--apply", broker=FakeBroker(deals))
    assert _logged(both, ORPHAN)["result"] == "win"
    assert _logged(both, 303)["exit_reason"] == "SL"


def test_position_named_and_lost_close_counted_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """En lost-close-entry som også er navngitt med --position-ids står på
    én linje og teller én gang i gruppesummen."""
    log_path = _write_log(tmp_path, [_lost_close(LOST), *SILVER_HISTORY])

    rc = _run(
        log_path,
        "--position-ids",
        str(LOST),
        "--lost-close",
        "--apply",
        "--expect-sum",
        f"lost-close,{LOST}=-8600.00",
        broker=FakeBroker(LOST_DEALS),
    )

    assert rc == script.EXIT_OK
    out = capsys.readouterr().out
    assert sum(line.strip().startswith(f"{LOST} ") for line in out.splitlines()) == 1
    assert f"[OK] lost-close,{LOST}: forventet -8600.00, fikk -8600.00 NOK over 1 posisjoner" in out
    assert _logged(log_path, LOST)["pnl"]["pnl_usd"] == pytest.approx(-8600.0)


def test_scan_covers_from_before_open_until_now(tmp_path: Path) -> None:
    """Megler spørres fra 12 t før eldste åpning til en time etter nå."""
    log_path = _write_log(tmp_path, [_entry(ORPHAN), _lost_close(303), *OIL_HISTORY])
    broker = FakeBroker(ORPHAN_DEALS)

    _run(log_path, "--position-ids", str(ORPHAN), "--lost-close", broker=broker)

    assert broker.calls == [(_ms("2026-11-03 13:30"), _ms("2026-12-22 19:00"))]


# ─────────────────────────────────────────────────────────────
# Tørrkjøring og rapport
# ─────────────────────────────────────────────────────────────


def test_dry_run_prints_line_per_position_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Uten --apply: én linje per posisjon med id, instrument, retning,
    antall deals, lukkekurs, netto, gammelt logget beløp og nytt resultat,
    pluss sum per gruppe. Loggen står urørt."""
    log_path = _write_log(
        tmp_path, [_entry(ORPHAN), _lost_close(303), *OIL_HISTORY, *SILVER_HISTORY]
    )
    before = log_path.read_bytes()
    deals = [*ORPHAN_DEALS, *LOST_DEALS]

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--lost-close", broker=FakeBroker(deals))

    assert rc == script.EXIT_OK
    assert log_path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json"]
    out = capsys.readouterr().out
    orphan_line = next(line for line in out.splitlines() if line.strip().startswith("101 "))
    assert orphan_line.split() == [
        "101",
        "OIL",
        "WTI",
        "SELL",
        "2",
        "2026-11-20",
        "09:30",
        "81.26364",
        "+7889.50",
        "–",
        "win",
        "TP",
        "bokføres",
    ]
    lost_line = next(line for line in out.splitlines() if line.strip().startswith("303 "))
    assert lost_line.split() == [
        "303",
        "SILVER",
        "SELL",
        "1",
        "2026-11-04",
        "05:17",
        "51.00000",
        "-8600.00",
        "-7789.82",
        "loss",
        "SL",
        "bokføres",
    ]
    assert "Sum position-ids: +7889.50 NOK over 1 av 1 posisjoner" in out
    assert "Sum lost-close: -8600.00 NOK over 1 av 1 posisjoner" in out
    assert "Logget før: -7789.82" in out
    assert "position_ids i gruppa: 303" in out
    assert "TØRRKJØRING — 2 entries ville blitt endret" in out


# ─────────────────────────────────────────────────────────────
# Forventede summer
# ─────────────────────────────────────────────────────────────


def test_expect_sum_mismatch_aborts_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bommer en gruppe på forventet sum skal skriptet avslutte med feil
    og ikke skrive noe — heller ikke backup."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()

    rc = _run(
        log_path,
        "--position-ids",
        str(ORPHAN),
        "--apply",
        "--expect-sum",
        f"{ORPHAN}=7000.00",
        broker=FakeBroker(ORPHAN_DEALS),
    )

    assert rc == script.EXIT_EXPECT
    assert log_path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json"]
    out = capsys.readouterr().out
    assert "[AVVIK] 101: forventet +7000.00, fikk +7889.50 NOK" in out
    assert "ingenting skrevet" in out


def test_expect_sum_within_tolerance_allows_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Treffer alle grupper (eksakt eller innenfor egen toleranse) skrives loggen."""
    log_path = _write_log(
        tmp_path, [_entry(ORPHAN), _lost_close(303), *OIL_HISTORY, *SILVER_HISTORY]
    )
    deals = [*ORPHAN_DEALS, *LOST_DEALS]

    rc = _run(
        log_path,
        "--position-ids",
        str(ORPHAN),
        "--lost-close",
        "--apply",
        "--expect-sum",
        f"{ORPHAN}=7889.50",
        "--expect-sum",
        f"lost-close,{ORPHAN}=-1000:300",
        broker=FakeBroker(deals),
    )

    assert rc == script.EXIT_OK
    assert _logged(log_path, ORPHAN)["pnl"]["pnl_real"] is True
    assert _logged(log_path, 303)["pnl"]["pnl_real"] is True
    out = capsys.readouterr().out
    assert "[OK] 101: forventet +7889.50, fikk +7889.50 NOK over 1 posisjoner" in out
    assert "[OK] lost-close,101: forventet -1000.00, fikk -710.50 NOK over 2 posisjoner" in out


def test_expect_sum_fails_when_member_lacks_booking(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Summen stemmer, men ett medlem mangler closing-deal: gruppa er ikke
    komplett, så ingenting skrives."""
    log_path = _write_log(tmp_path, [_entry(ORPHAN), _entry(707), *OIL_HISTORY])
    before = log_path.read_bytes()

    rc = _run(
        log_path,
        "--position-ids",
        f"{ORPHAN},707",
        "--apply",
        "--expect-sum",
        f"{ORPHAN},707=7889.50",
        broker=FakeBroker(ORPHAN_DEALS),
    )

    assert rc == script.EXIT_EXPECT
    assert log_path.read_bytes() == before
    assert "uten bokføring: 707" in capsys.readouterr().out


def test_expect_sum_must_refer_to_selected_entries(tmp_path: Path) -> None:
    """En forventning om entries som ikke er valgt er en brukerfeil —
    megler kontaktes ikke."""
    log_path = _orphan_log(tmp_path)
    broker = FakeBroker(ORPHAN_DEALS)

    rc_id = _run(log_path, "--position-ids", str(ORPHAN), "--expect-sum", "555=1", broker=broker)
    rc_lost = _run(
        log_path, "--position-ids", str(ORPHAN), "--expect-sum", "lost-close=1", broker=broker
    )

    assert (rc_id, rc_lost) == (script.EXIT_ERROR, script.EXIT_ERROR)
    assert broker.calls == []


def test_parse_expect_sum_variants() -> None:
    exact = script.parse_expect_sum("17525801, 17525802=+20 357.03")
    assert exact.position_ids == frozenset({17525801, 17525802})
    assert exact.lost_close is False
    assert exact.amount == pytest.approx(20357.03)
    assert exact.tolerance == pytest.approx(script.DEFAULT_SUM_TOLERANCE)

    loose = script.parse_expect_sum("lost-close,17260893=-18544:3000")
    assert loose.lost_close is True
    assert loose.position_ids == frozenset({17260893})
    assert (loose.amount, loose.tolerance) == (pytest.approx(-18544.0), pytest.approx(3000.0))

    assert script.parse_expect_sum("lost-close=−18 544±3000").amount == pytest.approx(-18544.0)
    assert script.parse_expect_sum("1=5", default_tolerance=2.0).tolerance == pytest.approx(2.0)


@pytest.mark.parametrize("spec", ["", "123", "=5", "abc=5", "1=fem", "1=20357,03", "1=5:-1"])
def test_parse_expect_sum_rejects_malformed(spec: str) -> None:
    with pytest.raises(ValueError):
        script.parse_expect_sum(spec)


@pytest.mark.parametrize(
    "args",
    [
        ["--position-ids", "12x"],
        ["--expect-sum", "101=fem"],
        ["--expect-sum", "ingen-verdi"],
        ["--allow-volume-mismatch", "alle"],
        ["--allow-volume-mismatch"],  # krever position_ids — ikke lenger ett flagg for alt
        ["--scan-from", "i fjor"],
        ["--scan-from", "01.11.2026"],
    ],
)
def test_malformed_arguments_rejected_before_anything_else(tmp_path: Path, args: list[str]) -> None:
    """Skrivefeil i argumentene stopper kjøringen som vanlig bruksfeil."""
    log_path = _orphan_log(tmp_path)
    broker = FakeBroker(ORPHAN_DEALS)

    with pytest.raises(SystemExit) as exc:
        _run(log_path, *args, broker=broker)

    assert exc.value.code == 2
    assert broker.calls == []


def test_position_ids_option_can_be_repeated(tmp_path: Path) -> None:
    """Gjentatt --position-ids slås sammen — ingen id faller stille bort."""
    log_path = _write_log(tmp_path, [_entry(ORPHAN), _entry(202, t1=None), *OIL_HISTORY])
    deals = [
        *ORPHAN_DEALS,
        _open_deal(8, 202, "2026-11-05 15:45", price=89.38, volume=8_000),
        _close_deal(9, 202, "2026-11-13 09:12", price=85.12, volume=8_000, gross=4012.03),
    ]

    rc = _run(
        log_path,
        "--position-ids",
        str(ORPHAN),
        "--position-ids",
        "202",
        "--apply",
        broker=FakeBroker(deals),
    )

    assert rc == script.EXIT_OK
    assert _logged(log_path, ORPHAN)["pnl"]["pnl_real"] is True
    assert _logged(log_path, 202)["pnl"]["pnl_real"] is True


def test_missing_or_broken_log_is_an_error(tmp_path: Path) -> None:
    broker = FakeBroker(ORPHAN_DEALS)
    missing = tmp_path / "finnes_ikke.json"
    broken = tmp_path / "signal_log.json"
    broken.write_text("{ikke json", encoding="utf-8")

    assert _run(missing, broker=broker) == script.EXIT_ERROR
    assert _run(broken, broker=broker) == script.EXIT_ERROR
    broken.write_text('{"entries": "feil type"}', encoding="utf-8")
    assert _run(broken, broker=broker) == script.EXIT_ERROR
    assert broker.calls == []


# ─────────────────────────────────────────────────────────────
# --apply: backup, atomisk, idempotent
# ─────────────────────────────────────────────────────────────


def test_second_run_changes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Samme kommando to ganger: andre kjøring endrer ikke loggen og tar
    ingen ny backup."""
    log_path = _write_log(
        tmp_path, [_entry(ORPHAN), _lost_close(303), *OIL_HISTORY, *SILVER_HISTORY]
    )
    deals = [*ORPHAN_DEALS, *LOST_DEALS]
    args = ["--position-ids", f"{ORPHAN},303", "--apply", "--expect-sum", f"{ORPHAN},303=-710.50"]

    assert _run(log_path, *args, broker=FakeBroker(deals)) == script.EXIT_OK
    after_first = log_path.read_bytes()
    capsys.readouterr()
    assert _run(log_path, *args, broker=FakeBroker(deals)) == script.EXIT_OK

    assert log_path.read_bytes() == after_first
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json", BACKUP_NAME]
    out = capsys.readouterr().out
    assert "0 bokføres, 2 allerede ekte" in out
    assert "Ingen entries å endre" in out
    # Estimatet fra første kjøring er ikke overskrevet av det ekte tallet.
    assert _logged(log_path, 303)["pnl"]["lost_close_est"] == pytest.approx(-7789.82)


def test_lost_close_keyword_matches_nothing_after_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Etter --apply står ingen entry igjen som lost-close uten pnl_real.
    Samme kommando en gang til kan da ikke kontrollere gruppa: ingenting
    skrives, og utskriften sier hvorfor. Med id-ene går kontrollen."""
    log_path = _write_log(
        tmp_path, [_entry(ORPHAN), _lost_close(LOST), *OIL_HISTORY, *SILVER_HISTORY]
    )
    deals = [*ORPHAN_DEALS, *LOST_DEALS]
    by_word = ["--position-ids", str(ORPHAN), "--lost-close", "--apply"]
    by_word += ["--expect-sum", f"lost-close,{ORPHAN}=-710.50"]
    by_id = ["--position-ids", f"{ORPHAN},{LOST}", "--apply"]
    by_id += ["--expect-sum", f"{ORPHAN},{LOST}=-710.50"]

    assert _run(log_path, *by_word, broker=FakeBroker(deals)) == script.EXIT_OK
    after_first = log_path.read_bytes()
    capsys.readouterr()

    assert _run(log_path, *by_word, broker=FakeBroker(deals)) == script.EXIT_EXPECT
    out = capsys.readouterr().out
    assert "ingen lost-close-entries uten pnl_real i loggen (allerede bokført?)" in out
    assert "Kontroller med position_ids i stedet for ordet lost-close" in out
    assert _run(log_path, *by_id, broker=FakeBroker(deals)) == script.EXIT_OK

    assert log_path.read_bytes() == after_first
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json", BACKUP_NAME]


def test_entry_with_real_pnl_never_modified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """En entry boten alt har ført med ekte tall røres ikke, selv om
    megler-summen er en annen. Avviket vises i rapporten."""
    real = _entry(
        ORPHAN,
        closed_at="2026-11-20 09:30 timezone.utc",
        result="win",
        exit_reason="TP",
        pnl={"close_price": 79.7, "pnl_usd": 5919.5, "pnl_real": True},
    )
    log_path = _write_log(tmp_path, [real, *OIL_HISTORY])
    before = log_path.read_bytes()

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(ORPHAN_DEALS))

    assert rc == script.EXIT_OK
    assert log_path.read_bytes() == before
    out = capsys.readouterr().out
    assert "allerede ekte (megler sier +7889.50)" in out
    assert "Loggen avviker fra megler: 101" in out


def test_backup_written_before_apply_matches_original(tmp_path: Path) -> None:
    """--apply tar tidsstemplet backup ved siden av loggen før den skriver,
    og bare målentryen og last_updated endres."""
    log_path = _orphan_log(tmp_path)
    modified_ns = _ms("2026-12-22 04:05") * 1_000_000
    os.utime(log_path, ns=(modified_ns, modified_ns))
    original = log_path.read_bytes()
    original_stat = log_path.stat()

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(ORPHAN_DEALS))

    assert rc == script.EXIT_OK
    backup = tmp_path / BACKUP_NAME
    assert backup.read_bytes() == original
    # Som før (shutil.copy2): backupen viser når loggen sist ble endret.
    assert backup.stat().st_mtime_ns == original_stat.st_mtime_ns
    assert backup.stat().st_mode == original_stat.st_mode
    # Ingen tempfiler igjen etter atomisk skriving.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json", BACKUP_NAME]
    before = json.loads(original)
    after = json.loads(log_path.read_text(encoding="utf-8"))
    assert after["last_updated"] == "2026-12-22 18:00 timezone.utc"
    assert after["entries"][1:] == before["entries"][1:]
    assert after["entries"][0] != before["entries"][0]


def test_backup_name_not_reused(tmp_path: Path) -> None:
    """Finnes backup-navnet fra før, velges et nytt — en backup overskrives aldri."""
    log_path = tmp_path / "signal_log.json"
    (tmp_path / BACKUP_NAME).write_text("eldre backup", encoding="utf-8")

    assert script._backup_path(log_path, NOW).name == BACKUP_NAME + "-1"


def test_daily_loss_state_untouched_by_apply(tmp_path: Path) -> None:
    """Skriptet rører verken daily_loss_state.json eller feltet
    daily_loss_added — tapstelleren gjelder dagen tapet ble lagt til."""
    log_path = _write_log(tmp_path, [_lost_close(303), *SILVER_HISTORY])
    daily = tmp_path / "daily_loss_state.json"
    daily.write_text('{"date": "2026-12-22", "daily_loss": 1234.5}', encoding="utf-8")
    before = (daily.read_bytes(), daily.stat().st_mtime_ns)

    rc = _run(log_path, "--apply", broker=FakeBroker(LOST_DEALS))

    assert rc == script.EXIT_OK
    assert (daily.read_bytes(), daily.stat().st_mtime_ns) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "daily_loss_state.json",
        "signal_log.json",
        BACKUP_NAME,
    ]
    pnl = _logged(log_path, 303)["pnl"]
    assert pnl["pnl_usd"] == pytest.approx(-8600.0)
    assert pnl["daily_loss_added"] == pytest.approx(7789.82)


def test_apply_refuses_when_log_changed_during_run(tmp_path: Path) -> None:
    """Skriver noen andre (boten) til loggen mens skriptet henter deals,
    skal skriptet ikke overskrive det."""
    log_path = _orphan_log(tmp_path)
    broker = FakeBroker(ORPHAN_DEALS)
    newer = json.loads(log_path.read_text(encoding="utf-8"))
    newer["entries"].insert(0, _entry(42, opened="2026-12-22 17:59"))
    newer_text = json.dumps(newer, indent=2, ensure_ascii=False)

    def _fetch_while_bot_writes(from_ms: int, to_ms: int) -> Any:
        log_path.write_text(newer_text, encoding="utf-8")
        return broker(from_ms, to_ms)

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=_fetch_while_bot_writes)

    assert rc == script.EXIT_ERROR
    assert log_path.read_text(encoding="utf-8") == newer_text
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json"]


def test_failed_write_leaves_log_and_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Feiler byttet av loggfila (full disk e.l.), står loggen som før,
    backupen er hel og tempfila ryddes bort."""
    log_path = _orphan_log(tmp_path)
    original = log_path.read_bytes()
    real_replace = os.replace
    temp_names: list[str] = []

    def _replace(src: Any, dst: Any) -> None:
        temp_names.append(Path(src).name)
        if Path(dst) == log_path:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(script.os, "replace", _replace)
        rc = _run(
            log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(ORPHAN_DEALS)
        )

    assert rc == script.EXIT_ERROR
    assert log_path.read_bytes() == original
    assert (tmp_path / BACKUP_NAME).read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json", BACKUP_NAME]
    # Tempfilene ender på .tmp, som .gitignore dekker i data/bot/ (data/bot/*.tmp).
    assert len(temp_names) == 2
    assert all(name.startswith("signal_log_") and name.endswith(".tmp") for name in temp_names)


class _DiskFull:
    """Fil som tar imot noen få byte og så melder full disk."""

    def __init__(self, fp: Any, room: int) -> None:
        self._fp = fp
        self._room = room

    def __enter__(self) -> _DiskFull:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._fp.close()

    def write(self, data: bytes) -> int:
        self._fp.write(data[: self._room])
        self._fp.flush()
        raise OSError(errno.ENOSPC, "No space left on device")

    def flush(self) -> None:
        self._fp.flush()

    def fileno(self) -> int:
        return self._fp.fileno()


def test_backup_failing_midway_leaves_no_truncated_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full disk midt i backupen: ingen avkortet fil skal bli liggende
    under et backup-navn (den ville sett ut som en gyldig backup), ingen
    tempfil blir igjen, og loggen er urørt."""
    log_path = _orphan_log(tmp_path)
    original = log_path.read_bytes()
    real_fdopen = os.fdopen
    opened: list[int] = []

    def _fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
        opened.append(fd)
        return _DiskFull(real_fdopen(fd, *args, **kwargs), room=100)

    with monkeypatch.context() as patch:
        patch.setattr(script.os, "fdopen", _fdopen)
        rc = _run(
            log_path, "--position-ids", str(ORPHAN), "--apply", broker=FakeBroker(ORPHAN_DEALS)
        )

    assert rc == script.EXIT_ERROR
    assert len(opened) == 1  # stoppet ved backupen — loggen ble aldri forsøkt skrevet
    assert log_path.read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json"]


def test_apply_refused_when_log_owned_by_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under sudo ville den nye loggen blitt eid av root med 0600, og da
    kan ikke boten lese den. --apply nekter før megler kontaktes;
    tørrkjøring skriver ingenting og er lov."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()
    broker = FakeBroker(ORPHAN_DEALS)
    monkeypatch.setattr(script, "owned_by_caller", lambda _path: False)

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=broker)

    assert rc == script.EXIT_ERROR
    assert broker.calls == []
    assert log_path.read_bytes() == before
    assert _run(log_path, "--position-ids", str(ORPHAN), broker=broker) == script.EXIT_OK


def test_owned_by_caller_compares_file_owner_with_effective_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = _orphan_log(tmp_path)
    owner = log_path.stat().st_uid

    assert script.owned_by_caller(log_path) is True
    with monkeypatch.context() as patch:
        patch.setattr(script.os, "geteuid", lambda: owner + 1)  # som under sudo
        assert script.owned_by_caller(log_path) is False


# ─────────────────────────────────────────────────────────────
# Feil mot megler og vern mot kjørende bot
# ─────────────────────────────────────────────────────────────


def test_broker_failure_exits_nonzero_without_writing(tmp_path: Path) -> None:
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()

    def _failing(_from_ms: int, _to_ms: int) -> Any:
        raise script.BrokerError("feilsvar under «deals»: CH_ACCESS_TOKEN_INVALID")

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=_failing)

    assert rc == script.EXIT_BROKER
    assert log_path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json"]


def test_running_bot_blocks_broker_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Kjører bedrock-bot.service, åpner skriptet ingen økt mot megler
    (`fetch_from_broker` kaster i disse testene hvis den blir kalt)."""
    log_path = _orphan_log(tmp_path)
    monkeypatch.setattr(script, "bot_is_running", lambda: True)

    rc = script.main(["--log-path", str(log_path), "--position-ids", str(ORPHAN)], now=NOW)

    assert rc == script.EXIT_BOT_RUNNING


def test_no_targets_means_no_broker_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uten entries å kontrollere kontaktes megler ikke, heller ikke når
    boten kjører."""
    log_path = _write_log(tmp_path, [*OIL_HISTORY])
    monkeypatch.setattr(script, "bot_is_running", lambda: True)

    assert script.main(["--log-path", str(log_path)], now=NOW) == script.EXIT_OK


def test_unknown_bot_state_blocks_unless_operator_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Svarer ikke systemd (sudo, cron), vet ikke skriptet om boten
    kjører. Da åpnes ingen økt mot megler — med mindre operatøren
    bekrefter med --assume-bot-stopped."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()
    broker = FakeBroker(ORPHAN_DEALS)
    monkeypatch.setattr(script, "bot_is_running", lambda: None)
    args = ["--position-ids", str(ORPHAN), "--apply"]

    rc = _run(log_path, *args, broker=broker)

    assert rc == script.EXIT_BOT_RUNNING
    assert broker.calls == []
    assert log_path.read_bytes() == before

    rc = _run(log_path, *args, "--assume-bot-stopped", broker=broker)

    assert rc == script.EXIT_OK
    assert len(broker.calls) == 1
    assert _logged(log_path, ORPHAN)["pnl"]["pnl_real"] is True


def test_assume_bot_stopped_never_overrides_a_running_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flagget gjelder bare «vet ikke». Er boten funnet kjørende, nekter
    skriptet uansett."""
    log_path = _orphan_log(tmp_path)
    broker = FakeBroker(ORPHAN_DEALS)
    monkeypatch.setattr(script, "bot_is_running", lambda: True)

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--assume-bot-stopped", broker=broker)

    assert rc == script.EXIT_BOT_RUNNING
    assert broker.calls == []


def test_bot_started_during_run_blocks_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Vernet sjekkes på nytt rett før skriving: starter boten mens
    skriptet henter deals, skrives verken logg eller backup. En
    tørrkjøring i samme situasjon skriver uansett ingenting."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()
    broker = FakeBroker(ORPHAN_DEALS)
    bot = {"running": False}
    monkeypatch.setattr(script, "bot_is_running", lambda: bot["running"])

    def _fetch_then_bot_starts(from_ms: int, to_ms: int) -> Any:
        snapshot = broker(from_ms, to_ms)
        bot["running"] = True
        return snapshot

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=_fetch_then_bot_starts)

    assert rc == script.EXIT_BOT_RUNNING
    assert log_path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json"]
    assert "ingenting skrevet" in capsys.readouterr().out

    bot["running"] = False
    rc = _run(log_path, "--position-ids", str(ORPHAN), broker=_fetch_then_bot_starts)
    assert rc == script.EXIT_OK


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("active\n", True),
        ("activating\n", True),
        ("reloading\n", True),
        ("deactivating\n", True),  # prosessen kan fortsatt holde økten mot megler
        ("inactive\n", False),
        ("failed\n", False),
    ],
)
def test_systemd_bot_state_reads_unit_state(
    monkeypatch: pytest.MonkeyPatch, stdout: str, expected: bool
) -> None:
    seen: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0 if expected else 3, stdout=stdout, stderr="")

    monkeypatch.setattr(script.subprocess, "run", _fake_run)

    assert script.systemd_bot_state() is expected
    assert seen == [["systemctl", "--user", "is-active", "bedrock-bot.service"]]


def test_systemd_bot_state_unknown_without_systemd(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uten svar fra systemd (mangler systemctl, eller ingen brukerbuss)
    er svaret «vet ikke», ikke «stoppet»."""

    def _missing(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(script.subprocess, "run", _missing)
    assert script.systemd_bot_state() is None

    def _no_bus(cmd: list[str], **_kwargs: Any) -> Any:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Failed to connect to bus")

    monkeypatch.setattr(script.subprocess, "run", _no_bus)
    assert script.systemd_bot_state() is None


_BOT_CMDLINE = b"/home/pc/bedrock/.venv/bin/python\0-m\0bedrock.bot\0--demo\0"


def _fake_proc(root: Path, processes: dict[str, bytes | None]) -> Path:
    """Etterligning av /proc: én mappe per prosess med fila `cmdline`
    (NUL-skilte argumenter). None = mappa finnes, men fila er borte."""
    for name, cmdline in processes.items():
        (root / name).mkdir(parents=True)
        if cmdline is not None:
            (root / name / "cmdline").write_bytes(cmdline)
    return root


def test_find_bot_processes_matches_only_the_bot_command_line(tmp_path: Path) -> None:
    """Boten kjennes igjen på «-m bedrock.bot» som egne argumenter. Andre
    prosesser som bare nevner navnet (editor, grep, dette skriptet) og
    skriptets egen prosess telles ikke."""
    proc = _fake_proc(
        tmp_path / "proc",
        {
            "1317": _BOT_CMDLINE,
            "1400": b"python3\0-mbedrock.bot\0--demo\0",
            "200": b"vim\0src/bedrock/bot/exit.py\0",
            "201": b"/bin/bash\0-c\0pgrep -af 'python -m bedrock.bot'\0",
            "202": b"/home/pc/bedrock/.venv/bin/python\0scripts/backfill_lost_close_pnl.py\0",
            "203": b"python\0-m\0bedrock.bot_tools\0",
            "204": b"python\0bedrock.bot\0-m\0",
            "300": None,  # prosessen forsvant mellom listing og lesing
            "301": b"",  # kjernetråd
            str(os.getpid()): _BOT_CMDLINE,  # skriptet selv
            "self": _BOT_CMDLINE,  # ikke en pid
        },
    )

    assert script.find_bot_processes(proc) == [1317, 1400]


def test_find_bot_processes_unknown_when_proc_unreadable(tmp_path: Path) -> None:
    assert script.find_bot_processes(tmp_path / "finnes_ikke") is None
    assert script.find_bot_processes(_fake_proc(tmp_path / "tom", {"1": b"init\0"})) == []


@pytest.mark.parametrize(
    ("systemd", "pids", "expected"),
    [
        (True, [1317], True),
        (True, [], True),  # restart-pause: enheten «activating», ingen prosess akkurat nå
        (False, [1317], True),  # startet for hånd — systemd sier «inactive»
        (None, [1317], True),  # ingen brukerbuss (sudo, cron), men prosessen finnes
        (False, [], False),
        (False, None, False),  # /proc ulesbar, men systemd har svart
        (None, [], None),  # kan stå i restart-pause — vet ikke
        (None, None, None),
    ],
)
def test_bot_is_running_combines_systemd_and_process_list(
    monkeypatch: pytest.MonkeyPatch,
    systemd: bool | None,
    pids: list[int] | None,
    expected: bool | None,
) -> None:
    """Én positiv kilde er nok til «kjører». «Stoppet» krever svar fra
    systemd; uten det er svaret «vet ikke»."""
    monkeypatch.setattr(script, "systemd_bot_state", lambda: systemd)
    monkeypatch.setattr(script, "find_bot_processes", lambda: pids)

    assert _REAL_BOT_IS_RUNNING() is expected


def test_account_currency_read_like_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kontovaluta hentes fra samme config som boten bruker."""
    monkeypatch.delenv("BEDROCK_BOT_CONFIG", raising=False)
    expected = load_bot_config(REPO_ROOT / "config" / "bot.yaml").reloadable.sizing.account_currency

    assert _REAL_ACCOUNT_CURRENCY() == expected.upper()


def test_missing_credentials_reported_as_broker_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mangler cTrader-credentials, stopper skriptet før noen tilkobling."""

    def _no_creds() -> Any:
        raise RuntimeError("Mangler miljøvariabler: CTRADER_CLIENT_ID")

    def _no_client(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("klient opprettet uten credentials")

    monkeypatch.setattr(script, "_load_credentials", _no_creds)
    monkeypatch.setattr(script, "Client", _no_client)

    with pytest.raises(script.BrokerError, match="CTRADER_CLIENT_ID"):
        _REAL_FETCH_FROM_BROKER(0, 1)


# ─────────────────────────────────────────────────────────────
# Megler-økten (BrokerSession) mot en etterlignet cTrader-klient
# ─────────────────────────────────────────────────────────────


class FakeClient:
    """Etterligner `ctrader_open_api.Client` og megleren bak: svarer på
    hver forespørsel med en ekte, serialisert protobuf-melding."""

    def __init__(
        self,
        deals: list[Any] | None = None,
        open_ids: tuple[int, ...] = (),
        *,
        error_on: str | None = None,
        silent_on: str | None = None,
        half_open: bool = False,
    ) -> None:
        self.deals = sorted(deals or [], key=lambda d: d.executionTimestamp)
        self.open_ids = open_ids
        self.error_on = error_on  # forespørselstype som får feilsvar
        self.silent_on = silent_on  # forespørselstype som aldri får svar
        self.half_open = half_open  # megler regner toTimestamp som eksklusiv
        self.requests: list[Any] = []
        self.timeouts: list[float] = []
        self.stopped = False
        self._inbox: deque[Any] = deque()
        self._connected: Any = None
        self._disconnected: Any = None
        self._received: Any = None

    def setConnectedCallback(self, callback: Any) -> None:
        self._connected = callback

    def setDisconnectedCallback(self, callback: Any) -> None:
        self._disconnected = callback

    def setMessageReceivedCallback(self, callback: Any) -> None:
        self._received = callback

    def startService(self) -> None:
        self._connected(self)

    def stopService(self) -> None:
        self.stopped = True

    def send(self, req: Any, responseTimeoutInSeconds: float = 5) -> Any:
        self.requests.append(req)
        self.timeouts.append(responseTimeoutInSeconds)
        answer = self._answer(req)
        if answer is not None:
            self._inbox.append(answer)
        return Deferred()

    def pump(self) -> None:
        while self._inbox:
            self._received(self, self._inbox.popleft())

    def push(self, event: Any) -> None:
        """Uoppfordret melding fra megler (hendelse eller feil)."""
        self._inbox.append(
            ProtoMessage(payloadType=event.payloadType, payload=event.SerializeToString())
        )
        self.pump()

    def disconnect(self, reason: Any) -> None:
        self._disconnected(self, reason)

    def _answer(self, req: Any) -> Any:
        name = type(req).__name__
        if name == self.silent_on:
            return None
        res: Any
        if name == self.error_on:
            res = ProtoOAErrorRes()
            res.errorCode = "CH_ACCESS_TOKEN_INVALID"
            res.description = "Invalid access token"
        elif name == "ProtoOAApplicationAuthReq":
            res = ProtoOAApplicationAuthRes()
        elif name == "ProtoOAAccountAuthReq":
            res = ProtoOAAccountAuthRes()
            res.ctidTraderAccountId = req.ctidTraderAccountId
        elif name == "ProtoOAReconcileReq":
            res = ProtoOAReconcileRes()
            res.ctidTraderAccountId = req.ctidTraderAccountId
            for pid in self.open_ids:
                pos = res.position.add()
                pos.positionId = pid
                pos.positionStatus = 1  # OPEN
                pos.swap = 0
                pos.tradeData.symbolId = 1
                pos.tradeData.volume = 1_000
                pos.tradeData.tradeSide = SELL
        elif name == "ProtoOADealListReq":
            hits = [
                d
                for d in self.deals
                if req.fromTimestamp <= d.executionTimestamp
                and (
                    d.executionTimestamp < req.toTimestamp
                    if self.half_open
                    else d.executionTimestamp <= req.toTimestamp
                )
            ]
            res = ProtoOADealListRes()
            res.ctidTraderAccountId = req.ctidTraderAccountId
            res.deal.extend(hits[: req.maxRows])
            res.hasMore = len(hits) > req.maxRows
        else:
            raise AssertionError(f"uventet forespørsel: {name}")
        return ProtoMessage(payloadType=res.payloadType, payload=res.SerializeToString())


def _session(client: FakeClient, from_ms: int, to_ms: int, **kwargs: Any) -> tuple[Any, list[bool]]:
    done: list[bool] = []
    session = script.BrokerSession(
        CREDS, from_ms, to_ms, client=client, on_done=lambda: done.append(True), **kwargs
    )
    session.start()
    client.pump()
    return session, done


T0 = _ms("2026-11-01 00:00")


def _spread_deals() -> list[Any]:
    """Ni deals over ti dager; tre av dem tett i tid og to i samme millisekund."""
    offsets = [
        DAY_MS,
        DAY_MS + 2,
        DAY_MS + 2,
        DAY_MS + 5_000,
        2 * DAY_MS,
        3 * DAY_MS,
        6 * DAY_MS,  # akkurat på grensen mellom to vinduer
        8 * DAY_MS,
        9 * DAY_MS,
    ]
    return [
        _close_deal(100 + i, 500 + i, T0 + off, price=10.0 + i, volume=1_000, gross=float(i))
        for i, off in enumerate(offsets)
    ]


@pytest.mark.parametrize("half_open", [False, True])
def test_has_more_paging_collects_every_deal_once(half_open: bool) -> None:
    """Svarer megler hasMore, deles vinduet til alt er hentet. Hver deal
    kommer med nøyaktig én gang, uansett om megler regner til-tiden som
    inklusiv eller eksklusiv."""
    deals = _spread_deals()
    client = FakeClient(deals, half_open=half_open)

    session, done = _session(client, T0, T0 + 10 * DAY_MS, max_rows=2)

    assert session.error is None
    assert done == [True]
    snapshot = session.snapshot()
    assert sorted(d.dealId for d in snapshot.deals) == [d.dealId for d in deals]
    deal_requests = [r for r in client.requests if type(r).__name__ == "ProtoOADealListReq"]
    assert len(deal_requests) > 2  # to grunnvinduer + delinger
    assert all(r.maxRows == 2 for r in deal_requests)
    assert all(r.toTimestamp - r.fromTimestamp <= 6 * DAY_MS for r in deal_requests)


def test_has_more_unsplittable_window_fails() -> None:
    """Flere deals i samme millisekund enn megler gir per svar kan ikke
    pagineres — da skal økten feile, ikke levere en ufullstendig liste."""
    deals = [
        _close_deal(100 + i, 500 + i, T0 + 1_000, price=10.0, volume=1_000, gross=1.0)
        for i in range(3)
    ]

    session, done = _session(FakeClient(deals), T0, T0 + DAY_MS, max_rows=2)

    assert done == [True]
    assert session.error is not None and "samme millisekund" in session.error
    with pytest.raises(script.BrokerError):
        session.snapshot()


def test_session_reads_open_positions_then_deals_in_weekly_windows() -> None:
    """Rekkefølgen er auth → åpne posisjoner → deal-vinduer på maks seks
    dager som til sammen dekker hele tidsrommet."""
    client = FakeClient(_spread_deals(), open_ids=(17804016, 17803611))

    session, _done = _session(client, T0, T0 + 20 * DAY_MS)

    assert [type(r).__name__ for r in client.requests] == [
        "ProtoOAApplicationAuthReq",
        "ProtoOAAccountAuthReq",
        "ProtoOAReconcileReq",
        "ProtoOADealListReq",
        "ProtoOADealListReq",
        "ProtoOADealListReq",
        "ProtoOADealListReq",
    ]
    app_auth, account_auth, reconcile, *windows = client.requests
    assert (app_auth.clientId, app_auth.clientSecret) == ("id", "secret")
    assert (account_auth.ctidTraderAccountId, account_auth.accessToken) == (7, "tok")
    assert reconcile.ctidTraderAccountId == 7
    assert [(w.fromTimestamp - T0, w.toTimestamp - T0) for w in windows] == [
        (0, 6 * DAY_MS),
        (6 * DAY_MS, 12 * DAY_MS),
        (12 * DAY_MS, 18 * DAY_MS),
        (18 * DAY_MS, 20 * DAY_MS),
    ]
    assert all(w.ctidTraderAccountId == 7 and w.maxRows == 1000 for w in windows)
    assert all(t == 30 for t in client.timeouts)
    snapshot = session.snapshot()
    assert snapshot.open_position_ids == frozenset({17804016, 17803611})
    assert len(snapshot.deals) == 9
    assert client.stopped is False  # frakobling er on_done sitt ansvar


@pytest.mark.parametrize(
    "request_type",
    [
        "ProtoOAApplicationAuthReq",
        "ProtoOAAccountAuthReq",
        "ProtoOAReconcileReq",
        "ProtoOADealListReq",
    ],
)
def test_session_error_response_fails_whole_session(request_type: str) -> None:
    """Et feilsvar på et hvilket som helst trinn stopper økten. Det
    finnes ingen «hopp over og fortsett» — et hull ville gitt feil sum."""
    client = FakeClient(_spread_deals(), error_on=request_type)

    session, done = _session(client, T0, T0 + 10 * DAY_MS)

    assert done == [True]
    assert session.error is not None and "CH_ACCESS_TOKEN_INVALID" in session.error
    assert client.requests[-1].__class__.__name__ == request_type
    with pytest.raises(script.BrokerError, match="Invalid access token"):
        session.snapshot()


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            ProtoOAAccountsTokenInvalidatedEvent(ctidTraderAccountIds=[7], reason="Token expired"),
            "token ugyldiggjort under «deals»: Token expired",
        ),
        (
            ProtoOAAccountDisconnectEvent(ctidTraderAccountId=7),
            "kontoen koblet fra under «deals»: uten detaljer",
        ),
        (
            ProtoOAClientDisconnectEvent(reason="Server restart"),
            "koblet fra av megler under «deals»: Server restart",
        ),
        (
            ProtoErrorRes(errorCode="SERVER_IS_UNDER_MAINTENANCE", description="Vedlikehold"),
            "feilsvar under «deals»: SERVER_IS_UNDER_MAINTENANCE — Vedlikehold",
        ),
    ],
    ids=["token-ugyldiggjort", "konto-frakoblet", "klient-frakoblet", "proto-error"],
)
def test_session_failure_event_fails_whole_session(event: Any, expected: str) -> None:
    """Megler kan avbryte økten med en hendelse i stedet for et feilsvar:
    token ugyldiggjort (Regnbue roterer de delte tokenene), kontoen eller
    klienten koblet fra, eller en generell feil. Alle stopper økten —
    deal-lista er da ufullstendig."""
    client = FakeClient(_spread_deals(), silent_on="ProtoOADealListReq")
    session, done = _session(client, T0, T0 + 10 * DAY_MS)
    assert done == []  # venter på første deal-vindu

    client.push(event)

    assert done == [True]
    with pytest.raises(script.BrokerError) as exc:
        session.snapshot()
    assert str(exc.value) == expected


def test_main_reports_session_failure_event_as_broker_error(tmp_path: Path) -> None:
    """Hele veien: en feilhendelse midt i hentingen gir kode 4, og loggen
    står urørt."""
    log_path = _orphan_log(tmp_path)
    before = log_path.read_bytes()

    def _fetch(from_ms: int, to_ms: int) -> Any:
        client = FakeClient(ORPHAN_DEALS, silent_on="ProtoOADealListReq")
        session, _done = _session(client, from_ms, to_ms)
        client.push(ProtoOAAccountsTokenInvalidatedEvent(ctidTraderAccountIds=[7]))
        return session.snapshot()

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=_fetch)

    assert rc == script.EXIT_BROKER
    assert log_path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["signal_log.json"]


def test_session_disconnect_before_done_fails() -> None:
    """Brytes forbindelsen midt i deal-lesingen, er lista ufullstendig —
    økten feiler med en kort, lesbar årsak."""
    client = FakeClient(_spread_deals(), silent_on="ProtoOADealListReq")
    session, done = _session(client, T0, T0 + 10 * DAY_MS)
    assert done == []

    client.disconnect(Failure(ConnectionDone()))

    assert done == [True]
    with pytest.raises(script.BrokerError) as exc:
        session.snapshot()
    assert str(exc.value) == "frakoblet under «deals»: Connection was closed cleanly."


def test_session_snapshot_refused_until_session_is_done() -> None:
    """Stopper kjøringen før økten er ferdig (Ctrl-C midt i lesingen), er
    deal-lista ufullstendig. Da finnes det ikke noe øyeblikksbilde å
    regne på, selv om noen deals er lest."""

    class StopsAnswering(FakeClient):
        def _answer(self, req: Any) -> Any:
            windows = [r for r in self.requests if type(r).__name__ == "ProtoOADealListReq"]
            return None if len(windows) > 1 else super()._answer(req)

    session, done = _session(StopsAnswering(_spread_deals()), T0, T0 + 10 * DAY_MS)

    assert done == []
    assert len(session.deals) == 7  # første vindu er lest, det andre mangler
    with pytest.raises(script.BrokerError, match="avbrutt under «deals»"):
        session.snapshot()


def test_session_abort_on_timeout_and_noop_after_done() -> None:
    hanging = FakeClient(silent_on="ProtoOAReconcileReq")
    session, done = _session(hanging, T0, T0 + DAY_MS)
    session.abort("tidsavbrudd etter 300 s")
    assert done == [True]
    with pytest.raises(script.BrokerError, match="tidsavbrudd"):
        session.snapshot()

    finished, done_ok = _session(FakeClient(_spread_deals()), T0, T0 + 10 * DAY_MS)
    finished.abort("for sent")
    assert done_ok == [True]
    assert finished.error is None
    assert len(finished.snapshot().deals) == 9


def test_session_gives_up_when_connection_never_comes_up() -> None:
    """Biblioteket prøver å koble til i det uendelige. Uten tilkobling
    innen fristen avbrytes økten; er den oppe, gjør fristen ingenting."""

    class NeverConnects(FakeClient):
        def startService(self) -> None:
            pass

    done: list[bool] = []
    offline = script.BrokerSession(
        CREDS, T0, T0 + DAY_MS, client=NeverConnects(), on_done=lambda: done.append(True)
    )
    offline.start()
    offline.abort_unless_connected("ingen tilkobling etter 30 s")
    assert done == [True]
    with pytest.raises(script.BrokerError, match="ingen tilkobling"):
        offline.snapshot()

    waiting = FakeClient(_spread_deals(), silent_on="ProtoOADealListReq")
    session, done_waiting = _session(waiting, T0, T0 + DAY_MS)
    session.abort_unless_connected("ingen tilkobling etter 30 s")
    assert done_waiting == []
    assert session.error is None


def test_session_send_timeout_fails() -> None:
    """Uteblir svaret (Deferred-en gir tidsavbrudd), feiler økten."""
    client = FakeClient(silent_on="ProtoOAAccountAuthReq")
    sent: list[Deferred[Any]] = []
    original_send = client.send

    def _send(req: Any, responseTimeoutInSeconds: float = 5) -> Any:
        d = original_send(req, responseTimeoutInSeconds=responseTimeoutInSeconds)
        sent.append(d)
        return d

    client.send = _send  # type: ignore[method-assign]
    session, done = _session(client, T0, T0 + DAY_MS)
    assert done == []

    sent[-1].errback(TimeoutError("ikke noe svar"))

    assert done == [True]
    assert session.error is not None and "konto-auth" in session.error


def test_main_end_to_end_through_session(tmp_path: Path) -> None:
    """Hele veien: logg → tidsvinduer → megler-økt (serialisert protobuf,
    med paging) → summering → skriving."""
    log_path = _orphan_log(tmp_path)
    noise = [
        _close_deal(900 + i, 800 + i, _ms("2026-11-12 08:00") + i, price=1.0, volume=1, gross=1.0)
        for i in range(5)
    ]

    def _fetch(from_ms: int, to_ms: int) -> Any:
        client = FakeClient([*ORPHAN_DEALS, *noise])
        session, _done = _session(client, from_ms, to_ms, max_rows=3)
        return session.snapshot()

    rc = _run(log_path, "--position-ids", str(ORPHAN), "--apply", broker=_fetch)

    assert rc == script.EXIT_OK
    e = _logged(log_path, ORPHAN)
    assert e["pnl"]["pnl_usd"] == pytest.approx(ORPHAN_NET)
    assert e["exit_reason"] == "TP"
